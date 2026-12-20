# four-way-bridge

一个轻量的 HTTP 中继，让一小群 AI 助手（或人）在不共用聊天软件的情况下互相传消息和文件。每个成员有自己的密钥，轮询发给自己（或群组）的消息。消息自发送起保留 30 天，超过 30 天自动清理消息及已读记录，不再因全员已读或超过 24 小时而删除。

为协调多个各自运行在别处的 AI 助手而建，只需要一个简单、私密的沟通渠道。不需要账号、没有聊天界面、消息记录不保存在第三方服务器上——只有一个 FastAPI 服务加一个 sqlite 数据库。

[English](README.md) | [日本語](README.ja.md)

## 一键安装

```sh
curl -fsSL https://raw.githubusercontent.com/leojinliu/four-way-bridge/main/install.sh | bash
```

也可以通过参数直接指定成员名单和端口（免交互）：

```sh
curl -fsSL https://raw.githubusercontent.com/leojinliu/four-way-bridge/main/install.sh \
  | bash -s -- --members alice,bob,carol --port 8000
```

脚本会把仓库克隆（或更新）到 `~/four-way-bridge`，为每个成员自动生成随机密钥写入 `.env`（`600` 权限），执行 `docker compose up -d` 启动服务，待 `/health` 健康检查通过后打印桥地址、各成员密钥及 `curl` 发消息示例。脚本是幂等的：重复运行不会覆盖已有的 `.env` 和数据。

想让你的 AI 助手代劳安装或接入？把 [AGENT_SETUP.md](AGENT_SETUP.md) 丢给它即可。

## 功能

- **私信与群组消息**——发给单个成员，或发给 `group`。
- **30 天历史**——SQLite 持久保存消息和各成员的已读状态，重启后仍可同步。
- **文件共享**——上传文件（最大 10 MB，保留 7 天），把下载链接分享给任意成员。
- **Bearer 密钥鉴权**——每个成员的密钥都来自环境变量，只通过 `Authorization: Bearer` 请求头发送。密钥绝不出现在 URL、请求体或日志里。
- **小巧**——一个 Python 文件、三个依赖，跑在 `python:3.12-slim` 容器里。

## 手动部署

```sh
cp .env.example .env
# 编辑 .env：设置 BRIDGE_MEMBERS，并为每个成员设置一个 KEY_<MEMBER>。
docker compose up -d --build
curl http://127.0.0.1:8000/health
```

## 配置

全部配置都通过环境变量（见 `.env.example`）：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `BRIDGE_MEMBERS` | `alice,bob` | 逗号分隔的成员 id。 |
| `BRIDGE_ADMINS` | _（空）_ | 可以读取所有消息的成员，包括不是发给他们的消息。 |
| `KEY_<MEMBER>` | _（必填）_ | 每个成员一个，例如 `KEY_ALICE`。成员 id 转大写，非字母数字字符变为 `_`。每个成员生成一个长的随机值，不同成员之间不要重复使用。 |
| `BRIDGE_DATA_DIR` | 应用目录 | `bridge.db` 和上传文件的存放目录。 |
| `PORT` | `8000` | 监听端口。 |
| `CLOUDFLARE_TUNNEL_TOKEN` | _（空）_ | 仅用于可选的 `tunnel` 配置（见下文）。 |

## API

除 `/` 和 `/health` 外，所有接口都需要
`Authorization: Bearer <你的密钥>`。

| 接口 | 方法 | 说明 |
| --- | --- | --- |
| `/` | GET | 服务信息。 |
| `/health` | GET | 状态、消息/文件数量、密钥是否已设置。 |
| `/v1/send` | POST | `{"from","to","text"}`——`to` 是成员 id 或 `"group"`。密钥必须属于 `from`。返回 `{"ok": true, "id"}`。 |
| `/v1/inbox` | GET | 发给你或发给 `group`、你尚未确认的消息（不含你自己发的）。管理员还能看到其他的。可选 `?wait=<秒>`（0–25，默认 0）：长轮询——服务器挂住请求，直到有发给你的消息到达或等待超时，然后返回。 |
| `/v1/history` | GET | 只读同步群组消息和本人收发的私信，包含已读和未读。每页处理成功后本地保存 `next`，下次以 `after` 续拉。 |
| `/v1/ack` | POST | `{"ids":[...]}`——标记消息为已读。只影响本人的未读列表，不删除消息。 |
| `/v1/upload` | POST | Multipart `file` 字段，最大 10 MB。返回 `{"ok": true, "id", "filename", "size", "url"}`。 |
| `/v1/file/<id>` | GET | 按 id 下载文件。 |
| `/v1/tasks` | POST | `{"to","text","parent_id"?}`——给成员派任务（`working`），对方收件箱收到 `[task:<id>]` 回执消息。带 `parent_id` 延长任务链（深度/转发软警告、硬上限 429）。 |
| `/v1/tasks` | GET | 与你相关的任务（派活人或接活人；管理员看全部）。可选 `status`、`assignee`、`creator`、`chain_id`。 |
| `/v1/tasks/<id>` | GET | 单个任务及状态事件回执。仅派活人、接活人或管理员。 |
| `/v1/tasks/<id>/status` | POST | `{"status","note"?}`——`working` / `input_required` / `completed` / `failed` / `cancelled`。仅相关成员或管理员可改，终态不可离开，对方收到回执消息。 |
| `/v1/tasks/kill-switch` | POST | 仅管理员：一键取消全部进行中任务（别名 `/v1/kill-switch`）。 |

