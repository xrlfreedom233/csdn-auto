from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass

import requests

from .config import Settings
from .feeds import (
    DEFAULT_SOURCES,
    FeedFetcher,
    FeedHistory,
    FeedItem,
    FeedSource,
    fetch_source_text,
    rank_candidates,
)
from .prompts import BASE_SYSTEM_PROMPT, article_prompt, revision_prompt
from .rag import (
    LocalKnowledgeBase,
    OpenAIEmbeddingProvider,
    PersistentVectorKnowledgeBase,
    format_context,
)

logger = logging.getLogger(__name__)

TAG_BY_KIND = {"repo": "开源项目", "blog": "新模型发布", "paper": "论文解读"}

TITLE_HOOKS = ("上手", "实测", "试跑", "跑通", "踩坑", "怎么用", "教程")
BANNED_TITLE_WORDS = ("震惊", "必看", "秒杀", "吊打", "封神", "史上最强")
FAKE_EXECUTION_PHRASES = (
    "我运行了",
    "我实际运行",
    "我实测",
    "实测耗时",
    "跑通后截图",
    "亲测有效",
    "测试通过",
)


@dataclass(frozen=True)
class GeneratedArticle:
    title: str
    markdown: str
    description: str
    tags: str = ""
    source_url: str = ""
    source_title: str = ""


