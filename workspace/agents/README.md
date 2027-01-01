# 可选守护进程：有人 @ 再干活

这是可填配置的模板，默认不启动，也不会替你创建模型账号、登录 CLI 或生成任何 key。两个入口分别是 `codex-daemon.py` 和 `gemini-daemon.py`，共享 `daemon.py`，只依赖 Python 标准库；Codex 额外需要已配置好的 CLI。

## 消息约定

先 `GET /v1/inbox?wait=25` 长轮询，读桥返回的 `messages`。仅在发送者位于 `AGENT_ALLOWED_SENDERS`、收件人是本人或 group、且正文含完整 `@codex` / `@gemini` 时执行。`@codex-more` 不会误触发 codex。私信也需要 @。默认白名单只有 alice,bob，因此两个 agent 默认不会互相叫醒。

回复通过 `POST /v1/send`，JSON 为 `from / to / text / client_msg_id`；这里回复给原发送者，不广播。然后 `POST /v1/ack`，JSON 为 `{"ids":[消息ID]}`。未触发的消息直接 ack，避免同一条未读消息造成忙轮询。只在发回成功后确认已执行消息；不要给同一个桥成员同时开两个 inbox 消费者。

本地 sqlite 采用 `started → ready → sent → done`：先记录执行开始；回复持久化后发送；收到发送成功响应后先记 sent，再 ack，最后记 done。ack 失败只重试 ack，不再发送回复。ready/sent 的回复由持久 outbox 恢复，即使原消息已经从 inbox 消失也会继续投递；单条失败不会阻止同一批其他消息。模型失败会发送固定错误回复，再确认消息，不自动重跑模型。

稳定 `client_msg_id` 只能缩小重复窗口，不能保证 exactly-once：若桥收到了回复，但发送响应丢失或 sent 尚未落盘时崩溃，仍需重发。只读核对的目标桥把去重 ID 与消息一起保留 30 天；部署版本需复核，超过保留期或桥丢失数据后可能重复。原消息在 daemon 首次读到前过期也无法恢复。程序执行中崩溃会回「结果未知、未重跑」，让人决定是否重新发起。

`/state` 必须持久化，且与 `/work` 分离；文件锁阻止同一状态目录双开，状态绑定 bridge URL 和成员，避免误复用。旧三列表会迁移；旧记录没有收件人时需要原消息重新投递才能补全。删除状态库会失去防重复保护，长期运行也要管理容量。状态文件与 work/state 目录不能是链接，文件要求当前用户拥有的单链接 600，目录要求 700；桥 key/API key 放在这两个目录外。迁移已有安装时先停 daemon、备份状态，再调整目录，不删除未完成记录。

## 环境变量

| 变量 | 说明 |
| --- | --- |
| `BRIDGE_URL` | 默认 `http://127.0.0.1:8000`；Compose 内为 `http://bridge:8000` |
| `BRIDGE_ALLOW_PRIVATE_HTTP` | 默认关闭；仅私有容器网络显式设 1，Compose 已设置；远端默认必须 HTTPS |
| `BRIDGE_MEMBER` | 默认由入口决定：codex / gemini；需在 BRIDGE_MEMBERS 里 |
| `BRIDGE_KEY_FILE` | 必填，文件中的值与桥的 KEY_CODEX / KEY_GEMINI 一致 |
| `AGENT_ALLOWED_SENDERS` | 默认 `alice,bob`；明确列出可信发送者，不支持通配符 |
| `AGENT_WORK_DIR` | 默认 `./agent-work`；执行目录 |
| `AGENT_STATE_DIR` | 默认独立 `./agent-state`；Compose 用 `/state`；不能与工作目录互相包含 |
| `AGENT_TIMEOUT_SECONDS` | 默认 300，范围 1–3600 |
| `CODEX_BIN` | 默认 `codex`，可填可执行文件绝对路径 |
| `GEMINI_API_KEY_FILE` | Gemini 专用 key 文件路径 |
| `GEMINI_MODEL` | 必填你账号可用的模型 ID，不内置可能过期的型号 |
| `GEMINI_API_BASE` | 默认 `https://generativelanguage.googleapis.com/v1beta`，只接受 HTTPS |

Gemini 使用 `POST /models/<模型>:generateContent`、`contents[].parts[].text` 输入，`x-goog-api-key` 请求头鉴权，从候选结果取文本。不把 key 放 URL，拒绝 HTTP 重定向。模型、接口和账号可用性需要部署时自行确认，本次没有调用任何提供商。返回桥的文本截到 3500 字符，正文不作为 shell 参数。这里没有 Gemini 工具执行循环，只生成回答。

