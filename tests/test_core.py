from __future__ import annotations

import unittest
import re
from io import BytesIO
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

import requests

from csdn_auto.ai import (
    AIClient,
    GeneratedArticle,
    article_quality_issues,
    parse_article,
)
from csdn_auto.config import Settings
from csdn_auto.csdn import CSDNClient
from csdn_auto.feeds import (
    FeedItem,
    FeedSource,
    dedupe_by_url,
    parse_feed,
    rank_candidates,
)
from csdn_auto.prompts import BASE_SYSTEM_PROMPT, article_prompt
from csdn_auto.rag import (
    LocalKnowledgeBase,
    OpenAIEmbeddingProvider,
    PersistentVectorKnowledgeBase,
    format_context,
)
from csdn_auto.scheduler import (
    _is_due,
    _last_success,
    _mark_success,
    next_slot,
    parse_daily_time,
)
from csdn_auto.importer import KnowledgeImporter, clean_docx, clean_html, clean_pdf


def settings() -> Settings:
    return Settings(
        ai_base_url="https://example.test/v1",
        ai_api_key="test",
        ai_model="test",
        ai_connect_timeout=5,
        ai_timeout=10,
        csdn_cookie="SESSION=test",
        csdn_x_ca_key="203803574",
        csdn_x_ca_secret="secret",
        csdn_x_ca_nonce="",
        csdn_x_ca_signature="",
        csdn_article_id="",
        csdn_tags="python",
        csdn_category="",
        schedule_daily_time="08:00",
        schedule_timezone="Asia/Shanghai",
        rag_enabled=False,
        feed_history_path="/tmp/csdn_auto-test-feed-history.json",
    )


class ParseArticleTests(unittest.TestCase):
    def test_parses_title_and_description(self) -> None:
        article = parse_article(
            "# Python 定时任务\n\n这是正文内容，用于测试描述生成。",
            tags="Python,定时任务",
        )
        self.assertEqual(article.title, "Python 定时任务")
        self.assertTrue(article.description.startswith("这是正文内容"))
        self.assertEqual(article.tags, "Python,定时任务")

    def test_rejects_missing_title(self) -> None:
        with self.assertRaises(ValueError):
            parse_article("没有一级标题")

SAMPLE_URL = "https://huggingface.co/blog/qwen3-vl"

FILLER = (
    "这一步的作用是把模型权重和分词器分离加载，方便后续替换量化版本。"
    "如果你的机器内存不足，可以先加载分词器确认输入格式，再决定是否继续。"
    "官方示例默认使用 GPU，但在没有独显的笔记本上也能通过 CPU 推理跑通最小例子。"
)


def good_article(extra: str = "") -> str:
    body = "\n\n".join([FILLER] * 18)
    return f"""# Qwen3-VL 上手：学生党零成本跑通第一个例子

这是一段介绍。

{body}{extra}

## 环境准备

```bash
pip install transformers torch
```

## 上手步骤

1. 下载权重
2. 加载分词器

```python
from transformers import AutoTokenizer
tokenizer = AutoTokenizer.from_pretrained("Qwen/Qwen3-VL")
```

## 踩坑清单

1. 显存不足：改用 int4 量化
2. 分词器版本不匹配：升级 transformers
3. 下载中断：改用镜像

## 对学生怎么用

课程设计里可以做图文问答，简历上写清用了哪个模型和量化方案。

## 参考来源

- Qwen3-VL 官方博客：{SAMPLE_URL}
"""


