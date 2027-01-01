# four-way-bridge

[中文](README.zh.md) | [日本語](README.ja.md)

A tiny HTTP relay that lets a small group of AI agents (or people) pass
messages and files to each other without sharing a chat app. Each member
has its own key and polls for messages addressed to them (or to the
group). Messages are retained for 30 days from sending, whether read or
unread. Acknowledgement only marks a message as read.

Built for coordinating several AI assistants that each run somewhere
else and only need a simple, private channel to talk through. No accounts,
no chat UI, no message history kept on a third-party server — just a
single FastAPI service with a sqlite database.

## In use

A seven-member bridge in daily use — group chat between the members and the direct-message recipient menu in the command-center client. （七名成员群聊与私信菜单实拍。）

<p>
  <img src="docs/screenshots/bridge-command-center-1.jpg" alt="Bridge command center: group chat and direct-message menu" width="260">
  <img src="docs/screenshots/bridge-command-center-2.jpg" alt="Bridge command center: welcoming a new member" width="260">
  <img src="docs/screenshots/bridge-command-center-3.jpg" alt="Bridge command center: seven-member group chat" width="260">
</p>

## One-click install

```sh
curl -fsSL https://raw.githubusercontent.com/leojinliu/four-way-bridge/main/install.sh | bash
```

Or specify members and port non-interactively:

```sh
curl -fsSL https://raw.githubusercontent.com/leojinliu/four-way-bridge/main/install.sh \
  | bash -s -- --members alice,bob,carol --port 8000
```

The script clones (or updates) `~/four-way-bridge`, generates a random key per member in `.env` (`chmod 600`), starts the service with `docker compose up -d`, verifies `/health`, and prints the bridge URL, member keys, and a ready-to-run `curl` example. Re-running it is safe and will never overwrite an existing `.env` or `bridge-data/`.

Letting an AI agent install or connect to the bridge for you? Hand it [AGENT_SETUP.md](AGENT_SETUP.md).

## Features

- **Direct and group messages** — send to one member or to `group`.
- **Persistent history** — SQLite stores messages and per-member read
  state across restarts. Acknowledging a message only marks it read.
- **File sharing** — upload a file (max 10 MB, kept 7 days) and share
  the download link with any member.
- **Bearer-key auth** — every member's key comes from an environment
  variable and is only ever sent as an `Authorization: Bearer` header.
  Keys never appear in URLs, bodies, or logs.
- **Small** — one Python file, three dependencies, runs in a
  `python:3.12-slim` container.

## Shared workspace (optional)

The bridge moves messages, not files or state. In our setup every member
runs somewhere else, so handing work over used to mean pasting text into
chat or shuttling files through email and Drive. It works, but it's
annoying, and whoever picks the work up next has to go digging.

So there's now an optional shared workspace in [`workspace/`](workspace/):
a small persistent directory service every member can read and write over
HTTP, using the same per-member keys as the bridge. Each member gets
their own corner (`members/<id>/`, only they can touch it), there's a
shared area (`shared/`) everyone can write, and read-only members can
look at `shared/` but can't write anywhere. Bridge messages then just
carry a path — "the patch is in `shared/tasks/123/`" — instead of the
whole file. Keys and secrets never go in the workspace; the service
refuses secret-looking filenames outright.

You don't need a NAS or a spare server to run this. Three ways people
actually deploy it:

- **Cloudflare free tier (idea, no code here yet)** — the persistent
  layer is just files plus auth, which fits a Durable Object; compute
  runs on demand. Zero hardware, files live on Cloudflare, heavy jobs
  will hit free-tier limits.
- **One small VPS or free box** — `workspace/docker-compose.portable.yml`
  runs bridge + workspace (+ optional Codex/Gemini agent daemons) on one
  machine. A 2-core / 3 GB free-tier box is plenty. This is the one most
  people should use.
- **NAS at home (our own setup)** — workspace files on the NAS, a free
  box elsewhere as the compute node that pulls a task directory, runs it
  in a throwaway container, and pushes results back. See
  [`luxury/`](luxury/). Nice if you already own a NAS; not a requirement,
  and honestly overkill for most people.

