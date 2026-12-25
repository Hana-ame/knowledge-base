# KB v4 tools（Clean-Slate 本地知识库工具）

本目录只放 **HTTP 服务与索引/检索/审校/校验工具**，**不含任何知识内容**（没有 `kb/`、`journal/` 节点正文，也没有语料 SQLite）。全部脚本仅用 Python 标准库（Python 3.10+），无第三方依赖。

对应知识库布局（部署时把本目录内容拷到你的 KB 根）：

```text
<kb-root>/
  kb/{facts,runbooks,pitfalls,decisions}/   # 你的知识节点 Markdown
  journal/YYYY/MM/                          # 工作日志 Markdown
  schema/kb.yaml                            # 由本仓库 v4/schema/kb.yaml 提供
  tools/kb.py                               # 由本仓库 v4/tools/ 提供
  tools/kb_http.py
  tools/build_packs.py
  tools/distill_core.py
  tools/redteam_audit.py
  kb_http.json                              # 从 kb_http.example.json 复制后修改
  .cache/                                   # 自动生成的索引/视图（不提交）
```

## 五个工具

| 文件 | 作用 |
|---|---|
| `tools/kb.py` | 单一 CLI：`q` FTS5 检索（含 2 字短词融合/回退）、`get` 取节点、`put` 写入（Agent 默认 `draft/E0`）、`review --approve` 审校晋升（要求 `--reviewed-by` 同时含 `human` 与 `gemini`）、`check` 校验、`build` 重建索引/仪表盘、`run` 执行带 `@kb` 契约的工具、`ui` 只读静态浏览 |
| `tools/kb_http.py` | 只读本地 HTTP 服务：全局搜索、节点浏览、反向链接、JSON API；支持 `kb_http.json` 多站点（Host 匹配）/多 path/白名单（`scopes`、`buckets`、`tags`、`exclude_tags`、`states`）/token 鉴权（`KB_HTTP_TOKEN` 环境变量优先，其次 `token_file`）；配置解析失败 fail-closed；未认证 `/health` 只回 `{"status":"ok"}` |
| `tools/redteam_audit.py` | 工程红队回归：检索排序/短词召回/JSON 输出/写入隔离/链接一致/WAL 体积/单端并发等检查（临时写 `.cache/redteam-tmp` 后清理，不改正式节点） |
| `tools/build_packs.py` | 迁移辅助：把旧库 Markdown（默认旧 `notes/`，可用 `--source-dir`）压成只读 FTS5 SQLite 语料包（`corpora/bili.sqlite`、`legacy-v1.sqlite` + `.sha256`）；本仓库不带知识正文 |
| `tools/distill_core.py` | 迁移辅助：从旧库 `notes/` 按确定性规则蒸馏核心笔记为 v4 节点（默认 dry-run，`--apply` 才写盘；带 `.cache/distill-report.json` 范围保护）；本仓库不带知识正文 |

## 常用命令

```bash
# 在 <kb-root> 下（Windows / WSL 任选一端，但同一时刻只允许一端访问 SQLite）
python tools/kb.py build --force
python tools/kb.py q "关键词"
python tools/kb.py q "关键词" --scope all --timeline
python tools/kb.py get k_xxxxxxxxxx
python tools/kb.py check
python tools/redteam_audit.py
python tools/kb.py ui --build-only           # 生成 .cache/views/index.html + 节点页 + dashboard

# HTTP 只读服务
python tools/kb_http.py --host 127.0.0.1 --port 8765
# 配置：复制 kb_http.example.json 到 <kb-root>/kb_http.json 并按需改 hosts/token_file
# 鉴权：export KB_HTTP_TOKEN=... 或在 kb_http.json 的 token_file 指向仓库外文件（600），不要把真实 token 提交 Git
```

## 写入与检索约定（v4）

- 默认只查 `core` 的 `active` 节点；`--scope tools|bili|legacy|all` 扩展层；`--fallback` 仅在显式传入时补充查旧语料。
- 引用统一 `[[k_xxxxxxxxxx]]`（禁止相对 `.md` 链接）；tags ≤3（小写短词）。
- `author=agent` 只能写 `draft/E0–E1`，不能自升 active；人工审校用 `review --approve <id> --evidence E1|E2|E3 --reviewed-by "human+gemini"`；`runbooks`/`decisions` 最低 E2。
- 索引 `.cache/index.sqlite` 可随时由 `kb build --force` 重建；**不要把 `.cache/`、`corpora/*.sqlite`、token 或任何知识正文提交到本仓库**。

## 边界

本目录原样来自本地 KB v4 的 `kb-staging/tools` 与 `schema`（2026-12-26 发布），仅做工具公开；知识节点正文与语料包留在各自本机知识库，不在 GitHub。旧 v1 Go server 仍在 `main` 分支的 `server/`，本目录是独立 v4 工具集。