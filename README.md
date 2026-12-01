# 快递投诉助手 (Browser Complaint Agent)

基于 **Playwright + Dify RAG** 的智能投诉机器人：脚本接管本机 Edge 进入中通在线客服，把客服的每条回复交给 Dify 知识库应用处理，再把 AI 生成的话术发回客服，实现多轮自动谈判；同时提供 SSE 网页实时查看每一次 Dify API 调用明细。

## 核心亮点

- **浏览器自动化接管**：基于 Playwright 直接接管网页客服窗口，免去手动繁琐操作，全程自动发起沟通。
- **RAG 话术引擎**：结合 Dify 知识库与 RAG 技术，根据对方回复自动改写诉求、分段生成话术，实现多轮“扯皮”谈判。
- **固定配置免登录**：支持配置固定 Edge 浏览器资料目录，持久化登录状态，一次配置即可长期自动代投诉。
- **全链路实时留痕**：集成 SSE（Server-Sent Events）技术，提供实时日志可视化页面，全程追踪 AI 谈判进度与 Token 消耗。

---

## 功能特性

- **浏览器窗口复用**：通过固定调试端口（`9222`）接管同一个 Edge 实例，不会反复新开窗口
- **登录一次即可**：固定浏览器资料目录 + `zto_state.json` Cookie 备份，重启 Edge / 重启脚本都能自动恢复登录
- **自动进入客服**：从官网「在线客服」入口进入，未登录时自动点开登录弹窗，由人工完成后自动继续
- **首轮口语化**：把「快递单号 + 投诉原因」交给 Dify 改写成日常用户口吻的诉求，再发给客服
- **多轮自动对话**：轮询消息区抓取客服新消息 → Dify 处理 → 200 字分段发回，保持同一 `conversation_id`
- **知识库来源可见**：每轮在日志中打印命中的知识库文档与相似度
- **实时调用日志页**：Flask + SSE 页面，逐条滚动展示请求、回答、来源、Token、耗时
- **Dify 历史记录**：直接从 Dify 数据库读取该应用的全部历史消息，支持分页与关键词搜索
- **Dify 自动拉起**：连不上 Dify 时自动启动 WSL 中的容器并等待就绪

---

## 工作原理

```
┌──────────────┐   读取对方消息    ┌──────────────┐
│ 中通在线客服  │ ───────────────► │               │
│ (Edge 窗口)   │                  │  zto_auto_    │
│              │ ◄─────────────── │  sender.py    │
└──────────────┘   发送 AI 回复    │               │
                                  │  Playwright   │
                                  │  + tkinter    │
                                  └──────┬───────┘
                                         │ HTTP (Bearer app-xxx)
                                         ▼
                                  ┌──────────────┐
                                  │  Dify 应用    │
                                  │ 电商投诉Agent  │
                                  │ + 知识库      │
                                  └──────┬───────┘
                    ┌────────────────────┴────────────────────┐
                    │                                         │
          dify_api_calls.jsonl                      PostgreSQL · messages
          （每次调用追加）                            （Dify 全量历史消息）
                    │                                         │
                    └────────────────┬────────────────────────┘
                                     ▼
                              ┌──────────────┐
                              │ dify_log_    │
                              │ server.py    │
                              │  :5050 网页  │
                              └──────────────┘
```

对话流程：

1. 填写快递单号与投诉原因 → 点击「开始 AI 对话」
2. 首轮：Dify 将诉求改写为自然口语 → 发送到中通客服
3. 轮询消息区，检测到客服新消息 → 带上单号上下文请求 Dify
4. Dify 返回一句话术 → 按 200 字上限分段发回客服
5. 循环执行，直到手动「停止」或达到最大轮数

---

## 目录结构

