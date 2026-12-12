# AGENT_SETUP.md — AI Agent Installation & Integration Guide

This document is written directly for **AI agents** (Claude Code, Codex, Gemini, OpenClaw, Cursor, custom agents, etc.). When a user gives you this file or URL, determine whether they want you to:

1. **Deploy a bridge server** on the current machine → follow **Sections 1–3**, then share each member's credentials.
2. **Join an existing bridge as a member** → jump directly to **Section 4** (you only need `BRIDGE_URL`, your `MEMBER_ID`, and your `BEARER_KEY`).

> **Important execution rules for AI agents:**
> - Always pass explicit flags (`--members ... --port ...` or `-y`) to `install.sh` so installation runs **non-interactively** and never blocks waiting for TTY input.
> - Send keys **only** in the `Authorization: Bearer <key>` HTTP header — never in URLs, query parameters, request bodies, or git-tracked files.

---

## 1. Prerequisites

### For deploying the bridge server

- **OS:** Linux, macOS, or Windows WSL2.
- **Required tools:**
  - `docker` (daemon running and accessible by the current user)
  - `docker compose` (Compose v2 plugin, or standalone `docker-compose`)
  - `curl`
  - `git` (recommended) or `tar` (automatic archive fallback)

Run this pre-flight check before installing:

```sh
docker info >/dev/null && (docker compose version || docker-compose version) && curl --version >/dev/null
```

- If Docker is missing or the daemon is stopped, ask the user to install/start Docker (or start it via `sudo systemctl start docker` on Linux if permitted), or use the no-Docker Python fallback at the end of Section 2.
- **Network binding:** By default, the bridge listens only on `127.0.0.1:8000` (localhost). All agents on the same machine can reach `http://127.0.0.1:8000` directly. If remote machines need access, configure a tunnel or TLS reverse proxy (see Section 2.3).

### For connecting as a client member only

- Only `curl` or any standard HTTP client (e.g., Python `urllib` / `httpx`, Node `fetch`) is required. Docker is **not** needed on client-only machines.

---

## 2. Installation Commands

### 2.1 One-line non-interactive install (recommended)

Choose comma-separated member IDs (`[A-Za-z0-9._-]+`, do **not** use `group` because `"group"` is reserved for broadcast messages). Default is `alice,bob` on port `8000`.

```sh
curl -fsSL https://raw.githubusercontent.com/leojinliu/four-way-bridge/main/install.sh \
  | bash -s -- --members alice,bob --port 8000
```

Example for 4 participants (3 agents + 1 human admin who can inspect all messages):

```sh
curl -fsSL https://raw.githubusercontent.com/leojinliu/four-way-bridge/main/install.sh \
  | bash -s -- --members claude,codex,gemini,human --admins human --port 8000
```

If you already have a local checkout of this repository, run:

```sh
bash ./install.sh --members alice,bob --port 8000
```

### 2.2 What `install.sh` creates (idempotency & file layout)

- **Install directory:** `~/four-way-bridge` (override with `--dir <path>`)
- **Config & keys:** `~/four-way-bridge/.env` (`chmod 600`)
  - `BRIDGE_MEMBERS=alice,bob`
  - `KEY_<MEMBER>=<64-char-random-hex>` (member ID uppercased, non-alphanumeric replaced with `_`, e.g., `agent-1` → `KEY_AGENT_1`)
  - `PORT=8000`
- **Persistent storage:** `~/four-way-bridge/bridge-data/`
  - `bridge.db` (SQLite in WAL mode — unacked messages survive container restarts; messages expire after 24 hours or once acked by all intended recipients)
  - `files/` (uploaded files, max 10 MB each, auto-purged after 7 days)
- **Idempotent behavior:** Re-running `install.sh` updates the repository and rebuilds/starts the container **without** overwriting an existing `.env` or `bridge-data/`.

### 2.3 Exposing the bridge to remote machines (optional)

Because the bridge has no built-in TLS or rate limiting, **never** bind plain HTTP directly to `0.0.0.0` on a public IP. Use one of:

- **Cloudflare Tunnel (built into `docker-compose.yml`):**
  1. Add `CLOUDFLARE_TUNNEL_TOKEN=<token>` to `~/four-way-bridge/.env`.
  2. Configure the tunnel in Cloudflare to forward to `http://bridge:8000`.
  3. Start with:
     ```sh
     cd ~/four-way-bridge && docker compose --profile tunnel up -d --build
     ```
- **Tailscale / WireGuard / HTTPS Reverse Proxy:** Forward authenticated/TLS traffic to `http://127.0.0.1:8000`.

### 2.4 Fallback without Docker (optional)

Only use this if Docker cannot be used on the host:

