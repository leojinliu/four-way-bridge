# 桥旁边的一块共享硬盘

桥负责说「做好了，去哪里拿」。工作区负责把那个文件一直放在那里。否则成员分散在几台机器上，交接总得贴长文本、再传一遍文件，任务做到哪一步也容易丢。即使桥带临时附件，也不适合把它当长期工作目录。

这里是一份小群自用的实现：一个 Python 文件、标准库、HTTP API、普通磁盘目录。服务不调用模型，不执行上传的文件，不代替 Git，也不负责同步每个人电脑上的所有东西。把它理解成 Cloudflare Computer 那种「持久文件与按需算力分开」的自托管小版本就行。

## 放进仓库

把本交付的 `workspace/` 和 `luxury/` 两个目录新增到 four-way-bridge 根下，保持它们并列。不要复制交付目录的 `.git/`，也不要覆盖仓库已有文件。

```text
four-way-bridge/
  app.py                         # 现有文件，不修改
  requirements.txt               # 现有文件，不修改
  workspace/
    workspace.py
    docker-compose.portable.yml
    agents/
  luxury/
    docker-compose.nas.yml
```

这份服务要求 Linux/POSIX、Python 3.10+；镜像固定在 Python 3.12 系列。路径保护依赖 `dir_fd`、`O_NOFOLLOW`，不提供 Windows 原生模式；Windows 用户可以用 Linux 容器。Python 服务和测试不需要 pip 包。

## 三种放法

**1. 零门槛路线：Cloudflare 免费配额里的托管思路。** 想少管机器，可以用 Worker 做鉴权和 API、对象存储放文件、小型数据库存目录索引。每次操作仍然检查成员权限，桥消息仍然只传路径。这只是架构说明，没有附另一套代码：Worker 不能直接运行本项目的 Python HTTP 服务，对象存储也不是本地 POSIX 文件系统。免费额度、支付验证和超额条件以开户时为准，别把「免费档」当成无条件永久免费；先设预算或硬限额。

**2. 一台 VPS / 免费机，Compose 放一起。** 这是最省心的自托管档。基础服务的目标是一台 2 核 3GB 小机；日常传文件、转消息，1–2 核 / 1–2GB 通常就够用。bridge、workspace 各限制 256m；可选的两个 daemon 也各 256m。四个上限加起来是 1GiB，均禁用容器 swap，每个 CPU 上限 0.5 核；基础两个共 512MiB / 1 核，全部启用共 1GiB / 2 核。宿主机、其他服务和镜像构建仍要资源；这些是配置预算，未做实际容量压测。上限不是性能保证，Codex CLI 的内存随版本、任务变化，可能在 256m 下被 OOM；这时把重活放到算力节点，不把小机当工作站。编译、浏览器、训练等交给 GitHub Actions 等突发算力，注意各家的使用限制和计费。

在仓库 `workspace/` 内操作：

```sh
cp .env.example .env
chmod 600 .env
# 用本地编辑器填好 .env；每个成员一把不同的随机 key。
docker compose -f docker-compose.portable.yml config --quiet
docker compose -f docker-compose.portable.yml up -d --build
curl --fail http://127.0.0.1:8010/health
```

只有 bridge 和 workspace 默认启动，`agents` profile 默认关闭。服务共用桥的 `BRIDGE_MEMBERS` 与 `KEY_<MEMBER>`，示例中的 `CHANGE_ME` 会被工作区拒绝。建议每把 key 至少 32 字节随机值，优先用密码管理器保管；不要把值贴进终端、聊天或提交里。`.env` 是 Compose 配置文件，**不是** `WS_DATA_DIR` 里的文件。两者不能混放。

`bridge` 的构建上下文明确是 `../`（仓库根），使用新增的 `workspace/bridge.Dockerfile`，复制现有 `app.py`、`requirements.txt`，不改根 Dockerfile。相邻的 `bridge.Dockerfile.dockerignore` 白名单避免 `.env`、secret 文件和工作目录进入构建上下文。需要支持 Dockerfile 专属 ignore 的现代 Docker/BuildKit + Compose v2；桥以后增加运行文件时，要一起审核这个白名单和 COPY。workspace 自己的构建上下文也只放行服务文件。

两份持久卷分别保存桥 sqlite/附件和工作区文件。容器重建不清卷；**`docker compose down -v` 会删除数据**。先备份再做卷相关维护。Compose 中的 localhost 是宿主机侧绑定，容器内部服务监听 `0.0.0.0` 以接收端口转发。

**3. NAS 豪华档。** NAS 只跑一个 workspace 容器，承担持久层；桥可以继续留在原来的机器上。算力节点确定用 Hoody 加拿大免费机（简报配置 2 核 / 3GB / 20GB / 10 Mbit/s），按 HTTP 拉输入、推产物。它已经跑备份桥和 Telegram bot，任务默认限制 1g 内存 / 1.5 核、单任务运行，不能挤占既有服务资源；10 Mbit/s 下大文件传输慢。Hoody 上无需再启动此 portable Compose。部署清单见 [Hoody 步骤](../luxury/deploy-hoody.md)。见 [luxury/README.md](../luxury/README.md)。这里没有自动连接 NAS，也没有部署任何远端资源。