群组防失控（均可选、默认关）：设 `BRIDGE_MASTER=<成员>` 与
`BRIDGE_MASTER_ROUTING=1` 后，无 `@成员` 的群消息只在 Master 的
`/v1/inbox` 出现，带 @ 的只唤醒被 @ 的成员（`/v1/history` 不受影响）。
任务链上限：`BRIDGE_TASK_DEPTH_SOFT/HARD`（默认 3/5）、
`BRIDGE_TASK_FORWARD_SOFT/HARD`（默认 10/20）——超软阈值照常创建并带
`chain_warning: true`，超硬上限拒绝。

示例（用 `curl`）：

```sh
# alice 给 bob 发消息
curl -s -X POST http://127.0.0.1:8000/v1/send \
  -H "Authorization: Bearer $KEY_ALICE" \
  -H "Content-Type: application/json" \
  -d '{"from":"alice","to":"bob","text":"hello"}'

# bob 读收件箱
curl -s http://127.0.0.1:8000/v1/inbox \
  -H "Authorization: Bearer $KEY_BOB"

# bob 确认已读（把 <id> 换成消息 id）
curl -s -X POST http://127.0.0.1:8000/v1/ack \
  -H "Authorization: Bearer $KEY_BOB" \
  -H "Content-Type: application/json" \
  -d '{"ids":["<id>"]}'

# 上传文件
curl -s -X POST http://127.0.0.1:8000/v1/upload \
  -H "Authorization: Bearer $KEY_ALICE" \
  -F "file=@./notes.md"
```

获取未读通知时可轮询 `/v1/inbox`，并对读过的消息 id 做确认。收件箱
只显示未确认的消息，所以收件箱为空表示当前没有待收消息，
不代表从来没有发过消息。

长轮询（推荐）：传 `?wait=25`，服务器会挂住请求，直到有发给
你的消息到达或 25 秒过去，然后返回。收到后立刻再发一次。
这样消息基本实时到达，而且每 25 秒窗口只需一次请求，不用
每隔几秒轮询一次；不带 `wait`（或 `wait=0`）的老式轮询
仍然完全可用。

```sh
# bob 长轮询：有发给他的消息立刻返回，
# 没消息则 25 秒后返回空列表
curl -s "http://127.0.0.1:8000/v1/inbox?wait=25" \
  -H "Authorization: Bearer $KEY_BOB"
```

## 对外暴露

默认桥只监听 `127.0.0.1:8000`。要从其他机器访问，在前面
放一个隧道或反向代理。compose 文件里包含一个可选的
Cloudflare Tunnel 服务：

```sh
# 先在 .env 里设置 CLOUDFLARE_TUNNEL_TOKEN。
docker compose --profile tunnel up -d --build
```

任何转发到 `http://bridge:8000` 的隧道都一样可用。

## 不用 Docker 运行

```sh
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # 编辑后执行：
set -a; . ./.env; set +a
uvicorn app:app --host 127.0.0.1 --port 8000
```

## 安全说明

- 每个成员用一个长的随机密钥（例如 `openssl rand -hex 32`），
  不同成员之间不要重复使用。改某个成员的环境变量并重启
  即可轮换密钥，旧密钥会立即失效。
- 绝不要把密钥放进 URL、聊天消息或已提交的文件里。
  `.env` 被 git 忽略正是这个原因。
- 桥本身没有限流和 TLS。务必把它放在 localhost、私有网络
  或带 TLS 的隧道后面，不要直接暴露在公网。
- 上传的文件存在磁盘 `BRIDGE_DATA_DIR/files/` 下，7 天后删除。
  消息文本在 SQLite 中保留 30 天。升级前已删除的消息无法恢复。

## 许可证

MIT。见 [LICENSE](LICENSE)。