class ArticleQualityTests(unittest.TestCase):
    def test_quality_gate_accepts_hands_on_article(self) -> None:
        self.assertEqual(article_quality_issues(good_article(), item_url=SAMPLE_URL), [])

    def test_quality_gate_rejects_hallucination_and_internal_paths(self) -> None:
        article = """# 一文看懂最新模型

使用后速度提升 300%，资料位于 imported/tools-abcd1234.md。我运行了官方脚本，输出如下。
"""
        issues = article_quality_issues(article, item_url=SAMPLE_URL)
        self.assertTrue(any("标题" in issue for issue in issues))
        self.assertTrue(any("代码块" in issue for issue in issues))
        self.assertTrue(any("百分比" in issue or "倍数" in issue for issue in issues))
        self.assertTrue(any("内部路径" in issue for issue in issues))
        self.assertTrue(any("运行结果" in issue for issue in issues))
        self.assertTrue(any("参考来源" in issue for issue in issues))

    def test_quality_gate_requires_source_link(self) -> None:
        issues = article_quality_issues(good_article(), item_url="https://example.test/x")
        self.assertTrue(any("原始链接" in issue for issue in issues))

    def test_quality_gate_rejects_thin_article(self) -> None:
        thin = good_article().replace(FILLER, "")
        issues = article_quality_issues(thin, item_url=SAMPLE_URL)
        self.assertTrue(any("太薄" in issue for issue in issues))

    def test_quality_gate_requires_citations_when_extra_context_is_used(self) -> None:
        issues = article_quality_issues(
            good_article(), item_url=SAMPLE_URL, require_citations=True
        )
        self.assertTrue(any("引用" in issue for issue in issues))


class AIClientTests(unittest.TestCase):
    def test_reports_proxy_error(self) -> None:
        session = Mock()
        session.post.side_effect = requests.exceptions.ProxyError("proxy unavailable")
        client = AIClient(settings(), session=session)
        with self.assertRaisesRegex(RuntimeError, "无法连接系统代理"):
            client._request_article("生成文章", temperature=0.7)


RSS_FEED = """<?xml version="1.0"?>
<rss version="2.0"><channel><title>Blog</title>
<item><title>Introducing Qwen3-VL</title>
<link>https://example.test/qwen3-vl</link>
<description>&lt;p&gt;Qwen3-VL is now available with a new tokenizer.&lt;/p&gt;</description>
<pubDate>Sun, 06 Dec 2026 08:00:00 GMT</pubDate></item>
<item><title>Old post</title><link>https://example.test/old</link></item>
</channel></rss>"""

