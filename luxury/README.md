# NAS 放长期文件，算力用完就撤

这档把两件事拆开：NAS 是持久层，长期放成员目录、任务输入和交付物；算力节点只是暂时干活的 Linux 机器。桥继续传消息和文件路径。小任务不必开节点，大编译再找有资源的机器。

本次确定直接用 **Hoody 加拿大免费 VPS** 作算力节点，NAS 仍是工作区持久层。按本次简报给定的节点配置：2 核 / 3GB RAM / 20GB 磁盘 / 10 Mbit/s；Hoody 上已经运行备份桥和 Telegram bot，优先保障它们。这里不重复部署桥、bot 或 workspace，也不更改现有服务；完整步骤见 [deploy-hoody.md](deploy-hoody.md)，本次只写文档、不登录或执行部署。

算力容器默认 **`--memory 1g --cpus 1.5`**，内存上限约 1GiB，禁用容器 swap。Hoody 上不要提高这两个值；备份桥或 bot 忙时降到 `512m / 1`，或暂缓任务。同一 `--work-root` 有非阻塞文件锁，第二个任务直接失败；操作上只用一个专用用户、一个固定 work-root，不通过换目录/用户绕开单任务限制。

10 Mbit/s 理论上只有 1.25MB/s：100MiB 单程至少约 84 秒，1GiB 至少约 14.3 分钟；实际还要与备份桥、bot、镜像拉取和协议开销共享。先跑小任务，镜像在空闲时预拉，避免大文件反复往返。脚本没有带宽或运行期磁盘硬配额；20GB 还要留给系统、现有服务和镜像，使用现有的 QoS/磁盘配额，资源紧张就不跑任务。大编译继续交给其他突发算力。

脚本保留 Linux/Python 3.10+/本机 Docker 的通用接口，Hoody 这类免费机可以更换；权威文件和成功产物都留在 NAS，不能只留节点。本说明依据简报提供的配置，不承诺供应商未来的免费政策。

## NAS 端

保持 `luxury/` 与 `workspace/` 并列。NAS Compose 只定义 **一个 workspace 容器**：256m 内存、宿主机 `127.0.0.1:8010`、同目录 `.env`、bind 数据卷。桥不在这里重复部署。

使用前在目标 NAS 本地检查这些东西：

1. Docker + Compose v2 可用，且能构建该 NAS CPU 架构的 Python 镜像。脚本还需要 Bash、GNU `stat`、curl。若 NAS 命令环境不同，先适配工具路径，不在脚本里盲装软件。
2. 修改 `docker-compose.nas.yml` 的卷路径。`/share/CACHEDEV1_DATA/docker/bridge-workspace/data` **只是占位示例**，不是自动发现的真实路径。先创建专用目录，所有者设为容器 UID/GID `10001:10001`，权限建议 700。服务以非 root 用户运行，不会偷偷把整个 NAS share chmod/chown。
3. 复制 `.env.example` 为 `.env`，用本地编辑器填写与桥相同的成员和独立 key，再 `chmod 600 .env`。它必须是普通文件，不是符号链接；不要把 `.env` 放进数据卷。没有任何默认可用的密钥。
4. 审核配置、确认备份位置后，才在 NAS 本地运行：

```sh
./deploy-nas.sh
```

脚本检查 `.env` 是当前用户拥有、单链接、权限恰好为 600 的普通文件，调用 `docker compose config --quiet`、`up -d --build workspace`，然后最多做 30 次本机 curl health 检查。HTTP 响应必须为服务的最小健康格式才成功。它不会生成、打印或发送 key，不打印展开的 Compose 配置，配置解析/启动失败仅报固定提示，避免错误行泄露 key；不创建隧道，不打开公网端口。检查失败会非零退出，不自动删容器或卷。

反代或隧道由你现有的接入方案负责。远端算力节点的 `WS_URL` 用 HTTPS 地址，或先建立经过认证的本地隧道后用 `http://127.0.0.1:<端口>`。普通外网明文 HTTP 会被算力客户端拒绝。不要把 NAS 管理界面、Docker socket 或文件共享暴露给任务容器。

## 算力节点端

`compute-node.sh` 只是 Bash 入口，实际逻辑在同目录的 `compute_node.py`；一起复制。它会：

1. 用成员 key 递归拉下 `--task` 指定的 `shared/` 子目录。任务根的 `artifacts/` 作为历史输出跳过，避免下次又下载所有旧产物。输入下载到新建的本地私有目录。
2. 在本机 `docker run` 一次，输入只读挂到 `/input`，空输出目录挂到 `/output`。不会把 key 文件、NAS 目录、Docker socket、宿主机 home 挂进去。
3. 等命令退出后强制清理该次命名容器；清理失败就停止，不读取仍可能变化的输出。扫描全部产物，拒绝链接、特殊文件、密钥文件名或超限内容，然后上传。
4. 上传到 `任务路径/artifacts/<随机run-id>/`，最后写 `.compute-status.json`；只有命令退出码 0 且全部上传成功才写 `_SUCCESS`。控制台输出这条远端路径，可再贴回桥。

