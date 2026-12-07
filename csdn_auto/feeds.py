from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from xml.etree import ElementTree

import requests

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FeedSource:
    name: str
    url: str
    kind: str = "blog"
    limit: int = 6


@dataclass(frozen=True)
class FeedItem:
    source: str
    title: str
    url: str
    summary: str = ""
    published_at: datetime | None = None
    kind: str = "blog"

    @property
    def item_id(self) -> str:
        return hashlib.sha256(self.url.encode("utf-8")).hexdigest()[:16]

    @property
    def display_time(self) -> str:
        if self.published_at is None:
            return "时间未知"
        return self.published_at.astimezone().strftime("%Y-%m-%d")


DEFAULT_SOURCES: tuple[FeedSource, ...] = (
    FeedSource("Hugging Face Blog", "https://huggingface.co/blog/feed.xml", "blog"),
    FeedSource("OpenAI News", "https://openai.com/news/rss.xml", "blog"),
    FeedSource("Google AI Blog", "https://blog.google/technology/ai/rss/", "blog"),
    FeedSource("Google DeepMind", "https://deepmind.google/blog/rss.xml", "blog"),
    FeedSource(
        "GitHub Trending",
        "https://mshibanami.github.io/GitHubTrendingRSS/daily/all.xml",
        "repo",
    ),
    FeedSource(
        "arXiv cs.AI",
        "https://export.arxiv.org/api/query?"
        "search_query=cat:cs.AI&sortBy=submittedDate&sortOrder=descending&max_results=20",
        "paper",
        limit=8,
    ),
)

KIND_WEIGHT = {"repo": 3.0, "blog": 2.0, "paper": 0.5}

RELEASE_HINTS = (
    "release",
    "launch",
    "introducing",
    "available",
    "open source",
    "open-source",
    "开源",
    "发布",
    "上线",
    "推出",
    "新版",
    "now",
    "v1",
    "v2",
    "beta",
)

# 这些仓库和模型对学生来说上手门槛低，优先推荐
STUDENT_FRIENDLY = (
    "llm",
    "chat",
    "rag",
    "agent",
    "embedding",
    "inference",
    "tutorial",
    "course",
    "awesome",
    "tool",
    "ui",
    "webui",
    "ollama",
    "llama",
    "qwen",
    "deepseek",
)

# 商业案例、政策公告这类内容没有可上手的东西，直接排除
NON_TUTORIAL_HINTS = (
    "customer story",
    "case study",
    "joint statement",
    "policy",
    "partnership",
    "public servants",
    "hiring",
    "appoints",
    "annual report",
    "commitment",
    "regulation",
    "lawsuit",
)
NON_TUTORIAL_PATHS = ("/customer-stories/", "/index/policy", "/policy/", "/careers/")

# GitHub Trending 是全语言榜单，只保留和 AI 有关的仓库
AI_HINTS = (
    "ai",
    "llm",
    "gpt",
    "model",
    "agent",
    "mcp",
    "rag",
    "embedding",
    "inference",
    "prompt",
    "diffusion",
    "transformer",
    "neural",
    "vision",
    "speech",
    "multimodal",
    "openai",
    "claude",
    "gemini",
    "llama",
    "qwen",
    "deepseek",
    "stable",
    "text-to",
    "chatbot",
    "copilot",
    "langchain",
    "vllm",
)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _text(element: ElementTree.Element | None) -> str:
    if element is None:
        return ""
    return "".join(element.itertext()).strip()


def _strip_html(value: str) -> str:
    without_tags = re.sub(r"<[^>]+>", " ", value)
    without_entities = (
        without_tags.replace("&nbsp;", " ")
        .replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", '"')
        .replace("&#39;", "'")
    )
    return re.sub(r"\s+", " ", without_entities).strip()


def _parse_date(value: str) -> datetime | None:
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    except (TypeError, ValueError):
        pass
    for candidate in (value, value.replace("Z", "+00:00")):
        try:
            parsed = datetime.fromisoformat(candidate)
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    return None