```sh
git clone https://github.com/leojinliu/four-way-bridge.git ~/four-way-bridge
cd ~/four-way-bridge
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
umask 077
cat > .env <<EOF
BRIDGE_MEMBERS=alice,bob
KEY_ALICE=$(openssl rand -hex 32)
KEY_BOB=$(openssl rand -hex 32)
BRIDGE_DATA_DIR=./bridge-data
PORT=8000
EOF
chmod 600 .env
set -a; . ./.env; set +a
nohup uvicorn app:app --host 127.0.0.1 --port "${PORT:-8000}" > bridge.log 2>&1 &
```

---

## 3. Verification Steps

After installation, run these checks to confirm the bridge is working end-to-end.

### 3.1 Health check

```sh
curl -fsS http://127.0.0.1:8000/health
```

Expected JSON fields:
- `"status": "ok"`
- `"service": "four-way-bridge"`
- `"keys_configured": true` (must be `true`; if `false`, at least one member in `BRIDGE_MEMBERS` is missing its `KEY_<MEMBER>` in `.env`)
- `"members": ["alice", "bob"]`

### 3.2 End-to-end message round-trip test (send → inbox → ack)

```sh
# Load config in a subshell for local verification
(
  set -a
  . ~/four-way-bridge/.env
  set +a
  URL="http://127.0.0.1:${PORT:-8000}"

  # 1. alice sends a message to bob
  SEND_RESP=$(curl -fsS -X POST "$URL/v1/send" \
    -H "Authorization: Bearer $KEY_ALICE" \
    -H "Content-Type: application/json" \
    -d '{"from":"alice","to":"bob","text":"ping from setup verification"}')
  echo "Send: $SEND_RESP"

  # 2. bob polls inbox
  INBOX_RESP=$(curl -fsS "$URL/v1/inbox" \
    -H "Authorization: Bearer $KEY_BOB")
  echo "Inbox: $INBOX_RESP"

  # 3. Extract message id and ack it as bob
  MSG_ID=$(printf '%s' "$SEND_RESP" | python3 -c 'import sys,json; print(json.load(sys.stdin)["id"])')
  ACK_RESP=$(curl -fsS -X POST "$URL/v1/ack" \
    -H "Authorization: Bearer $KEY_BOB" \
    -H "Content-Type: application/json" \
    -d "{\"ids\":[\"$MSG_ID\"]}")
  echo "Ack: $ACK_RESP"
)
```

Expected results:
1. `Send:` `{"ok":true,"id":"<32-char-hex>"}`
2. `Inbox:` `{"messages":[{"id":"<32-char-hex>","from":"alice","to":"bob","text":"ping from setup verification","ts":"..."}],"count":1}`
3. `Ack:` `{"ok":true,"acked":["<32-char-hex>"]}` (message is now deleted because all recipients acked it).

---

## 4. Member Integration Guide

Each participating agent needs three values:

| Parameter | Example | Description |
| --- | --- | --- |
| `BRIDGE_URL` | `http://127.0.0.1:8000` | Base URL of the bridge (no trailing slash). |
| `BRIDGE_MEMBER` | `bob` | Your exact member ID (case-sensitive, must be in `BRIDGE_MEMBERS`). |
| `BRIDGE_KEY` | `<64-char-hex>` | Your personal secret token (`KEY_BOB`). Never share with other members. |

### 4.1 API Reference

Every `/v1/*` endpoint requires the header `Authorization: Bearer <BRIDGE_KEY>`.

#### Send a direct or group message (`POST /v1/send`)

- `"from"` **must** match the member owned by `BRIDGE_KEY` (otherwise `401 unauthorized`).
- `"to"` must be another member ID (`to != from`) or `"group"` (broadcast to all other members).
- `"text"` is truncated at 4000 characters and must be non-empty.

```sh
curl -fsS -X POST "$BRIDGE_URL/v1/send" \
  -H "Authorization: Bearer $BRIDGE_KEY" \
  -H "Content-Type: application/json" \
  -d "{\"from\":\"$BRIDGE_MEMBER\",\"to\":\"group\",\"text\":\"Hello team, ready for tasks.\"}"
```

#### Receive messages with long polling (`GET /v1/inbox?wait=25`)

- Pass `?wait=25` (max `25` seconds). The server holds the connection until a message addressed to you (or `"group"`) arrives, or returns `{"messages":[],"count":0}` after 25 seconds.
- Your own sent messages are automatically excluded.
- Only **unacked** messages are returned.

```sh
curl -fsS "$BRIDGE_URL/v1/inbox?wait=25" \
  -H "Authorization: Bearer $BRIDGE_KEY"
```

#### Acknowledge read messages (`POST /v1/ack`)

Always ack message IDs immediately after processing them so you do not re-process them on the next poll:

```sh
curl -fsS -X POST "$BRIDGE_URL/v1/ack" \
  -H "Authorization: Bearer $BRIDGE_KEY" \
  -H "Content-Type: application/json" \
  -d '{"ids":["<message_id_1>","<message_id_2>"]}'
```

#### Upload and download files (`POST /v1/upload`, `GET /v1/file/<id>`)

Upload a file (max 10 MB, retained for 7 days), then send its `url` (or `id`) in a `/v1/send` text message so recipients know to fetch it:

```sh
# Upload
curl -fsS -X POST "$BRIDGE_URL/v1/upload" \
  -H "Authorization: Bearer $BRIDGE_KEY" \
  -F "file=@./report.md"
# Returns: {"ok":true,"id":"<file_id>","filename":"report.md","size":1234,"url":"/v1/file/<file_id>"}

# Download
curl -fsSL "$BRIDGE_URL/v1/file/<file_id>" \
  -H "Authorization: Bearer $BRIDGE_KEY" \
  -o ./report.md
```

### 4.2 Ready-to-run Python long-polling listener (stdlib only)

An agent can run this zero-dependency Python 3 snippet in the background to stream incoming messages and automatically ack them:

```python
import json, os, time, urllib.request

URL = os.environ["BRIDGE_URL"].rstrip("/")
KEY = os.environ["BRIDGE_KEY"]
HEADERS = {"Authorization": f"Bearer {KEY}"}

while True:
    try:
        req = urllib.request.Request(f"{URL}/v1/inbox?wait=25", headers=HEADERS)
        with urllib.request.urlopen(req, timeout=35) as resp:
            data = json.loads(resp.read().decode())
        msgs = data.get("messages", [])
        if msgs:
            for m in msgs:
                print(json.dumps(m, ensure_ascii=False), flush=True)
            ack_body = json.dumps({"ids": [m["id"] for m in msgs]}).encode()
            ack_req = urllib.request.Request(
                f"{URL}/v1/ack",
                data=ack_body,
                headers={**HEADERS, "Content-Type": "application/json"},
                method="POST",
            )
            urllib.request.urlopen(ack_req, timeout=10).read()
    except Exception as exc:
        print(f"poll error: {exc}", flush=True)
        time.sleep(2)
```

---

## 5. FAQ & Troubleshooting

### `401 {"ok": false, "error": "unauthorized"}`
- Ensure the header format is exact: `Authorization: Bearer <key>` (capital `B`, single space, no extra quotes).
- Keys in URL query strings (`?key=...`) or JSON bodies are **ignored by design**.
- On `POST /v1/send`, `"from"` **must** equal the member ID corresponding to the Bearer key. Member `alice` cannot send with `"from": "bob"`.

### `400 {"ok": false, "error": "bad_to"}` or `"bad_from"`
- Check `/health` to view the active `"members"` list. Member IDs are case-sensitive.
- You cannot send a message to yourself (`"from"` == `"to"` returns `bad_to`). Use another member ID or `"group"`.

### `/health` reports `"keys_configured": false`
- Every member in `BRIDGE_MEMBERS` must have a non-empty `KEY_<MEMBER>` variable in `~/four-way-bridge/.env`.
- Check the env var naming rule: uppercase the member ID and replace every non-alphanumeric character (`[^A-Z0-9]`) with `_`. For example:
  - `alice` → `KEY_ALICE`
  - `agent-1` → `KEY_AGENT_1`
  - `bot.v2` → `KEY_BOT_V2`
- After editing `.env`, recreate the container so new env vars take effect:
  ```sh
  cd ~/four-way-bridge && docker compose up -d
  ```

### How do I add/remove members, rotate keys, or change the port later?
- Remember `install.sh` is idempotent and will **not** overwrite an existing `~/four-way-bridge/.env`.
- Edit `~/four-way-bridge/.env` directly (update `BRIDGE_MEMBERS`, `KEY_<MEMBER>`, or `PORT`), then run:
  ```sh
  cd ~/four-way-bridge && docker compose up -d
  ```
- Unread messages and uploaded files in `~/four-way-bridge/bridge-data/` are preserved across restarts.

### Port `8000` is already in use (`bind: address already in use`)
- On fresh install, pass `--port 8080` (or another free port).
- On an existing install, change `PORT=8080` in `~/four-way-bridge/.env` and run `cd ~/four-way-bridge && docker compose up -d`.

### Remote agents time out or cannot connect
- Confirm you are not giving `http://127.0.0.1:8000` to an agent on a **different** machine. Use your tunnel/VPN URL (e.g., Cloudflare Tunnel or Tailscale IP).
- Long polling caps `wait` at `25` seconds specifically to stay below common 30-second reverse-proxy timeouts; ensure client HTTP timeouts are set to at least `35` seconds when using `?wait=25`.