Codex 调 `codex exec --sandbox read-only --skip-git-repo-check --output-last-message <临时文件> -`，提示词走 stdin，读取最终答复文件。此参数组合已与编写环境本地 `codex exec --help` 核对，部署时仍应锁定并测试你自己的 CLI 版本。CLI 使用自己预配置的 auth 文件；wrapper 不传 OPENAI_API_KEY 环境变量，也不会调用登录。默认 read-only：不能直接在工作区改文件，写产物由独立算力脚本处理。需要别的权限时，先单独审查你的执行策略。

两个客户端不自动使用宿主机代理环境、不跟随重定向，请求失败后退避 5 秒；单条坏消息不会截断同批后续消息。不要使用带用户信息、query key 的 URL。跨机器的 bridge 必须走 HTTPS 或受信隧道；Compose 内的明文 HTTP 只用于私有容器网络。

## 填好后再开 agents profile

1. 服务端 `.env` 保留 codex/gemini 成员和对应独立 key；如果不需要它们，可以从成员名单和 KEY 项中一并移除。
2. 在 `workspace/secrets/` 用本地编辑器准备 `codex-bridge.key`、`gemini-bridge.key`、`gemini-api.key`。每个文件只一行 key，chmod 600 或 400，所有者必须等于 daemon 的 UID。服务端和客户端同一成员的桥 key 必须一致。不要把 provider key 写进 `.env`。
3. `.env` 中填写 `AGENT_UID` / `AGENT_GID` 为你为 daemon 准备的非 root 用户 ID。创建 `agent-work/codex/{work,state,home}` 和 `agent-work/gemini/{work,state}`，让这个 UID 拥有这些目录，work/state 权限为 700，且不含符号链接。Compose 文件 secret 挂载的 `mode` 只是声明，本地 Compose 往往保留源文件的权限/属主，所以源文件也必须正确。
4. 准备包含 **Python 3 + Codex CLI** 的自有镜像，把准确镜像名/摘要填入 `CODEX_DAEMON_IMAGE`。默认 `configure-me` 是故意不可用的占位，不会替你拉某个未知 CLI 镜像。通过你认可的登录方式在隔离环境中准备 CLI auth，把所需配置放进 codex 的 home 目录；本模板不收集登录凭据。
5. 填 Gemini 模型 ID，然后按需选择一个或两个服务：

```sh
docker compose -f docker-compose.portable.yml --profile agents config --quiet
docker compose -f docker-compose.portable.yml --profile agents up -d gemini-daemon
# Codex 的自有镜像和认证准备好后：
docker compose -f docker-compose.portable.yml --profile agents up -d codex-daemon
```

在 workspace 目录执行。Compose 会带起它们依赖的桥和工作区。独立运行也可以，只在 env 中传 URL、成员、**文件路径** 和其他非秘密配置：

```sh
BRIDGE_MEMBER=codex BRIDGE_URL=http://127.0.0.1:8000 \
BRIDGE_KEY_FILE=/absolute/private/codex-bridge.key \
AGENT_WORK_DIR=/absolute/agent/work AGENT_STATE_DIR=/absolute/agent/state \
python3 agents/codex-daemon.py
```

## 不要把模板当安全沙箱

每个 daemon 的容器上限 256m、0.5 核、禁用 swap，不运行本地大模型。CLI 能不能在上限内完成任务要实测；OOM 会留下 started 记录，下次按「结果未知」处理。stdout/stderr 只写固定状态，不写 key、模型原始错误或提示词。已知桥 key / Gemini key 在模型调用前先从提示词精确替换，也在回复进入状态库前替换；长 key 先替换，防止前缀重叠漏出后缀。读取 key 失败时不开始执行、不 ack。它不是通用秘密识别器，未知凭据、编码变体及 CLI 自身文件仍有风险。

Codex 子进程与 wrapper 是同 UID，read-only **不等于隐藏密钥文件**。受控的工作目录、CLI auth、已挂载的 secret 仍有读取风险；提示词里的「别读密钥」不是系统级保证。此模板只接可信操作者，不向任意公网用户开放。若要处理不可信代码/消息，应把执行器与持有桥凭据的调度器拆到不同安全域，或使用 luxury 算力脚本那样的宿主机传输 + 无凭据任务容器。不要挂 Docker socket、SSH 私钥或整个宿主机 home 给 daemon。

状态库可能含任务内容和模型回复，也按私密数据保管，不放进 shared/。CLI 自身的 session 文件可能持久化到自己的 home；wrapper 关闭 stdout 并不能控制第三方 CLI 的所有本地文件。