def _item_link(element: ElementTree.Element) -> str:
    for child in element:
        if _local(child.tag) != "link":
            continue
        href = (child.get("href") or "").strip()
        rel = (child.get("rel") or "alternate").strip()
        if href and rel in {"alternate", ""}:
            return href
        if href and not any(_local(c.tag) == "link" and c.get("href") for c in element):
            return href
        text = _text(child)
        if text:
            return text
    return ""


def parse_feed(xml_text: str, source: FeedSource) -> list[FeedItem]:
    """同时兼容 RSS 2.0 与 Atom，解析失败时返回空列表而不是抛错。"""
    try:
        root = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError as exc:
        logger.warning("解析 %s 失败：%s", source.name, exc)
        return []

    root_tag = _local(root.tag)
    if root_tag == "feed":
        entries = [node for node in root.iter() if _local(node.tag) == "entry"]
    else:
        entries = [node for node in root.iter() if _local(node.tag) == "item"]

    items: list[FeedItem] = []
    for entry in entries:
        fields: dict[str, str] = {}
        for child in entry:
            name = _local(child.tag)
            if name in {"title", "summary", "description", "published", "updated", "pubdate", "content"}:
                if name not in fields:
                    fields[name] = _text(child)
        title = _strip_html(fields.get("title", ""))
        url = _item_link(entry).strip()
        if not title or not url:
            continue
        summary = _strip_html(
            fields.get("summary")
            or fields.get("description")
            or fields.get("content")
            or ""
        )
        published = _parse_date(
            fields.get("pubdate")
            or fields.get("published")
            or fields.get("updated")
            or ""
        )
        items.append(
            FeedItem(
                source=source.name,
                title=title,
                url=url,
                summary=summary[:600],
                published_at=published,
                kind=source.kind,
            )
        )
    return items


class FeedFetcher:
    def __init__(
        self,
        sources: tuple[FeedSource, ...] | list[FeedSource] = DEFAULT_SOURCES,
        timeout: int = 20,
        session: requests.Session | None = None,
    ):
        self.sources = tuple(sources)
        self.timeout = timeout
        self.session = session or requests.Session()

    def fetch(self) -> list[FeedItem]:
        items: list[FeedItem] = []
        for source in self.sources:
            try:
                response = self.session.get(
                    source.url,
                    timeout=self.timeout,
                    headers={"User-Agent": "csdn-auto/1.0 (+rss reader)"},
                )
                response.raise_for_status()
            except requests.RequestException as exc:
                logger.warning("抓取 %s 失败：%s", source.name, exc)
                continue
            parsed = parse_feed(response.text, source)
            if not parsed:
                logger.warning("%s 未解析出任何条目", source.name)
            items.extend(parsed[: source.limit])
            logger.info("抓取 %s：%s 条", source.name, len(parsed[: source.limit]))
        return dedupe_by_url(items)


def dedupe_by_url(items: list[FeedItem]) -> list[FeedItem]:
    seen: set[str] = set()
    unique: list[FeedItem] = []
    for item in items:
        key = item.url.split("#", 1)[0].rstrip("/")
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