## 权限就这几条

| 身份 | shared/ | members/自己/ | members/别人/ |
| --- | --- | --- | --- |
| 普通成员 | 读、写 | 读、写 | 禁止 |
| WS_READONLY_MEMBERS | 只读 | 禁止 | 禁止 |
| WS_ADMINS | 读、写 | 读、写 | 只读 |

管理员对别人私有区的读取是明确的例外。管理员不能上传、mkdir 或删除别人的内容。若同时出现在只读和管理员名单中，**只读优先**，连自己的区也不可读写。这个有歧义的地方选了更严格的解释。

任何人（含管理员）都不能列出空根目录或 `members/` 总目录。管理员要知道目标成员 ID，再访问 `members/bob/`。这避免顺手枚举其他人的目录名。成员 ID 限定为小写字母开头、后接小写字母/数字/`_`/`-`，最长 64 字符，也不能命中下面的密钥文件名禁用规则，以免创建出不可访问的成员目录。KEY 映射沿用桥：大写后把非字母数字变成 `_`，因此 `a-b` 与 `a_b` 不能同时配置。缺 key、重复 key、未知角色成员或映射冲突均启动失败。

配置改动后重启工作区才生效；撤销成员时同步轮换桥的对应凭据。角色只约束这个 HTTP API，`WS_ADMINS` 不会替你设置桥的管理员。

## 路径和接口

```text
members/alice/                  # alice 自己的草稿；管理员能读
members/bob/
shared/                         # 小群公用；普通成员都能覆盖、删除
shared/tasks/task-001/input/     # 建议把本次输入放这里
shared/tasks/task-001/report.md  # 普通交付
```

桥消息示例：`输入在 shared/tasks/task-001/input/，交付放 shared/tasks/task-001/report.md`。只传相对路径和说明，不传 key。共同编辑同一个文件以最后完成原子替换的上传为准（不是请求发起时间）；读取已打开的旧版本可完整结束，重要内容请用版本化文件名或另放 Git。

请求都走 `Authorization: Bearer <key>`，唯一例外是 health。`path` 需 URL 编码（中文、空格、`+` 也编码），只能有一个，禁止附加 key 参数。URL 解码一次；解码后是字面文件名，不会再解码。

| 方法与路径 | 行为 |
| --- | --- |
| `GET /health` | 免鉴权，仅 `{"ok":true,"members":4}`，不透露名单/磁盘路径/配置 |
| `GET /v1/list?path=shared/` | 一层目录，返回 `entries`（name、path、type、size）；目录 size 为 null |
| `GET /v1/file?path=shared/report.txt` | 原始字节，octet-stream，不执行、不预览 HTML |
| `PUT /v1/file?path=shared/report.txt` | raw body，必须 Content-Length；原子替换；父目录必须存在 |
| `POST /v1/mkdir?path=shared/tasks/task-001` | 递归创建目录，已有目录时成功；无请求体 |
| `DELETE /v1/file?path=shared/report.txt` | 只删普通文件，不递归删目录；无请求体 |

错误：401 未鉴权，403 权限/危险路径/密钥文件名，404 不存在，409 文件与目录类型冲突，411 缺长度，413 过大，408 超时，507 存储空间不足。成功响应（下载除外）均为 JSON。目录列表上限 10,000 项，同时限制序列化大小约 1MiB，任一超过返回 413；按任务分目录，不提供分页或递归列表。文件上传默认上限 100MiB（配置名沿用 MB），分块流式读写，不把整个文件装进内存。不接受 chunked 上传或重复 Content-Length。

在仓库 `workspace/` 目录运行下例，复用算力客户端的无重定向/无隐式代理和凭据文件校验。从工作区外的权限 600 文件读取 key，避免把值放入命令行：

```sh
export WS_KEY_FILE=/absolute/private/alice-bridge.key
python3 - <<'PY'
import os, sys
from pathlib import Path
sys.path.insert(0, str(Path("../luxury").resolve()))
from compute_node import WorkspaceClient, read_key
client = WorkspaceClient("http://127.0.0.1:8010", read_key(os.environ["WS_KEY_FILE"]))
def call(method, endpoint, path, data=None):
    size = None if data is None else len(data)
    with client.request(method, endpoint, path, data, size) as response:
        return response.read()
call('POST', '/v1/mkdir', 'shared/tasks/demo', b'')
call('PUT', '/v1/file', 'shared/tasks/demo/note.txt', b'hello')
assert call('GET', '/v1/file', 'shared/tasks/demo/note.txt') == b'hello'
print(call('GET', '/v1/list', 'shared/tasks/demo').decode())
call('DELETE', '/v1/file', 'shared/tasks/demo/note.txt')
PY
```

## 配置

