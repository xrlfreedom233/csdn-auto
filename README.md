# CSDN 自动发文（AI 新工具上手）

每天固定时间从公开源抓取 AI 领域的新模型、新工具、新开源项目，自动写成一篇面向大学生的「上手实操」文章，发布到 CSDN。

选题不靠随机枚举，而是当天真实的行业动态：GitHub Trending、Hugging Face / OpenAI / Google / DeepMind 官方博客、arXiv cs.AI。抓到素材后会尽量取回原文正文（GitHub 仓库直接读 README），作为写作的事实依据，减少模型编造。

## 流程

1. **抓取**：并发请求 6 个 RSS/Atom 源，解析成统一条目，按 URL 去重。
2. **选题**：过滤掉商业案例、政策公告、非 AI 仓库、太老的条目和写过的条目，按「能否上手 + 是否新鲜」打分取第一名。
3. **取正文**：GitHub 仓库取 `README.md`，其他页面做正文提取，截断到 6000 字。
4. **生成**：调用 OpenAI 兼容接口写 2000~4000 字上手文，结构固定（这是什么 → 值不值得学 → 环境准备 → 上手步骤 → 关键概念 → 踩坑清单 → 对学生怎么用 → 参考来源）。
5. **质检**：10 条确定性规则（见下），不通过自动修订一次，仍不过就放弃本轮，不会发出去。
6. **发布**：Markdown 转 HTML，带 HMAC-SHA256 动态签名调用 CSDN `saveArticle`。

产物：Markdown 存 `output/`，发布结果存 `.state/last_publish.json`，已写过的选题存 `.state/feed_history.json`，调度状态存 `.state/scheduler.json`。

## 安装与配置

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

必填项：

- `AI_BASE_URL`、`AI_API_KEY`、`AI_MODEL`：OpenAI 兼容的对话服务。
- `CSDN_COOKIE`：浏览器里发布请求的完整 Cookie。
- `CSDN_X_CA_SECRET`：CSDN 签名密钥，推荐配置；没有时可用抓包的 `CSDN_X_CA_NONCE` + `CSDN_X_CA_SIGNATURE` 临时联调。

常用可选项：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `SCHEDULE_DAILY_TIME` | `08:00` | 每天发布的时间点（HH:MM），只在 `schedule` 模式生效 |
| `SCHEDULE_TIMEZONE` | `Asia/Shanghai` | 调度时区 |
| `FEED_LOOKBACK_DAYS` | `10` | 只考虑最近多少天的素材，太老的直接丢弃 |
| `FEED_TIMEOUT` | `20` | 单个抓取源的超时秒数 |
| `FEED_SOURCES` | 空（用内置 6 个源） | 自定义源，格式 `名称\|URL\|类型`，多条用 `;` 分隔，类型可填 `blog`/`repo`/`paper` |
| `ARTICLE_MIN_CHARS` / `ARTICLE_MAX_CHARS` | `2000` / `6500` | 正文字符数上下限，低于下限判为内容太薄 |
| `ARTICLE_CONTEXT_CHARS` | `6000` | 注入提示词的原文正文长度上限 |
| `AI_TIMEOUT` | `180` | 单次生成最长等待秒数 |
| `AI_DISABLE_THINKING` | `false` | 对支持思考模式的模型关闭思考，降低耗时 |
| `RAG_ENABLED` | `false` | 是否额外用本地 `knowledge/` 做补充检索；默认关闭 |

## 运行

先看今天能写什么，不调用 AI：

```bash
python -m csdn_auto feeds --limit 10
```

只生成 Markdown、不发布：

```bash
python -m csdn_auto publish --dry-run
```

立即生成并发布（会同时更新调度状态，当天定时任务不会重复发）：

```bash
python -m csdn_auto publish
```

启动常驻定时任务：

```bash
python -m csdn_auto schedule
```

`schedule` 启动时如果当天已过发布时间点且还没发过，会立刻补发一篇，之后每天只在 `SCHEDULE_DAILY_TIME` 发一次。失败时记录日志并等 5 分钟重试，不会跳过当天。

## 发布前质检规则

`article_quality_issues()` 会拦这些情况，命中任意一条就触发一次自动修订：

- 标题不在 10~45 字，或缺少「上手/实测/试跑/跑通/踩坑/怎么用」钩子，或用了「震惊/必看/秒杀/吊打/封神」等标题党词。
- 正文没有带语言标注的代码块。
- 缺少「环境准备」「踩坑」「学生用途」「参考来源」小节。
- 文末没有给出本次素材的原始链接。
- 可见字符数低于 `ARTICLE_MIN_CHARS` 或高于 `ARTICLE_MAX_CHARS`。
- 出现无出处的百分比、倍数、性能数字。
- 出现 `knowledge/`、`imported/`、`.state/`、哈希文件名等内部路径。
- 声称了并未真实执行的结果，例如「我运行了」「实测耗时」「测试通过」。

最后一条是有意加的：AI 没有真的运行过这个工具，文章里只能写「预期输出（以官方文档为例）」，不能假装跑过。这条规则配合「原文正文注入」一起用，是这套流程可信度的主要来源。

## 知识库（可选）

`knowledge/` 可以放自己的补充资料，导入网页或文档：

```bash
python -m csdn_auto import-knowledge https://example.com/doc ./资料/内部实践.docx
```

导入结果默认写到 `knowledge/imported/`。默认 `RAG_ENABLED=false`，因为本地资料和当天抓到的前沿素材通常不是同一个话题，强行注入反而增加编造风险；确认资料库确实覆盖目标领域后再打开。

## 部署

生产环境用 systemd 守护即可：

```ini
[Unit]
Description=CSDN auto publisher
After=network-online.target

[Service]
WorkingDirectory=/opt/csdn_auto
ExecStart=/opt/csdn_auto/.venv/bin/python -m csdn_auto schedule
Restart=always
RestartSec=30

[Install]
WantedBy=multi-user.target
```

注意两点：

- `WorkingDirectory` 必须是项目根目录，因为程序按相对路径读写 `output/`、`.state/`、`knowledge/`。
- CSDN Cookie 会过期。过期后日志里每 5 分钟出现一次 `CSDN 发布失败：...`，需要重新登录抓 Cookie 并重启服务。

## 关于 CSDN 签名

抓包里的 `x-ca-nonce` 与 `x-ca-signature` 是一组签名值，可能过期或触发防重放。程序支持配置 `CSDN_X_CA_SECRET` 后按 API Gateway 的 HMAC-SHA256 规范动态生成；如果 CSDN 前端换了签名规则，应以浏览器最新请求为准更新 `make_signature()`。HTTP 200 也不代表业务成功，程序还会检查响应 JSON 的 `code` 是否为 200。