class FeedHistory:
    """记录已经用过的选题，避免同一条新闻第二天再写一遍。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._limit = 400

    def used_ids(self) -> set[str]:
        return {str(entry.get("id")) for entry in self._load()}

    def record(self, item: FeedItem) -> None:
        history = self._load()
        history.append(
            {
                "id": item.item_id,
                "title": item.title,
                "url": item.url,
                "source": item.source,
                "used_at": datetime.now().astimezone().isoformat(),
            }
        )
        self._save(history[-self._limit :])

    def _load(self) -> list[dict[str, object]]:
        if not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        used = data.get("used", [])
        return [entry for entry in used if isinstance(entry, dict)]

    def _save(self, history: list[dict[str, object]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(
            json.dumps({"used": history}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        temporary.replace(self.path)


def _is_tutorial_friendly(item: FeedItem) -> bool:
    title_lower = item.title.lower()
    if any(hint in title_lower for hint in NON_TUTORIAL_HINTS):
        return False
    url_lower = item.url.lower()
    if any(path in url_lower for path in NON_TUTORIAL_PATHS):
        return False
    if item.kind == "repo":
        return _matches_ai(f"{item.title} {item.summary}")
    return True


def _matches_ai(haystack: str) -> bool:
    """短词（ai/llm/rag/mcp）必须整词命中，否则 maintainer 这类词会误判。"""
    text = haystack.lower()
    for hint in AI_HINTS:
        if len(hint) <= 3:
            if re.search(rf"(?<![a-z]){re.escape(hint)}(?![a-z])", text):
                return True
        elif hint in text:
            return True
    return False


def rank_candidates(
    items: list[FeedItem],
    used_ids: set[str],
    now: datetime | None = None,
    lookback_days: int = 10,
) -> list[FeedItem]:
    """按「能不能上手」和「够不够新」排序，过滤掉用过的和太老的。"""
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    earliest = current - timedelta(days=lookback_days)

    scored: list[tuple[float, FeedItem]] = []
    for item in items:
        if item.item_id in used_ids:
            continue
        if not _is_tutorial_friendly(item):
            continue
        if item.published_at is not None:
            published = item.published_at
            if published.tzinfo is None:
                published = published.replace(tzinfo=timezone.utc)
            if published < earliest:
                continue
            age_days = max(0.0, (current - published).total_seconds() / 86400)
            recency = max(0.0, 3.0 - age_days * 0.3)
        elif item.kind == "repo":
            # GitHub Trending 本身就是当日榜单，没有日期也当作最新
            recency = 2.5
        else:
            recency = 0.5

        title_lower = item.title.lower()
        score = KIND_WEIGHT.get(item.kind, 1.0) + recency
        if any(hint in title_lower for hint in RELEASE_HINTS):
            score += 1.5
        if any(word in title_lower for word in STUDENT_FRIENDLY):
            score += 0.8
        if item.kind == "repo" and "/" in item.title:
            score += 0.6
        if len(item.title) < 6:
            score -= 1.0
        scored.append((score, item))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in scored]


def fetch_source_text(
    item: FeedItem,
    timeout: int = 20,
    session: requests.Session | None = None,
    max_chars: int = 6000,
) -> str:
    """尽量拿到原文正文：GitHub 仓库直接取 README，其他页面走正文提取。"""
    client = session or requests.Session()
    headers = {"User-Agent": "Mozilla/5.0 (compatible; csdn-auto/1.0)"}

    if item.kind == "repo":
        readme = _fetch_github_readme(item.url, client, headers, timeout)
        if readme:
            return readme[:max_chars]

    try:
        response = client.get(item.url, timeout=timeout, headers=headers)
        response.raise_for_status()
    except requests.RequestException as exc:
        logger.warning("获取原文失败（%s）：%s", item.url, exc)
        return ""

    content_type = (response.headers.get("Content-Type") or "").lower()
    if "html" not in content_type and "<html" not in response.text[:500].lower():
        return response.text[:max_chars]

    try:
        from .importer import clean_html

        document = clean_html(response.text, item.url)
        return (f"# {document.title}\n\n{document.markdown}")[:max_chars]
    except Exception as exc:  # 清洗失败时退回摘要，不影响主流程
        logger.warning("正文清洗失败（%s）：%s", item.url, exc)
        return ""


def _fetch_github_readme(
    url: str,
    session: requests.Session,
    headers: dict[str, str],
    timeout: int,
) -> str:
    match = re.match(r"https?://github\.com/([^/]+)/([^/?#]+)", url)
    if not match:
        return ""
    owner, repository = match.group(1), match.group(2)
    for filename in ("README.md", "readme.md", "README.rst"):
        raw_url = (
            f"https://raw.githubusercontent.com/{owner}/{repository}/HEAD/{filename}"
        )
        try:
            response = session.get(raw_url, timeout=timeout, headers=headers)
        except requests.RequestException:
            continue
        if response.status_code == 200 and response.text.strip():
            return response.text
    return ""