ATOM_FEED = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>repo</title>
<entry><title>acme/agent-toolkit</title>
<link rel="alternate" href="https://github.com/acme/agent-toolkit"/>
<summary>A toolkit for building agents</summary>
<updated>2026-12-05T10:00:00Z</updated></entry>
</feed>"""


class FeedTests(unittest.TestCase):
    def test_parses_rss_items_with_dates(self) -> None:
        items = parse_feed(RSS_FEED, FeedSource("Blog", "https://example.test/feed", "blog"))
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].title, "Introducing Qwen3-VL")
        self.assertIn("Qwen3-VL is now available", items[0].summary)
        self.assertIsNotNone(items[0].published_at)

    def test_parses_atom_entries(self) -> None:
        items = parse_feed(
            ATOM_FEED, FeedSource("GH", "https://example.test/atom", "repo")
        )
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].url, "https://github.com/acme/agent-toolkit")
        self.assertEqual(items[0].kind, "repo")

    def test_malformed_feed_returns_empty_list(self) -> None:
        self.assertEqual(parse_feed("<not-xml", FeedSource("x", "y")), [])

    def test_dedupe_by_url_keeps_first(self) -> None:
        duplicated = [
            FeedItem("A", "one", "https://example.test/a"),
            FeedItem("B", "two", "https://example.test/a/"),
        ]
        self.assertEqual(len(dedupe_by_url(duplicated)), 1)

    def test_rank_skips_used_and_stale_items(self) -> None:
        now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
        fresh = FeedItem(
            "GH",
            "acme/agent-toolkit",
            "https://github.com/acme/agent-toolkit",
            "agent toolkit release",
            now - timedelta(days=1),
            "repo",
        )
        used = FeedItem(
            "Blog", "Introducing Qwen3", "https://example.test/used", "", now, "blog"
        )
        stale = FeedItem(
            "Blog", "Very old post", "https://example.test/old", "", now - timedelta(days=90), "blog"
        )
        ranked = rank_candidates(
            [fresh, used, stale], used_ids={used.item_id}, now=now, lookback_days=10
        )
        self.assertEqual([item.url for item in ranked], [fresh.url])

    def test_article_prompt_includes_material_and_link(self) -> None:
        item = FeedItem(
            "Hugging Face Blog",
            "Qwen3-VL",
            SAMPLE_URL,
            "多模态模型",
            datetime(2026, 12, 6, tzinfo=timezone.utc),
            "blog",
        )
        prompt = article_prompt(item, "官方 README 正文")
        self.assertIn("Qwen3-VL", prompt)
        self.assertIn(SAMPLE_URL, prompt)
        self.assertIn("官方 README 正文", prompt)
        self.assertIn("上手", BASE_SYSTEM_PROMPT)


class LocalKnowledgeBaseTests(unittest.TestCase):
    def test_retrieves_relevant_chunks_and_keeps_source(self) -> None:
        with TemporaryDirectory() as directory:
            knowledge = Path(directory)
            (knowledge / "transport.md").write_text(
                "MCP stdio 传输通过标准输入输出与子进程通信。",
                encoding="utf-8",
            )
            (knowledge / "other.txt").write_text(
                "数据库索引优化的一般介绍。", encoding="utf-8"
            )
            chunks = LocalKnowledgeBase(knowledge, chunk_size=200).retrieve(
                "MCP stdio 传输", top_k=1
            )
            self.assertEqual(len(chunks), 1)
            self.assertEqual(chunks[0].source, "transport.md")
            self.assertIn("标准输入输出", format_context(chunks))

    def test_context_exposes_title_and_public_url_not_internal_path(self) -> None:
        with TemporaryDirectory() as directory:
            knowledge = Path(directory)
            (knowledge / "Tools-abcd1234.md").write_text(
                "<!-- source: https://raw.githubusercontent.com/modelcontextprotocol/"
                "modelcontextprotocol/main/docs/specification/2026-07-28/server/tools.mdx -->\n\n"
                "# Tools\n\nMCP Tools are model-controlled operations with input schemas.",
                encoding="utf-8",
            )
            chunks = LocalKnowledgeBase(knowledge).retrieve("MCP Tools", top_k=1)
            context = format_context(chunks)
            self.assertIn("标题: Tools", context)
            self.assertIn(
                "https://modelcontextprotocol.io/specification/2026-07-28/server/tools",
                context,
            )
            self.assertNotIn("Tools-abcd1234.md", context)
            self.assertNotIn("imported/", context)
            self.assertNotIn("raw.githubusercontent.com", context)

    def test_missing_directory_falls_back_to_empty_results(self) -> None:
        with TemporaryDirectory() as directory:
            missing = Path(directory) / "missing"
            self.assertEqual(LocalKnowledgeBase(missing).retrieve("MCP"), [])


class VectorKnowledgeBaseTests(unittest.TestCase):
    def test_incrementally_indexes_and_retrieves_with_source(self) -> None:
        with TemporaryDirectory() as directory:
            document_path = Path(directory) / "mcp.md"
            document_path.write_text("MCP Tool 需要服务端授权。", encoding="utf-8")
            provider = Mock()
            provider.embed.side_effect = [[[0.9, 0.1]], [[1.0, 0.0]]]
            collection = Mock()
            collection.get.return_value = {"ids": []}
            collection.count.return_value = 1
            collection.query.return_value = {
                "documents": [["MCP Tool 需要服务端授权。"]],
                "metadatas": [[{"source": "mcp.md"}]],
                "distances": [[0.1]],
            }
            chroma_client = Mock()
            chroma_client.get_or_create_collection.return_value = collection

            knowledge = PersistentVectorKnowledgeBase(
                LocalKnowledgeBase(directory),
                provider,
                Path(directory) / "vectors",
                query_instruction="retrieve MCP documents",
                chroma_client=chroma_client,
            )
            chunks = knowledge.retrieve("MCP 授权", top_k=3)

            collection.upsert.assert_called_once()
            self.assertEqual(provider.embed.call_count, 2)
            self.assertEqual(
                provider.embed.call_args_list[0].kwargs["instruction"], ""
            )
            self.assertEqual(
                provider.embed.call_args_list[1].kwargs["instruction"],
                "retrieve MCP documents",
            )
            self.assertEqual(chunks[0].source, "mcp.md")
            self.assertEqual(chunks[0].score, 0.9)

    def test_sync_deletes_vectors_for_removed_documents(self) -> None:
        with TemporaryDirectory() as directory:
            collection = Mock()
            collection.get.return_value = {"ids": ["stale-id"]}
            chroma_client = Mock()
            chroma_client.get_or_create_collection.return_value = collection
            knowledge = PersistentVectorKnowledgeBase(
                LocalKnowledgeBase(directory),
                Mock(),
                Path(directory) / "vectors",
                chroma_client=chroma_client,
            )
            self.assertEqual(knowledge.sync(), 0)
            collection.delete.assert_called_once_with(ids=["stale-id"])

    def test_sync_updates_metadata_without_regenerating_embeddings(self) -> None:
        with TemporaryDirectory() as directory:
            document = Path(directory) / "tools.md"
            document.write_text(
                "# MCP Tools\n\nMCP Tools are model-controlled operations with schemas.",
                encoding="utf-8",
            )
            documents = LocalKnowledgeBase(directory)
            chunk = documents.chunks()[0]
            chunk_id = PersistentVectorKnowledgeBase._chunk_id(chunk)
            collection = Mock()
            collection.get.return_value = {
                "ids": [chunk_id],
                "metadatas": [{"source": "tools.md"}],
            }
            chroma_client = Mock()
            chroma_client.get_or_create_collection.return_value = collection
            provider = Mock()
            knowledge = PersistentVectorKnowledgeBase(
                documents,
                provider,
                Path(directory) / "vectors",
                chroma_client=chroma_client,
            )
            self.assertEqual(knowledge.sync(), 0)
            provider.embed.assert_not_called()
            collection.update.assert_called_once()
            metadata = collection.update.call_args.kwargs["metadatas"][0]
            self.assertEqual(metadata["title"], "MCP Tools")

    def test_embedding_provider_preserves_api_result_order(self) -> None:
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "data": [
                {"index": 1, "embedding": [0.0, 1.0]},
                {"index": 0, "embedding": [1.0, 0.0]},
            ]
        }
        session = Mock()
        session.post.return_value = response
        provider = OpenAIEmbeddingProvider(
            "https://embedding.test/v1",
            "key",
            "embedding-model",
            dimensions=1024,
            failover_enabled=True,
            session=session,
        )
        self.assertEqual(
            provider.embed(["first", "second"], instruction="retrieve documents"),
            [[1.0, 0.0], [0.0, 1.0]],
        )
        request = session.post.call_args
        self.assertEqual(request.kwargs["headers"]["X-Failover-Enabled"], "true")
        self.assertEqual(request.kwargs["json"]["dimensions"], 1024)
        self.assertEqual(
            request.kwargs["json"]["instruction"], "retrieve documents"
        )


class KnowledgeImporterTests(unittest.TestCase):
    def test_html_removes_navigation_scripts_and_footer(self) -> None:
        html = """
        <html><head><title>MCP 安全</title><script>bad()</script></head>
        <body><nav>导航栏</nav><article><h1>MCP Tool 安全</h1>
        <p>MCP Server 必须把工具参数视为不可信输入，并在服务端进行授权检查。</p>
        </article><footer>版权信息</footer></body></html>
        """
        document = clean_html(html, "https://example.test/mcp-security")
        self.assertEqual(document.title, "MCP Tool 安全")
        self.assertIn("不可信输入", document.markdown)
        self.assertNotIn("导航栏", document.markdown)
        self.assertNotIn("版权信息", document.markdown)
        self.assertNotIn("bad()", document.markdown)

    def test_arxiv_page_keeps_only_title_and_abstract(self) -> None:
        html = """
        <html><body><nav>browse</nav><h1 class="title">Title: Retrieval-Augmented Generation</h1>
        <blockquote class="abstract">Abstract: A sufficiently long description of retrieval-augmented
        generation that combines parametric and non-parametric memory for knowledge-intensive tasks.</blockquote>
        <section>Submission history and unrelated recommendation widgets</section></body></html>
        """
        document = clean_html(html, "https://arxiv.org/abs/2005.11401")
        self.assertEqual(document.title, "Retrieval-Augmented Generation")
        self.assertIn("non-parametric memory", document.markdown)
        self.assertNotIn("Submission history", document.markdown)

    def test_docx_preserves_headings_and_tables(self) -> None:
        from docx import Document

        document = Document()
        document.add_heading("MCP 实践指南", level=1)
        document.add_paragraph("这是一段足够长的 MCP 知识库说明，用于验证 Word 正文提取与格式保留。")
        table = document.add_table(rows=2, cols=2)
        table.cell(0, 0).text = "能力"
        table.cell(0, 1).text = "用途"
        table.cell(1, 0).text = "Tools"
        table.cell(1, 1).text = "执行操作"
        data = BytesIO()
        document.save(data)

        cleaned = clean_docx(data.getvalue(), "guide.docx")
        self.assertEqual(cleaned.title, "MCP 实践指南")
        self.assertIn("# MCP 实践指南", cleaned.markdown)
        self.assertIn("| 能力 | 用途 |", cleaned.markdown)

    def test_scanned_pdf_is_rejected_with_ocr_message(self) -> None:
        from pypdf import PdfWriter

        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        data = BytesIO()
        writer.write(data)
        with self.assertRaisesRegex(ValueError, "OCR"):
            clean_pdf(data.getvalue(), "scan.pdf")

    def test_imports_local_markdown_to_imported_directory(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.md"
            source.write_text(
                "# MCP Resources\n\nMCP Resources 用于向客户端提供可读取的上下文，"
                "应保留稳定的 URI 和清晰的来源信息。",
                encoding="utf-8",
            )
            output = root / "knowledge" / "imported"
            result = KnowledgeImporter(output).import_one(str(source))
            saved = result.output_path.read_text(encoding="utf-8")
            self.assertTrue(result.output_path.is_file())
            self.assertEqual(saved.count("# MCP Resources"), 1)
            self.assertEqual(len(re.findall(r"^#\s+", saved, flags=re.M)), 1)
            self.assertIn("<!-- source:", saved)

    def test_url_markdown_is_not_treated_as_html(self) -> None:
        response = Mock()
        response.raise_for_status.return_value = None
        response.headers = {"Content-Type": "text/plain; charset=utf-8"}
        response.encoding = "utf-8"
        response.iter_content.return_value = [
            "# MCP Transport\n\nstdio 传输适合本地子进程通信，"
            "Streamable HTTP 适合远程服务连接。".encode("utf-8")
        ]
        session = Mock()
        session.get.return_value = response
        with TemporaryDirectory() as directory:
            result = KnowledgeImporter(directory, session=session).import_one(
                "https://raw.example.test/transport.md"
            )
            saved = result.output_path.read_text(encoding="utf-8")
            self.assertIn("stdio 传输", saved)
            self.assertNotIn("<html", saved)

    def test_markdown_finds_title_after_badges(self) -> None:
        response = Mock()
        response.raise_for_status.return_value = None
        response.headers = {"Content-Type": "text/plain"}
        response.encoding = "utf-8"
        response.iter_content.return_value = [
            b"[build badge](https://example.test)\n\n# Chroma\n\n"
            b"Chroma is an open-source database for AI applications with embeddings."
        ]
        session = Mock()
        session.get.return_value = response
        with TemporaryDirectory() as directory:
            result = KnowledgeImporter(directory, session=session).import_one(
                "https://raw.example.test/README.md"
            )
            self.assertEqual(result.title, "Chroma")

    def test_markdown_code_comments_are_not_treated_as_headings(self) -> None:
        response = Mock()
        response.raise_for_status.return_value = None
        response.headers = {"Content-Type": "text/plain"}
        response.encoding = "utf-8"
        response.iter_content.return_value = [
            b"```bash\npip install chromadb\n# this is a shell comment\n```\n\n"
            b"A sufficiently long explanation about persistent vector storage and retrieval."
        ]
        session = Mock()
        session.get.return_value = response
        with TemporaryDirectory() as directory:
            result = KnowledgeImporter(directory, session=session).import_one(
                "https://raw.githubusercontent.com/chroma-core/chroma/main/README.md"
            )
            saved = result.output_path.read_text(encoding="utf-8")
            self.assertEqual(result.title, "chroma")
            self.assertIn("# this is a shell comment", saved)
            self.assertNotIn("## this is a shell comment", saved)

    def test_mdx_removes_frontmatter_imports_and_component_tags(self) -> None:
        response = Mock()
        response.raise_for_status.return_value = None
        response.headers = {"Content-Type": "text/plain"}
        response.encoding = "utf-8"
        response.iter_content.return_value = [
            b"---\ntitle: MCP Tool Specification\n---\nimport Card from './Card'\n"
            b"<Note>Tools are model-controlled capabilities with schemas and execution rules.</Note>"
        ]
        session = Mock()
        session.get.return_value = response
        with TemporaryDirectory() as directory:
            result = KnowledgeImporter(directory, session=session).import_one(
                "https://raw.example.test/tools.mdx"
            )
            saved = result.output_path.read_text(encoding="utf-8")
            self.assertIn("# MCP Tool Specification", saved)
            self.assertIn("Tools are model-controlled", saved)
            self.assertNotIn("import Card", saved)
            self.assertNotIn("<Note>", saved)

    def test_reimport_replaces_old_file_for_same_source(self) -> None:
        with TemporaryDirectory() as directory:
            source = Path(directory) / "source.md"
            source.write_text(
                "# First Title\n\n第一版内容足够长，用于验证同一来源重新导入时会替换旧文件。"
                "这些补充文字用来模拟真实的知识文档段落。",
                encoding="utf-8",
            )
            output = Path(directory) / "imported"
            importer = KnowledgeImporter(output)
            first = importer.import_one(str(source))
            source.write_text(
                "# Second Title\n\n第二版内容足够长，用于验证内容和标题变更后不会留下重复文档。"
                "这些补充文字用来模拟更新后的知识文档段落。",
                encoding="utf-8",
            )
            second = importer.import_one(str(source))
            self.assertFalse(first.output_path.exists())
            self.assertTrue(second.output_path.exists())
            self.assertEqual(len(list(output.glob("*.md"))), 1)


class SchedulerTests(unittest.TestCase):
    def test_waits_until_daily_slot(self) -> None:
        now = datetime(2026, 12, 7, 7, 59, tzinfo=timezone.utc)
        self.assertFalse(_is_due(now, None, "08:00"))
        self.assertTrue(_is_due(datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc), None, "08:00"))

    def test_only_publishes_once_per_day(self) -> None:
        published = datetime(2026, 12, 7, 8, 5, tzinfo=timezone.utc)
        self.assertFalse(
            _is_due(datetime(2026, 12, 7, 20, 0, tzinfo=timezone.utc), published, "08:00")
        )
        self.assertTrue(
            _is_due(datetime(2026, 12, 8, 8, 1, tzinfo=timezone.utc), published, "08:00")
        )

    def test_previous_day_success_does_not_block_today(self) -> None:
        yesterday = datetime(2026, 12, 6, 8, 30, tzinfo=timezone.utc)
        self.assertTrue(
            _is_due(datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc), yesterday, "08:00")
        )

    def test_next_slot_rolls_over(self) -> None:
        now = datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)
        self.assertEqual(next_slot(now, "08:00").day, 8)
        self.assertEqual(parse_daily_time("8:05"), (8, 5))

    def test_rejects_invalid_daily_time(self) -> None:
        with self.assertRaises(ValueError):
            parse_daily_time("25:00")
        with self.assertRaises(ValueError):
            parse_daily_time("8点")

    def test_persists_last_success(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "scheduler.json"
            published_at = datetime(2026, 7, 30, 9, 0, tzinfo=timezone.utc)
            _mark_success(published_at, path)
            self.assertEqual(_last_success(path), published_at)


class CSDNClientTests(unittest.TestCase):
    def test_payload_contains_markdown_and_html(self) -> None:
        client = CSDNClient(settings())
        payload = client.build_payload(
            GeneratedArticle(
                title="测试",
                markdown="# 测试\n\n```python\nprint('ok')\n```",
                description="描述。",
                tags="Spring Boot 3,Redis",
            )
        )
        self.assertEqual(payload["markdowncontent"], "# 测试\n\n```python\nprint('ok')\n```")
        self.assertIn("<code", payload["content"])
        self.assertEqual(payload["tags"], "Spring Boot 3,Redis")
        self.assertEqual(payload["status"], 0)

    def test_payload_uses_configured_tags_as_fallback(self) -> None:
        client = CSDNClient(settings())
        payload = client.build_payload(
            GeneratedArticle(title="测试", markdown="# 测试\n\n正文", description="描述。")
        )
        self.assertEqual(payload["tags"], "python")

    def test_publish_checks_business_code(self) -> None:
        session = Mock()
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"code": 401, "msg": "未登录"}
        session.post.return_value = response
        client = CSDNClient(settings(), session=session)
        with self.assertRaisesRegex(RuntimeError, "发布失败"):
            client.publish(
                GeneratedArticle(title="标题", markdown="# 标题\n\n正文", description="正文。")
            )


if __name__ == "__main__":
    unittest.main()