```
快递投诉助手/
├── default/
│   ├── zto_auto_sender.py      # 主程序（tkinter 界面 + Playwright 自动对话）
│   ├── run_zto.bat             # 无控制台窗口启动主程序
│   ├── zto_state.json          # 登录态备份（自动生成，勿提交）
│   ├── zto_dify_session.json   # Dify 会话 ID（自动生成，勿提交）
│   ├── dify_api_calls.jsonl    # Dify 调用明细（自动生成，勿提交）
│   └── edge_profile_zto/       # Edge 资料目录（自动生成，勿提交）
├── 快递客服/
│   ├── 快递客服知识库.md        # 上传到 Dify 知识库的原始文档
│   └── 电商客服知识库话术.csv   # 话术补充素材
├── dify_client.py              # Dify 开放 API 客户端（零第三方依赖）
├── dify_log_server.py          # Flask 实时调用日志页面
├── requirements.txt
├── .env.example                # 配置模板，复制为 .env 后填写
└── README.md
```

---

## 环境要求

| 依赖 | 说明 |
|---|---|
| Windows 10/11 | 脚本依赖本机 Edge 与 Windows 窗口机制 |
| Microsoft Edge | 使用 `channel="msedge"`，无需 Playwright 下载浏览器 |
| Python 3.10+ | 开发环境为 Python 3.13 |
| Dify | 本地部署（推荐 WSL2 + Docker Compose），需创建并发布应用、开启 API |
| Flask | 仅日志页面需要 |

安装依赖：

```powershell
python -m pip install playwright flask
```

---

## 快速开始

### 1. 准备 Dify

确保 Dify 容器已启动，并能访问 API：

```bash
cd /mnt/f/DockerSetup/dify/docker && docker compose up -d
# 等 1~3 分钟，直到：
curl -s -o /dev/null -w "%{http_code}" http://localhost/v1/parameters
# 返回 401（未带密钥）或 200 即表示就绪
```

在 Dify 控制台创建「对话型」应用，配置模型与知识库，发布后到「访问 API」创建密钥（`app-xxxx`）。

### 2. 启动主程序

双击 `default/run_zto.bat`（无黑框，直接弹界面），然后：

1. 点「启动 Edge 并打开中通客服」
2. 若提示未登录，在弹出的 Edge 中扫码 / 短信验证码登录（只需一次）
3. 填快递单号、选择或输入投诉原因
4. 点「开始 AI 对话」

### 3. 启动调用日志页面（可选）

```powershell
python dify_log_server.py
```

浏览器打开 <http://127.0.0.1:5050>，页面会实时滚动出每一次 Dify 调用。

---

## 配置说明

### 环境变量（可选）

| 变量 | 默认值 | 说明 |
|---|---|---|
| `DIFY_BASE_URL` | `http://localhost/v1` | Dify 服务地址 |
| `DIFY_API_KEY` | 无（必填） | 应用 API 密钥，从环境变量或同目录 `.env` 读取 |
| `DIFY_USER` | `after-sale-001` | Dify 侧的调用方标识 |

> 配置方式：把 `.env.example` 复制为 `.env`，填入从 Dify「访问 API」页创建的 `app-xxxx` 密钥。`.env` 已被 `.gitignore` 忽略，不会提交到仓库。

### 脚本内常量

| 位置 | 常量 | 说明 |
|---|---|---|
| `zto_auto_sender.py` | `DEBUG_PORT` | Edge 调试端口，默认 `9222` |
| `zto_auto_sender.py` | `SEND_LIMIT` | 单条消息上限，默认 `200` |
| `zto_auto_sender.py` | `WSL_DISTRO` | Dify 所在 WSL 发行版，默认 `DifyUbuntu` |
| `zto_auto_sender.py` | `DIFY_COMPOSE_DIR` | Dify compose 目录 |
| `zto_auto_sender.py` | `REASON_OPTIONS` | 投诉原因下拉预设项 |
| `dify_log_server.py` | 端口 `5050` | 日志页面端口 |

---

## Dify API 说明

调用的是 Dify 开放 API 的对话接口：

```
POST {base_url}/chat-messages
Authorization: Bearer app-xxxx
Content-Type: application/json

{
  "inputs": {},
  "query": "用户问题",
  "response_mode": "blocking",      // 或 streaming
  "conversation_id": "上一轮的会话ID",
  "user": "zto-agent"
}
```

响应中：

- `answer`：AI 回答（已自动剔除 deepseek 的 `<think>` 推理段）
- `conversation_id`：多轮上下文标识
- `metadata.retriever_resources`：知识库命中来源（文档名、相似度、片段）
- `metadata.usage`：Token 与耗时