class AIClient:
    def __init__(self, settings: Settings, session: requests.Session | None = None):
        self.settings = settings
        self.session = session or requests.Session()
        self.feeds = FeedFetcher(
            sources=_build_sources(settings.feed_sources),
            timeout=settings.feed_timeout,
            session=self.session,
        )
        self.history = FeedHistory(settings.feed_history_path)
        self.knowledge_base = None
        if settings.rag_enabled:
            documents = LocalKnowledgeBase(
                settings.rag_knowledge_dir,
                chunk_size=settings.rag_chunk_size,
                chunk_overlap=settings.rag_chunk_overlap,
            )
            if settings.rag_backend == "chroma":
                embedding_api_key = settings.embedding_api_key or settings.ai_api_key
                if not embedding_api_key:
                    raise ValueError("启用 Chroma RAG 时必须配置 EMBEDDING_API_KEY")
                self.knowledge_base = PersistentVectorKnowledgeBase(
                    documents=documents,
                    embedding_provider=OpenAIEmbeddingProvider(
                        base_url=settings.embedding_base_url,
                        api_key=embedding_api_key,
                        model=settings.embedding_model,
                        timeout=settings.embedding_timeout,
                        dimensions=settings.embedding_dimensions,
                        failover_enabled=settings.embedding_failover_enabled,
                    ),
                    persist_directory=settings.rag_vector_path,
                    collection_name=settings.rag_collection,
                    batch_size=settings.rag_embedding_batch_size,
                    query_instruction=settings.embedding_query_instruction,
                    document_instruction=settings.embedding_document_instruction,
                )
            elif settings.rag_backend == "lexical":
                self.knowledge_base = documents
            else:
                raise ValueError("RAG_BACKEND 仅支持 chroma 或 lexical")

    def pick_topic(self) -> tuple[FeedItem, list[FeedItem]]:
        items = self.feeds.fetch()
        if not items:
            raise RuntimeError(
                "所有抓取源都没有返回内容，请检查服务器网络或 FEED_SOURCES 配置"
            )
        ranked = rank_candidates(
            items,
            self.history.used_ids(),
            lookback_days=self.settings.feed_lookback_days,
        )
        if not ranked:
            raise RuntimeError(
                f"最近 {self.settings.feed_lookback_days} 天的素材都已经写过，"
                "可增大 FEED_LOOKBACK_DAYS 或补充抓取源"
            )
        return ranked[0], ranked[:8]

    def generate(self, record: bool = True) -> GeneratedArticle:
        item, candidates = self.pick_topic()
        logger.info("本次选题：%s｜%s", item.source, item.title)
        logger.info(
            "候选前 %s 条：%s",
            len(candidates),
            "；".join(candidate.title for candidate in candidates),
        )

        source_text = fetch_source_text(
            item,
            timeout=self.settings.feed_timeout,
            session=self.session,
            max_chars=self.settings.article_context_chars,
        )
        logger.info(
            "原文正文：%s 字%s",
            len(source_text),
            "" if source_text else "（获取失败，仅用摘要，事实依据会变薄）",
        )

        chunks = self._retrieve_context(item)
        rag_context = format_context(chunks)
        if chunks:
            logger.info(
                "知识库补充 %s 个片段：%s",
                len(chunks),
                "、".join(chunk.source for chunk in chunks),
            )

        if item.kind == "repo":
            tags = f"AI,大模型,{TAG_BY_KIND['repo']}"
        else:
            tags = f"AI,大模型,{TAG_BY_KIND.get(item.kind, '新模型发布')}"

        markdown_text = self._request_article(
            article_prompt(item, source_text, rag_context),
            temperature=0.75,
        )
        issues = article_quality_issues(
            markdown_text,
            item_url=item.url,
            min_chars=self.settings.article_min_chars,
            max_chars=self.settings.article_max_chars,
            require_citations=bool(chunks),
        )
        if issues:
            logger.warning("文章首稿未通过质检，将自动修订一次：%s", "；".join(issues))
            markdown_text = self._request_article(
                revision_prompt(markdown_text, issues, rag_context),
                temperature=0.3,
            )
            remaining = article_quality_issues(
                markdown_text,
                item_url=item.url,
                min_chars=self.settings.article_min_chars,
                max_chars=self.settings.article_max_chars,
                require_citations=bool(chunks),
            )
            if remaining:
                raise RuntimeError(
                    "文章自动修订后仍未通过发布质检：" + "；".join(remaining)
                )

        article = parse_article(markdown_text, tags=tags)
        article = GeneratedArticle(
            title=article.title,
            markdown=article.markdown,
            description=article.description,
            tags=article.tags,
            source_url=item.url,
            source_title=item.title,
        )
        if record:
            self.history.record(item)
        return article
    def _retrieve_context(self, item: FeedItem) -> list:
        if not self.settings.rag_enabled or self.knowledge_base is None:
            return []
        query = f"{item.title} {item.summary}"[:400]
        chunks = self.knowledge_base.retrieve(query, top_k=self.settings.rag_top_k)
        if self.settings.rag_backend == "chroma":
            chunks = [
                chunk for chunk in chunks if chunk.score >= self.settings.rag_min_score
            ]
        return chunks

    def _request_article(self, user_prompt: str, temperature: float) -> str:
        url = f"{self.settings.ai_base_url}/chat/completions"
        payload = {
            "model": self.settings.ai_model,
            "messages": [
                {"role": "system", "content": BASE_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": temperature,
        }
        if self.settings.ai_disable_thinking:
            payload["thinking"] = {"type": "disabled"}
        logger.info(
            "正在请求 AI 生成文章：model=%s，最长等待=%s 秒",
            self.settings.ai_model,
            self.settings.ai_timeout,
        )
        started_at = time.monotonic()
        try:
            response = self.session.post(
                url,
                headers={
                    "Authorization": f"Bearer {self.settings.ai_api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=(
                    self.settings.ai_connect_timeout,
                    self.settings.ai_timeout,
                ),
            )
        except requests.exceptions.ConnectTimeout as exc:
            raise RuntimeError(
                f"连接 AI 接口超时（{self.settings.ai_connect_timeout} 秒）：{url}。"
                "请检查 AI_BASE_URL 和代理是否可用"
            ) from exc
        except requests.exceptions.ReadTimeout as exc:
            raise RuntimeError(
                f"AI 生成超过 {self.settings.ai_timeout} 秒。"
                "可增大 AI_TIMEOUT，或换用响应更快的模型"
            ) from exc
        except requests.exceptions.ProxyError as exc:
            raise RuntimeError(
                "无法连接系统代理。当前请求可能正在使用 HTTP_PROXY/HTTPS_PROXY，"
                "请确认代理程序已启动，或在运行前取消错误的代理环境变量"
            ) from exc
        except requests.exceptions.RequestException as exc:
            raise RuntimeError(f"AI 网络请求失败：{exc}") from exc

        logger.info("AI 已返回内容，耗时 %.1f 秒", time.monotonic() - started_at)
        self._raise_for_status(response)
        data = response.json()
        try:
            return data["choices"][0]["message"]["content"].strip()
        except (KeyError, IndexError, TypeError, AttributeError) as exc:
            raise RuntimeError(f"AI 返回格式不正确：{data}") from exc

    @staticmethod
    def _raise_for_status(response: requests.Response) -> None:
        try:
            response.raise_for_status()
        except requests.HTTPError as exc:
            body = response.text[:1000]
            raise RuntimeError(f"AI 请求失败：HTTP {response.status_code}，{body}") from exc


def _build_sources(configured: str) -> tuple[FeedSource, ...]:
    """FEED_SOURCES 用 name|url|kind 的格式配置多条，用分号分隔；留空则用默认源。"""
    value = (configured or "").strip()
    if not value:
        return DEFAULT_SOURCES
    sources: list[FeedSource] = []
    for entry in value.split(";"):
        parts = [part.strip() for part in entry.split("|")]
        if len(parts) < 2 or not parts[1]:
            logger.warning("忽略无法解析的抓取源配置：%s", entry)
            continue
        kind = parts[2] if len(parts) > 2 and parts[2] else "blog"
        sources.append(FeedSource(parts[0] or parts[1], parts[1], kind))
    return tuple(sources) or DEFAULT_SOURCES


def parse_article(markdown_text: str, tags: str = "") -> GeneratedArticle:
    text = re.sub(r"^```(?:markdown|md)?\s*", "", markdown_text.strip(), flags=re.I)
    text = re.sub(r"\s*```$", "", text).strip()
    match = re.match(r"^#\s+(.+?)\s*$", text, flags=re.M)
    if not match:
        raise ValueError("AI 内容缺少第一行一级标题")

    title = re.sub(r"\s+#*$", "", match.group(1)).strip()
    if not title:
        raise ValueError("AI 生成的标题为空")
    body = text[match.end() :].lstrip()
    clean_text = re.sub(r"[#>*_`\-\[\]()]", " ", body)
    clean_text = re.sub(r"\s+", " ", clean_text).strip()
    description = clean_text[:120].rstrip("，,。；; ") + "。"
    return GeneratedArticle(
        title=title[:100],
        markdown=text,
        description=description[:200],
        tags=tags,
    )


def article_quality_issues(
    markdown_text: str,
    item_url: str = "",
    min_chars: int = 2000,
    max_chars: int = 6500,
    require_citations: bool = False,
) -> list[str]:
    """发布前做可确定性检查：重点拦「编造事实」和「没写可上手内容」。"""
    text = markdown_text.strip()
    issues: list[str] = []

    title_match = re.match(r"^#\s+(.+?)\s*$", text, flags=re.M)
    title = title_match.group(1).strip() if title_match else ""
    if not title:
        issues.append("缺少第一行一级标题")
    else:
        if not 10 <= len(title) <= 45:
            issues.append(f"标题长度 {len(title)} 字，应在 10~45 字之间")
        if not any(hook in title for hook in TITLE_HOOKS):
            issues.append("标题缺少「上手/实测/试跑/跑通/踩坑/怎么用」等钩子")
        banned = [word for word in BANNED_TITLE_WORDS if word in title]
        if banned:
            issues.append(f"标题使用了标题党字眼：{'、'.join(banned)}")

    if not re.search(r"```[a-zA-Z0-9+]*\n", text):
        issues.append("正文没有带语言标注的代码块，读者无法照做")

    required_sections = {
        "环境准备": r"^#{2,4}.*(环境|准备|前置)",
        "踩坑": r"^#{2,4}.*(踩坑|坑|注意|常见问题)",
        "学生用途": r"^#{2,4}.*(学生|简历|面试|作业)",
        "参考来源": r"^#{2,4}.*(参考|来源|链接)",
    }
    for name, pattern in required_sections.items():
        if not re.search(pattern, text, flags=re.M):
            issues.append(f"缺少「{name}」小节")

    if item_url and item_url not in text:
        issues.append("文末参考来源没有给出本次素材的原始链接")

    visible = re.sub(r"\s+", "", text)
    if len(visible) < min_chars:
        issues.append(f"全文约 {len(visible)} 字符，低于 {min_chars}，内容太薄")
    elif len(visible) > max_chars:
        issues.append(f"全文约 {len(visible)} 字符，超过 {max_chars}，明显灌水")

    if re.search(r"\d+(?:\.\d+)?\s*(?:%|％|倍)", text):
        issues.append("包含无法核实的百分比或倍数")
    if re.search(r"(?:提升|降低|减少|快|慢)了?\s*\d+(?:\.\d+)?\s*(?:倍|ms|秒|s\b)", text):
        issues.append("包含无法核实的性能数字")
    if re.search(
        r"(?:knowledge/|imported/|\.state/|[\w-]+-[0-9a-f]{8,}\.md)", text, flags=re.I
    ):
        issues.append("向访客暴露了知识库内部路径或哈希文件名")

    faked = [phrase for phrase in FAKE_EXECUTION_PHRASES if phrase in text]
    if faked:
        issues.append(f"声称了并未真实执行的运行结果：{'、'.join(faked)}")

    if require_citations and not re.search(r"\[资料\d+\]", text):
        issues.append("使用了补充资料，但正文没有 [资料1] 格式的引用")
    return issues