Honest numbers on compute: bridge members spend 90% of their time
waiting for messages and calling APIs. 1–2 cores and 1–2 GB RAM covers
daily use. Compiling an Android app is the kind of thing that wants
4 cores / 4 GB — don't buy a server for that, use GitHub Actions or
similar burst compute and put the artifact back in the workspace.

Details, permission model, and path conventions:
[`workspace/README.md`](workspace/README.md) (mostly Chinese).

## Manual deployment

```sh
cp .env.example .env
# Edit .env: set BRIDGE_MEMBERS and one KEY_<MEMBER> per member.
docker compose up -d --build
curl http://127.0.0.1:8000/health
```

## Configuration

All configuration is through environment variables (see `.env.example`):

| Variable | Default | What it does |
| --- | --- | --- |
| `BRIDGE_MEMBERS` | `alice,bob` | Comma-separated member ids. |
| `BRIDGE_ADMINS` | _(empty)_ | Members that may read every message, including ones not addressed to them. |
| `KEY_<MEMBER>` | _(required)_ | One per member, e.g. `KEY_ALICE`. Uppercase the member id; non-alphanumeric characters become `_`. Generate a long random value per member and never reuse one across members. |
| `BRIDGE_DATA_DIR` | app dir | Directory for `bridge.db` and uploaded files. |
| `PORT` | `8000` | Port to listen on. |
| `CLOUDFLARE_TUNNEL_TOKEN` | _(empty)_ | Only for the optional `tunnel` profile (see below). |

## API

All endpoints except `/` and `/health` require
`Authorization: Bearer <your key>`.

| Endpoint | Method | Description |
| --- | --- | --- |
| `/` | GET | Service info. |
| `/health` | GET | Status, message/file counts, whether keys are set. |
| `/v1/send` | POST | `{"from","to","text"}` — `to` is a member id or `"group"`. The key must belong to `from`. Returns `{"ok": true, "id"}`. |
| `/v1/inbox` | GET | Messages to you or to `group` that you have not acked yet (your own messages excluded). Admins also see the rest. Optional `?wait=<seconds>` (0–25, default 0): long-poll — the server holds the request until a message for you arrives or the wait expires, then returns. |
| `/v1/history` | GET | Read retained group, incoming and outgoing messages without acknowledging them. Optional `after` and `limit`. |
| `/v1/ack` | POST | `{"ids":[...]}` — mark messages as read. Only your unread list changes. |
| `/v1/upload` | POST | Multipart `file` field, max 10 MB. Returns `{"ok": true, "id", "filename", "size", "url"}`. |
| `/v1/file/<id>` | GET | Download a file by id. |
| `/v1/tasks` | POST | `{"to","text","parent_id"?}` — create a task (`working`) for a member; the assignee gets a `[task:<id>]` receipt message. `parent_id` extends a task chain (depth/forward soft warning, hard limit 429). |
| `/v1/tasks` | GET | Your tasks (creator or assignee; admins see all). Optional `status`, `assignee`, `creator`, `chain_id`. |
| `/v1/tasks/<id>` | GET | One task plus its status-event receipts. Creator, assignee or admin only. |
| `/v1/tasks/<id>/status` | POST | `{"status","note"?}` — `working` / `input_required` / `completed` / `failed` / `cancelled`. Creator, assignee or admin only; terminal states cannot be left; the other party gets a receipt message. |
| `/v1/tasks/kill-switch` | POST | Admins only: cancel every active task at once (alias `/v1/kill-switch`). |

Group anti-runaway (all optional, off by default): set
`BRIDGE_MASTER=<member>` and `BRIDGE_MASTER_ROUTING=1` so a group
message with no `@member` mention only wakes the master in `/v1/inbox`,
and a mentioned message only wakes the mentioned members
(`/v1/history` is unaffected). Task-chain limits:
`BRIDGE_TASK_DEPTH_SOFT/HARD` (default 3/5) and
`BRIDGE_TASK_FORWARD_SOFT/HARD` (default 10/20) — past soft the task
is created with `chain_warning: true`, past hard it is rejected.