`dify_client.py` 还封装了 `chat` / `chat_stream` / `get_parameters` / `feedback` / `list_conversations` / `get_messages` / `stop`，可直接复用到其他项目：

```python
from dify_client import DifyClient

client = DifyClient()
r = client.chat("快递单号：78123456789，快件丢失")
print(r.answer)
print(r.sources)   # 知识库来源
```

---

## 实时调用日志页面

启动方式：

```powershell
python dify_log_server.py
```

浏览器打开 <http://127.0.0.1:5050>，页面顶部有两个视图：

### 实时调用

- 数据源：`default/dify_api_calls.jsonl`（脚本每次调用追加一行）
- 传输方式：SSE（`/stream`），新调用毫秒级推送，无需刷新
- 能力：连接状态、调用次数、累计 Token、关键词过滤、暂停、清屏
- 字段：时间、类型（首轮改写 / 对话回复）、请求、回答、知识库来源、Token、耗时、会话 ID、错误信息

### Dify 历史记录

- 数据源：直接查询 Dify 的 PostgreSQL（`messages` 表），可看到**所有**历史消息，包括脚本之外的渠道
- 能力：分页（每页 20 条）、按提问 / 回答关键词搜索、显示成功 / 失败状态
- 字段：时间、状态、Token 合计、耗时、提问、回答、错误信息
- 接口：`GET /api/history?page=1&limit=20&keyword=关键词`
- 依赖：WSL 与 Dify 容器需在运行；实现方式为 `wsl → docker exec → psql`

相关配置（可用环境变量覆盖）：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `DIFY_APP_ID` | 当前应用 ID | 要查询历史记录的应用 |
| `DIFY_WSL_DISTRO` | `DifyUbuntu` | Dify 所在的 WSL 发行版 |
| `DIFY_DB_CONTAINER` | `docker-db_postgres-1` | PostgreSQL 容器名 |
| `DIFY_DB_NAME` | `dify` | 数据库名 |

> 换了 Dify 应用或重建了容器后，需要同步修改这些值，否则历史记录会查不到或报错。

---

## 常见问题

**连不上 Dify（WinError 10061 / 502）**

WSL 空闲会被回收，Dify 容器随之停止；冷启动后 API 还需要约 1~3 分钟。脚本已内置自动拉起并等待，日志会显示「等待 Dify 启动中…」；也可手动执行：

```powershell
Start-Process wsl.exe -ArgumentList '-d','DifyUbuntu','-e','bash','-lc','cd /mnt/f/DockerSetup/dify/docker && docker compose up -d && exec sleep infinity'
```

**提示未登录 / 登录后又不跳转**

Cookie 已过期时会在官网弹出登录窗，人工登录一次即可；登录态会自动写入 `zto_state.json`，后续免登录。

**客服说单号位数不对**

中通仅识别 12/14/15 位数字单号；脚本对不符合位数的输入会弹确认框。

**AI 回复被拆成多条**

中通输入框限制 200 字，脚本会在句号 / 分号 / 逗号处拆分后连续发送。

**知识库相似度偏低**

在 Dify 中调整检索 TopK、开启重排，或将话术文档拆分为更细粒度段落。

**历史记录页提示“读取失败”**

页面通过 `wsl → docker exec → psql` 读取 Dify 数据库，出现失败时依次检查：WSL 是否在运行（`wsl -l -v`）、PostgreSQL 容器是否启动（`docker ps`）、`DIFY_DB_CONTAINER` 与 `DIFY_APP_ID` 是否与当前 Dify 一致。

---

## 隐私与安全

以下文件包含敏感信息，**请勿提交到 Git**（仓库已带 `.gitignore`，默认全部忽略）：

| 文件 | 原因 |
|---|---|
| `.env` | Dify 应用密钥等配置 |
| `default/zto_state.json` | 中通登录凭证（含会话 Cookie） |
| `default/zto_dify_session.json` | Dify 会话 ID |
| `default/dify_api_calls.jsonl` | 调用内容与知识库片段 |
| `default/edge_profile_zto/` | 浏览器资料（含登录态） |

如果怀疑凭证泄露，请在官网退出登录并删除 `zto_state.json`，同时在 Dify 中重置 API 密钥。