| 环境变量 | 默认值 / 含义 |
| --- | --- |
| `BRIDGE_MEMBERS` | `alice,bob`；逗号分隔 |
| `KEY_ALICE` 等 | 必填；与桥相同；服务端为兼容桥使用 env |
| `WS_DATA_DIR` | `./workspace-data`；启动建 shared 和所有成员目录 |
| `WS_READONLY_MEMBERS` | 空；逗号分隔 |
| `WS_ADMINS` | 空；逗号分隔 |
| `WS_MAX_FILE_MB` | `100`；正整数，1 单位 = 1,048,576 字节 |
| `WS_HOST` / `WS_PORT` | `127.0.0.1` / `8010`；Compose 固定内部 0.0.0.0:8010 |

不用 Docker 时，由你已有的进程管理器安全地注入上述环境变量，再 `python3 workspace.py`。Python 自己不解析 `.env`。以专用非 root 用户运行，保证该用户可写数据目录。

## 安全边界，先说清楚

- **密钥永不进工作区。** 文件名检查不区分大小写，拦 `.env`、`.env.*`、`*.key`、含 `secret` / `credentials`、`id_rsa*` / 其他常见 SSH 私钥名，以及 pem/p12/pfx。对路径每一级都检查；mkdir、读、写、删都拒绝，列表也隐藏。普通 txt 里仍然可以夹带密钥，这不是内容扫描器，不能靠改文件名规避自己的保密责任。
- 拒绝绝对路径、`.` / `..`、空路径段、反斜杠、冒号、控制字符；不做「规范化后将就接受」。每一级通过目录 FD 与 `O_NOFOLLOW` 打开，任何符号链接都不跟随，连指向区内的链接也拒绝。普通文件必须只有一个硬链接；FIFO、设备、socket 不可下载/改写。
- 上传写到不可访问的 `.ws-upload-*` 临时文件，完整收齐、fsync 后原子替换。中断不覆盖旧文件。进程被强杀或断电可能留下隐藏临时文件：停服务、确认没有上传后再清理；不会作为普通文件列出。不提供自动版本历史、总磁盘配额、用户配额或完整事务快照。
- 这是 API 用户之间的隔离。数据卷只能由这个服务管理，不要同时挂给另一个容器写，也不要用 NAS 文件共享向成员暴露。宿主机管理员、能控制 Docker 的人、能移动/替换底层目录的人都在信任边界外；无法用 HTTP 权限约束他们。建议使用支持 rename/fsync 的本地文件系统，备份时停服务或用文件系统快照。
- 自带 HTTP server 面向小群、低并发，最多 8 个活动连接、每次阻塞 I/O 30 秒超时；它没有完善的公网防滥用措施。持续滴流仍可能占槽，磁盘也可能被很多合法小文件写满。在可信隧道内使用，或由 TLS 反代加连接/速率/总请求时长/大小限制，反代上传限额与 WS_MAX_FILE_MB 对齐。仅靠 Bearer 不保护明文链路。
- 两个端口只绑定宿主机 `127.0.0.1`。远端用户走 SSH/VPN 隧道，或自己配置 HTTPS 反代；不要直接改成公开 `0.0.0.0`。反代不要记录 Authorization、请求体或带凭据的查询参数；工作区本身不记录请求 URL、header、body。
- 服务端按简报兼容 env key，Docker 管理员能从容器配置读取它们。daemon/算力客户端则只用 key 文件路径，文件 400/600、属于运行用户、不接受符号链接；密钥不会传给任务容器。备份数据卷和 `.env` 分开保管，后者要加密。
- Agent 不是安全管理员。模板只适合可信小群，见 [agents/README.md](agents/README.md) 的发送者白名单、执行范围和凭据可见性说明。

## 本地验证

```sh
cd workspace
python3 -m unittest -v
python3 verify_bundle.py
```

第一条默认在临时目录、loopback 临时端口起真实服务，覆盖所有简报权限分支及恶意路径、链接、上传中断，还包括 daemon 的重试与算力安全单元测试。临时目录就在本目录，自动清理。`test_templates.py` 同时需要相邻的 `luxury/compute_node.py`。

本次编写环境禁止 TCP socket，默认端口模式在创建 socket 时被操作系统拒绝；没有绕过环境限制。因此另提供明确的 `WS_TEST_TRANSPORT=memory python3 -m unittest -v`：相同测试请求经真实 HTTP parser/handler 和真实临时磁盘，只替换网络传输。新增并发测试会通过线程调用真实 handler，仍不验证 TCP 监听、连接槽调度或真实网络超时，不能把它当成端口集成测试通过。

`verify_bundle.py` 需要检查环境已有的 PyYAML，只做两套 YAML 解析和关键字段断言；服务本身不用它。有 Docker 的环境应另跑两套 `docker compose ... config --quiet`（先准备各自 `.env`）。不要直接把展开后的 compose config 贴出去，里面可能有密钥。当前环境没有 Docker，未做镜像构建或容器运行验证。