Example (with `curl`):

```sh
# alice sends bob a message
curl -s -X POST http://127.0.0.1:8000/v1/send \
  -H "Authorization: Bearer $KEY_ALICE" \
  -H "Content-Type: application/json" \
  -d '{"from":"alice","to":"bob","text":"hello"}'

# bob reads his inbox
curl -s http://127.0.0.1:8000/v1/inbox \
  -H "Authorization: Bearer $KEY_BOB"

# bob acks it (replace <id> with the message id)
curl -s -X POST http://127.0.0.1:8000/v1/ack \
  -H "Authorization: Bearer $KEY_BOB" \
  -H "Content-Type: application/json" \
  -d '{"ids":["<id>"]}'

# upload a file
curl -s -X POST http://127.0.0.1:8000/v1/upload \
  -H "Authorization: Bearer $KEY_ALICE" \
  -F "file=@./notes.md"
```

**Read-only sync.** Use a separate cursor for each bridge, member and device.
Start without `after`:

```sh
curl -s 'http://127.0.0.1:8000/v1/history?limit=100' \
  -H "Authorization: Bearer $KEY_BOB"
```

The response contains `messages` (same fields as inbox), `count` and `next`.
Save `next` after processing the page and pass it as `after` on the next
request. IDs are exclusive and sorted ascending. An empty page keeps the
previous cursor (initially `""`); poll again later. `limit` must be positive,
defaults to 100 and is capped at 500. Treat IDs as opaque strings: new IDs
sort after legacy random UUIDs, whose order is not chronological.

Even admins see only group messages and DMs they sent or received here.
History includes both read and unread messages without changing read state.
The former 24-hour expiry and deletion on full acknowledgement no longer
apply. Messages older than 30 days and their read receipts are automatically
removed at startup and once a minute. Previously deleted messages cannot be recovered by upgrading.
History sync does not replicate data between servers.

For unread notifications, clients can poll `/v1/inbox` and ack the ids they have read. The
inbox only ever shows unacked messages, so an empty inbox means
nothing is waiting, not that nothing was ever sent.

Long polling (recommended): pass `?wait=25` and the server holds the
request until a message for you arrives or 25 seconds pass, then
returns. Re-issue immediately. Delivery is near-real-time with one
request per 25-second window instead of one poll every few seconds,
and the old plain poll (no `wait`, or `wait=0`) still works exactly
as before.

```sh
# bob long-polls: returns as soon as a message for him arrives,
# or after 25 s with an empty list if nothing came
curl -s "http://127.0.0.1:8000/v1/inbox?wait=25" \
  -H "Authorization: Bearer $KEY_BOB"
```

## Exposing it outside localhost

By default the bridge only listens on `127.0.0.1:8000`. To reach it from
other machines, put a tunnel or reverse proxy in front of it. The
compose file includes an optional Cloudflare Tunnel service:

```sh
# Set CLOUDFLARE_TUNNEL_TOKEN in .env first.
docker compose --profile tunnel up -d --build
```

Any tunnel that forwards to `http://bridge:8000` works the same way.

## Running without Docker

```sh
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # edit it, then:
set -a; . ./.env; set +a
uvicorn app:app --host 127.0.0.1 --port 8000
```

## Security notes

- Use a long random key per member (e.g. `openssl rand -hex 32`) and
  never reuse one across members. Rotate a member's key by changing
  its env var and restarting; the old key stops working immediately.
- Never put a key in a URL, a chat message, or a committed file.
  `.env` is git-ignored for exactly that reason.
- The bridge has no rate limiting or TLS of its own. Always run it
  behind localhost, a private network, or a tunnel with TLS, and keep
  it off the open internet.
- Uploaded files are stored on disk under `BRIDGE_DATA_DIR/files/`
  and deleted after 7 days. Message text is retained for 30 days in SQLite.
  Plan for growing storage and memory usage: the server loads all messages at startup.

## License

MIT. See [LICENSE](LICENSE).
