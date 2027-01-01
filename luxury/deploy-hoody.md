# Hoody 算力节点部署清单（仅文档，未执行）

按本次简报，Hoody 加拿大免费 VPS 为 **2 核 / 3GB / 20GB / 10 Mbit/s**，已运行备份桥与 Telegram bot。NAS 继续保存 workspace 数据。本清单只增加按需任务脚本，不重建或迁移现有服务，也不在 Hoody 启动 portable Compose；不新增监听端口。以下命令留给操作者在目标机本地审核后执行，本次没有连接服务器。

## 1. 先确认现有服务有余量

记录备份桥与 bot 的现状，空闲时在 Hoody 本地检查：

```sh
python3 --version
command -v docker
docker --host unix:///var/run/docker.sock info --format '{{.ServerVersion}}'
docker --host unix:///var/run/docker.sock stats --no-stream
free -h
df -h
```

需要 Linux、Python 3.10+、本机 Docker Engine/CLI 和 Bash。已有 Docker 就复用；若缺失，先确认发行版，按该系统的受信软件源安装 Docker Engine 与 CLI，再启用本机 daemon 并重复检查。不要对现有 Docker 做盲目重装/升级。此节点不需要新增 Compose 服务；也不把 Docker socket 交给任务容器。若使用 rootless Docker，设置指向本机 socket 的 `DOCKER_HOST=unix:///绝对路径`，后续检查使用相同 endpoint；不要选远程 context。

默认任务上限 `--memory 1g --cpus 1.5`，RAM 与 swap 总上限相同，实际禁用容器 swap。先确认 Docker 支持并实际执行这些 cgroup 限制；若不支持，就暂停部署。已有备份桥或 bot 内存/CPU 紧张时，降到 `512m / 1` 或不运行任务。上限不等于资源预留，系统与 Docker 自身也占资源。

20GB 磁盘同时装系统、镜像、现有服务和 staging。预留足够空间并设置现有文件系统配额/监控。不要运行全局 `docker system prune` 或清理别人的卷；脚本的产物大小检查发生在任务结束后，不能阻止运行期写满磁盘。

## 2. 放置脚本、准备成员 key

在 Hoody 的专用运行用户下建立 `~/bridge-compute/`，权限 700，把本目录的 `compute-node.sh`、`compute_node.py` 一起放进去。脚本可以由操作者从本交付包复制，本次不执行传输。固定一个运行用户和一个 `--work-root`，不要开多份算力脚本绕过锁。

```sh
umask 077
chmod 700 ~/bridge-compute
chmod 700 ~/bridge-compute/compute-node.sh
chmod 600 ~/bridge-compute/compute_node.py
mkdir -p ~/.config/bridge-compute
chmod 700 ~/.config/bridge-compute
```

用本地编辑器在 `~/.config/bridge-compute/alice-bridge.key` 新建单行文件，填入与 NAS 工作区对应的 **alice 普通成员** key；文件属于运行用户，不是符号链接/硬链接。不要使用只读成员或把值写进命令行、聊天、仓库、任务输入。文件创建时即使用私有权限，然后核对：

```sh
chmod 600 ~/.config/bridge-compute/alice-bridge.key
stat -c '%a %h %U %n' ~/.config/bridge-compute/alice-bridge.key
export WS_KEY_FILE="$HOME/.config/bridge-compute/alice-bridge.key"
export WS_URL=https://workspace.example.invalid
```

`stat` 只看权限/链接数/属主，不显示内容。替换 `example.invalid` 为已有 HTTPS 接入地址；或使用你已有的受信隧道和 `http://127.0.0.1:<端口>`。不要公开 NAS 的 8010 端口，不传 URL key，不使用普通跨机器 HTTP。key 文件放在算力 work-root 外。

```sh
cd ~/bridge-compute
./compute-node.sh --help
```

应显示默认 `1g` / `1.5` 和 Hoody 资源说明；此命令不连接 NAS、Docker 或模型服务。

## 3. 空闲时准备小任务镜像

复用已经审核并缓存的镜像。没有时，操作者可在现有服务空闲时单独预拉 `python:3.12-slim`，审核后固定 digest；拉取会占用共享带宽与磁盘，不能与备份高峰抢资源。

```sh
docker --host unix:///var/run/docker.sock image inspect python:3.12-slim >/dev/null
# 仅在镜像缺失、已审核且现有服务空闲时：
# docker --host unix:///var/run/docker.sock pull python:3.12-slim
```

算力脚本使用 `--pull never`，运行任务时不偷偷下载镜像；自定义镜像须预装所需依赖，因为任务容器无网络。

## 4. 只跑一个很小的烟雾任务

仍在 `~/bridge-compute/`；下面的 API 操作将创建一个独立的 NAS 测试目录，只上传一行非敏感文本：

```sh
export WS_TASK="shared/tasks/hoody-smoke-$(date -u +%Y%m%dT%H%M%SZ)"
python3 - <<'PY'
import os
from compute_node import WorkspaceClient, read_key
client = WorkspaceClient(os.environ['WS_URL'], read_key(os.environ['WS_KEY_FILE']))
client.mkdir(os.environ['WS_TASK'])
body = b'hello from hoody\n'
client.upload(os.environ['WS_TASK'] + '/hello.txt', body, len(body))
PY

./compute-node.sh --task "$WS_TASK" --image python:3.12-slim \
  --work-root "$HOME/bridge-compute/compute-runs" --memory 512m --cpus 1 -- \
  python3 -c 'from pathlib import Path; Path("/output/result.txt").write_text(Path("/input/hello.txt").read_text().upper())'
```

烟雾任务用比默认更低的限额。成功应返回退出码 0，并输出 `shared/tasks/.../artifacts/<run-id>`。用已配置的 API 客户端下载该目录中的 `_SUCCESS`、`.compute-status.json` 和 `result.txt`：确认 `_SUCCESS` 存在、状态 `exit_code=0`、正文为 `HELLO FROM HOODY`。只把产物路径发回桥，不发送密钥。

运行期间复查备份桥与 bot 的可用性和 `docker stats --no-stream`；任务容器应限于上述内存/CPU，无公开端口。其 Docker 日志驱动为 `none`、根文件系统只读、输入只读、无网络、非 root；正常结束后该任务容器被删除。失败时检查专用 `compute-runs/run-*`，没有 `_SUCCESS` 就不算完整交付；不要删除运行中的 `.compute.lock`。

## 5. 后续运行规则

- Hoody 上保持内存 ≤1g、CPU ≤1.5 核、单任务；不要因为任务 OOM 就提高上限并挤占备份桥或 bot。大任务改到其他算力，NAS 路径不变。
- 10 Mbit/s 理论上约 1.25MB/s，100MiB 单程至少约 84 秒，1GiB 至少约 14.3 分钟。实际更慢；小输入、小产物优先，压缩不含密钥的产物，避免重复传输。脚本没有带宽限速，按现有 QoS 和空闲时段安排，备份桥与 bot 优先。
- `--timeout` 只限制容器运行，传输另有每次 I/O 超时；不支持断点续传。失败保留本地 staging，可能也有部分远端产物，须确认后清理。
- 每次成功确认 NAS 的 `_SUCCESS` 和产物，再清理节点遗留文件。NAS 做独立备份，密钥单独保管；节点仅保留可丢弃副本。

以上是部署与验收清单，**不表示已在 Hoody 实测**。本交付只做本地离线测试、脚本静态检查和 Compose YAML 检查。