准备一个**可写 shared 的普通成员**（例如 alice）的 key 文件，400/600、属于运行脚本的用户，放在工作区和临时任务目录之外。只读成员能拉取但不能回传，所以不适合这里。脚本不会把 key 值放入命令行、URL、任务环境或日志，任务容器不挂载它；仍禁止在输入文件或自定义命令中自行夹带密钥。key 文件必须在 work-root 外。

例子假定 `shared/tasks/demo/` 已有输入 `hello.txt`，并且节点已有受信的 `python:3.12-slim` 镜像：

```sh
export WS_URL=https://workspace.example.invalid
export WS_KEY_FILE=/absolute/private/alice-bridge.key
./compute-node.sh --task shared/tasks/demo --image python:3.12-slim -- \
  python3 -c 'from pathlib import Path; text=Path("/input/hello.txt").read_text(); Path("/output/result.txt").write_text(text.upper())'
```

`example.invalid` 是需要替换的地址占位符。镜像最好固定到你审核过的 digest。命令以 argv 传给容器，脚本不在宿主机上 `eval`；若任务确实需要 shell，可显式传 `-- sh -c '...'`。Docker entrypoint 会设置为你给的第一个命令，因此镜像必须包含这个程序。产物必须写到 `/output`，不是只打到 stdout。容器 stdout/stderr 被丢弃，并用 `--log-driver none` 关闭 Docker 日志存储，避免任务内容留在宿主日志；需要日志就让命令写 `/output/job.log` 并检查其内容。

可选参数：

| 参数 | 默认值 |
| --- | --- |
| `--timeout` | 900 秒；仅计算容器运行时间，到时清理容器，记录 124 |
| `--memory` | 1g（约 1GiB）；同时设 `--memory-swap 1g`，不使用 swap |
| `--cpus` | 1.5；为 Hoody 备份桥与 bot 留资源 |
| `--max-total-mb` | 每轮输入/输出各 512MiB |
| `--max-file-mb` | 每文件 100MiB；不能高于工作区服务上限 |
| `--work-root` | `./compute-runs`，当前用户拥有、700、无符号链接；同目录只运行一个任务 |

最多 5000 个目录/文件、32 层目录；列表中的 path 字段不被信任，客户端只从经过校验的单个 name 拼路径。下载核对 Content-Length，上传流式发送并标注长度。它拒绝隐式代理和 HTTP 重定向，不能把 Authorization 带到另一个地址。

容器默认无网络、只读根、非 root UID、capabilities 全丢弃、no-new-privileges、128 个进程和 128MiB `/tmp`；依赖提前装进镜像。若节点是 root 启动脚本，任务 UID 用 65534，否则用当前用户 UID。脚本固定使用**本机** Docker Unix socket（默认 `unix:///var/run/docker.sock`）；rootless 可用 `DOCKER_HOST=unix:///绝对路径`。拒绝 TCP/SSH endpoint 与非 default 的 `DOCKER_CONTEXT`，保存的远程默认 context 也不会被采用。`--pull never` 要求镜像预先存在，执行时不自动拉取。

这里的内存/CPU/进程约束不等于强隔离恶意代码，也不限制输出目录在运行期间占用的磁盘总量。产物大小是在命令结束后检查的；宿主机还要做文件系统配额和剩余空间监控。不要让不受信任的人选择任意镜像/命令，或在放满私人文件的节点上执行它。没有网络的容器也仍然依赖宿主机内核安全。

成功回传后本地 staging 被清理，work-root 留下 `.compute.lock` 是正常的，不要在运行时删锁文件；命令失败会尝试上传已产生的合规产物和状态、保留本地 staging，脚本非零退出。拉取/扫描/上传失败也保留 staging，可能有部分远端文件；**没有 `_SUCCESS` 就不要当成完整成功交付**。同一任务并发运行各有独立 run-id，不覆盖别的运行。脚本不做全目录事务快照、删除同步或断点续传；拉取期间不要让其他成员改输入，或者使用不再变化的版本化任务目录。中止前已完成的模型/任务副作用也不能撤回。

## 备份、换机和迁移

NAS 数据目录是源头：停服务或做一致的文件系统快照，备份 shared、members，保留 UID/权限；密钥与 Compose 配置分开加密保存。恢复到新 NAS 后核对 10001 的卷权限，先测各角色的读写，再切隧道/反代。迁移不依赖特定算力供应商。

节点租期结束前确认远端 `_SUCCESS`、抽查下载产物，再清理本地输入/输出和该节点的 key 文件；按需要轮换该成员的 key。NAS 自身也要有独立备份，持久盘不是备份。

本次只在离线测试中模拟了 Docker 命令及超时清理，没有连接 NAS、提供商或 Docker daemon。Compose 的 YAML 与关键配置会由 `../workspace/verify_bundle.py` 检查，真实构建/运行验证需要有 Docker 的环境。
