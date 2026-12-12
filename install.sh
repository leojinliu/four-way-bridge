#!/usr/bin/env bash
# One-click installer for four-way-bridge.
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/leojinliu/four-way-bridge/main/install.sh | bash
#   curl -fsSL https://raw.githubusercontent.com/leojinliu/four-way-bridge/main/install.sh | bash -s -- --members alice,bob,carol --port 8000
#
# Idempotent: re-running updates the code and ensures the container is running
# without overwriting an existing .env or bridge-data/ directory.

set -euo pipefail

DEFAULT_MEMBERS="alice,bob"
DEFAULT_PORT="8000"
INSTALL_DIR="${BRIDGE_DIR:-$HOME/four-way-bridge}"
REPO_OWNER="${BRIDGE_REPO_OWNER:-leojinliu}"
REPO_NAME="${BRIDGE_REPO_NAME:-four-way-bridge}"
REPO_BRANCH="${BRIDGE_REPO_BRANCH:-main}"
REPO_URL="${BRIDGE_REPO_URL:-https://github.com/${REPO_OWNER}/${REPO_NAME}.git}"
TARBALL_URL="${BRIDGE_TARBALL_URL:-https://github.com/${REPO_OWNER}/${REPO_NAME}/archive/refs/heads/${REPO_BRANCH}.tar.gz}"

COMPOSE_CMD=()
TMP_CLEANUP=""

cleanup() {
  if [ -n "${TMP_CLEANUP:-}" ] && [ -d "${TMP_CLEANUP}" ]; then
    rm -rf "${TMP_CLEANUP}"
  fi
}
trap cleanup EXIT

info()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
ok()    { printf '\033[1;32m[OK]\033[0m %s\n' "$*"; }
warn()  { printf '\033[1;33m[WARN]\033[0m %s\n' "$*" >&2; }
err()   { printf '\033[1;31m[ERROR]\033[0m %s\n' "$*" >&2; }

usage() {
  cat <<'EOF'
four-way-bridge one-click installer

Usage:
  install.sh [options]

Options:
  -m, --members <a,b,c>   Comma-separated member IDs (default: alice,bob)
  -p, --port <port>       Localhost port to publish on 127.0.0.1 (default: 8000)
      --admins <a,b>      Optional comma-separated admin member IDs
      --dir <path>        Install directory (default: ~/four-way-bridge)
  -y, --non-interactive   Do not prompt; use defaults if options are omitted
  -h, --help              Show this help message
EOF
}

check_dependencies() {
  if ! command -v curl >/dev/null 2>&1; then
    err "'curl' is required but not installed."
    exit 1
  fi

  if ! command -v docker >/dev/null 2>&1; then
    err "'docker' is not installed. Install Docker first: https://docs.docker.com/get-docker/"
    exit 1
  fi

  if ! docker info >/dev/null 2>&1; then
    err "Docker daemon is not reachable (is Docker running, and does your user have permission to access it?)."
    exit 1
  fi

  if docker compose version >/dev/null 2>&1; then
    COMPOSE_CMD=(docker compose)
  elif command -v docker-compose >/dev/null 2>&1 && docker-compose version >/dev/null 2>&1; then
    COMPOSE_CMD=(docker-compose)
  else
    err "Docker Compose is not available. Install the Docker Compose plugin ('docker compose')."
    exit 1
  fi
}

# Convert member ID to KEY_<MEMBER> matching app.py:
#   "KEY_" + re.sub(r"[^A-Z0-9]", "_", member.upper())
member_to_key_env() {
  local upper
  upper="$(printf '%s' "$1" | LC_ALL=C tr '[:lower:]' '[:upper:]' | LC_ALL=C sed 's/[^A-Z0-9]/_/g')"
  printf 'KEY_%s' "$upper"
}

generate_random_key() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 32
  elif command -v python3 >/dev/null 2>&1; then
    python3 -c 'import secrets; print(secrets.token_hex(32))'
  elif [ -r /dev/urandom ]; then
    od -An -N32 -tx1 /dev/urandom | LC_ALL=C tr -d ' \n'
    printf '\n'
  else
    err "Cannot generate cryptographic random key (need openssl, python3, or /dev/urandom)."
    exit 1
  fi
}

validate_port() {
  local port="$1"
  if [[ ! "$port" =~ ^[0-9]+$ ]] || [ "$port" -lt 1 ] || [ "$port" -gt 65535 ]; then
    err "Invalid port '$port': must be an integer between 1 and 65535."
    exit 1
  fi
}

# Populates global arrays VALIDATED_MEMBERS and VALIDATED_KEY_ENVS
VALIDATED_MEMBERS=()
VALIDATED_KEY_ENVS=()

parse_and_validate_members() {
  local raw="$1"
  local item trimmed key_env existing idx
  VALIDATED_MEMBERS=()
  VALIDATED_KEY_ENVS=()

  IFS=',' read -r -a raw_items <<< "$raw"
  if [ "${#raw_items[@]}" -gt 0 ]; then
    for item in "${raw_items[@]}"; do
      trimmed="$(printf '%s' "$item" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
      if [ -z "$trimmed" ]; then
        continue
      fi
      if [[ ! "$trimmed" =~ ^[A-Za-z0-9._-]+$ ]]; then
        err "Invalid member ID '$trimmed': use only ASCII letters, digits, '.', '_', or '-'."
        exit 1
      fi
      if [ "$trimmed" = "group" ]; then
        err "Invalid member ID 'group': 'group' is reserved for broadcast messages."
        exit 1
      fi
      key_env="$(member_to_key_env "$trimmed")"
      idx=0
      while [ "$idx" -lt "${#VALIDATED_MEMBERS[@]}" ]; do
        existing="${VALIDATED_MEMBERS[$idx]}"
        if [ "$existing" = "$trimmed" ]; then
          err "Duplicate member ID '$trimmed'."
          exit 1
        fi
        if [ "${VALIDATED_KEY_ENVS[$idx]}" = "$key_env" ]; then
          err "Member IDs '$existing' and '$trimmed' both map to env var '$key_env'. Choose distinct names."
          exit 1
        fi
        idx=$((idx + 1))
      done
      VALIDATED_MEMBERS+=("$trimmed")
      VALIDATED_KEY_ENVS+=("$key_env")
    done
  fi

  if [ "${#VALIDATED_MEMBERS[@]}" -eq 0 ]; then
    err "At least one member ID is required (e.g., --members alice,bob)."
    exit 1
  fi
}

validate_admins() {
  local raw="$1"
  local item trimmed found m
  VALIDATED_ADMINS_CSV=""
  if [ -z "$raw" ]; then
    return 0
  fi
  local admins_list=()
  local raw_items=()
  IFS=',' read -r -a raw_items <<< "$raw"
  if [ "${#raw_items[@]}" -gt 0 ]; then
    for item in "${raw_items[@]}"; do
      trimmed="$(printf '%s' "$item" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
      [ -z "$trimmed" ] && continue
      found=0
      for m in "${VALIDATED_MEMBERS[@]}"; do
        if [ "$m" = "$trimmed" ]; then
          found=1
          break
        fi
      done
      if [ "$found" -eq 0 ]; then
        err "Admin '$trimmed' must also be listed in members."
        exit 1
      fi
      admins_list+=("$trimmed")
    done
  fi
  if [ "${#admins_list[@]}" -gt 0 ]; then
    VALIDATED_ADMINS_CSV="$(IFS=','; printf '%s' "${admins_list[*]}")"
  fi
}

# Safely read KEY=VALUE from .env without sourcing/executing shell code.
read_env_var() {
  local file="$1"
  local key="$2"
  local line val=""
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    line="${line#"${line%%[![:space:]]*}"}"
    case "$line" in
      ""|\#*) continue ;;
    esac
    case "$line" in
      export[[:space:]]*)
        line="${line#export}"
        line="${line#"${line%%[![:space:]]*}"}"
        ;;
    esac
    case "$line" in
      "${key}="*)
        val="${line#*=}"
        if [[ "$val" == \"*\" ]]; then
          val="${val#\"}"
          val="${val%\"}"
        elif [[ "$val" == \'*\' ]]; then
          val="${val#\'}"
          val="${val%\'}"
        fi
        ;;
    esac
  done < "$file"
  printf '%s' "$val"
}

copy_project_files() {
  local src="$1"
  local dst="$2"
  local f
  mkdir -p "$dst"
  for f in app.py Dockerfile docker-compose.yml requirements.txt .env.example .gitignore LICENSE \
           README.md README.zh.md README.ja.md AGENT_SETUP.md install.sh; do
    if [ -f "$src/$f" ]; then
      cp -f "$src/$f" "$dst/$f"
    fi
  done
  if [ -f "$dst/install.sh" ]; then
    chmod +x "$dst/install.sh"
  fi
}

download_tarball_to_dir() {
  local dst="$1"
  if ! command -v tar >/dev/null 2>&1; then
    return 1
  fi
  TMP_CLEANUP="$(mktemp -d)"
  if ! curl -fsSL "$TARBALL_URL" -o "$TMP_CLEANUP/repo.tar.gz" 2>/dev/null; then
    return 1
  fi
  mkdir -p "$TMP_CLEANUP/extracted"
  if ! tar -xzf "$TMP_CLEANUP/repo.tar.gz" --strip-components=1 -C "$TMP_CLEANUP/extracted" 2>/dev/null; then
    return 1
  fi
  copy_project_files "$TMP_CLEANUP/extracted" "$dst"
  return 0
}

sync_repository() {
  local script_dir=""
  if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]:-}" ]; then
    script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  fi

  local abs_target=""
  if [ -d "$INSTALL_DIR" ]; then
    abs_target="$(cd "$INSTALL_DIR" && pwd)"
  fi

  # If running directly inside the target directory and files are already present
  if [ -n "$script_dir" ] && [ "$script_dir" = "$abs_target" ] && [ -f "$INSTALL_DIR/app.py" ]; then
    if [ -d "$INSTALL_DIR/.git" ] && command -v git >/dev/null 2>&1; then
      info "Updating existing git repository in $INSTALL_DIR..."
      git -C "$INSTALL_DIR" pull --ff-only || warn "git pull skipped; using current local files."
    else
      info "Using existing project directory $INSTALL_DIR..."
    fi
    return 0
  fi

  # Target exists already: update without touching .env or bridge-data/
  if [ -d "$INSTALL_DIR" ] && [ -f "$INSTALL_DIR/app.py" ] && [ -f "$INSTALL_DIR/docker-compose.yml" ]; then
    info "Existing installation found at $INSTALL_DIR; updating code..."
    if [ -d "$INSTALL_DIR/.git" ] && command -v git >/dev/null 2>&1; then
      if ! git -C "$INSTALL_DIR" pull --ff-only; then
        warn "Could not fast-forward git repository; continuing with existing files in $INSTALL_DIR."
      fi
    elif download_tarball_to_dir "$INSTALL_DIR"; then
      ok "Updated project files from archive."
    elif [ -n "$script_dir" ] && [ -f "$script_dir/app.py" ] && [ -f "$script_dir/docker-compose.yml" ]; then
      copy_project_files "$script_dir" "$INSTALL_DIR"
      ok "Updated project files from local checkout."
    else
      warn "Could not fetch remote updates; continuing with existing files in $INSTALL_DIR."
    fi
    return 0
  fi

  # Fresh install into INSTALL_DIR
  info "Fetching four-way-bridge into $INSTALL_DIR..."
  mkdir -p "$(dirname "$INSTALL_DIR")"

  if command -v git >/dev/null 2>&1 && [ ! -e "$INSTALL_DIR" ]; then
    if git clone --branch "$REPO_BRANCH" "$REPO_URL" "$INSTALL_DIR" 2>/dev/null; then
      ok "Cloned repository to $INSTALL_DIR."
      return 0
    fi
  fi

  if download_tarball_to_dir "$INSTALL_DIR"; then
    ok "Downloaded repository archive to $INSTALL_DIR."
    return 0
  fi

  if [ -n "$script_dir" ] && [ -f "$script_dir/app.py" ] && [ -f "$script_dir/docker-compose.yml" ]; then
    warn "Remote repository unavailable; copying project files from $script_dir to $INSTALL_DIR."
    copy_project_files "$script_dir" "$INSTALL_DIR"
    return 0
  fi

  err "Failed to clone or download four-way-bridge from $REPO_URL."
  exit 1
}

ensure_compose_port_support() {
  local compose_file="$INSTALL_DIR/docker-compose.yml"
  if [ -f "$compose_file" ] && grep -q '"127\.0\.0\.1:8000:8000"' "$compose_file"; then
    local tmp_file="$compose_file.tmp"
    sed 's/"127\.0\.0\.1:8000:8000"/"127.0.0.1:${PORT:-8000}:8000"/' "$compose_file" > "$tmp_file"
    mv "$tmp_file" "$compose_file"
  fi
}

prompt_members_if_needed() {
  local current_default="$1"
  local answer=""

  if [ -t 0 ]; then
    printf 'Enter comma-separated member IDs [%s]: ' "$current_default" >&2
    if ! IFS= read -r answer; then
      answer=""
    fi
  elif [ -t 1 ] && [ -z "${NONINTERACTIVE:-}" ] && [ -z "${CI:-}" ] && ( : </dev/tty ) 2>/dev/null; then
    printf 'Enter comma-separated member IDs [%s]: ' "$current_default" >/dev/tty
    if ! IFS= read -r answer </dev/tty; then
      answer=""
    fi
  fi

  answer="$(printf '%s' "$answer" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
  if [ -n "$answer" ]; then
    printf '%s' "$answer"
  else
    printf '%s' "$current_default"
  fi
}

wait_for_health() {
  local url="$1"
  local attempt=1
  local max_attempts=30
  local resp=""

  info "Waiting for health check at ${url}/health ..."
  while [ "$attempt" -le "$max_attempts" ]; do
    if resp="$(curl -fsS --max-time 3 "${url}/health" 2>/dev/null)"; then
      if printf '%s' "$resp" | grep -Eq '"status"[[:space:]]*:[[:space:]]*"ok"'; then
        if printf '%s' "$resp" | grep -Eq '"keys_configured"[[:space:]]*:[[:space:]]*false'; then
          warn "/health responded, but keys_configured is false. Check $INSTALL_DIR/.env."
        fi
        ok "Bridge is healthy!"
        return 0
      fi
    fi
    sleep 1
    attempt=$((attempt + 1))
  done

  err "Health check failed after ${max_attempts}s (${url}/health)."
  warn "Recent container logs:"
  (cd "$INSTALL_DIR" && "${COMPOSE_CMD[@]}" logs --tail=30 bridge) >&2 || true
  exit 1
}

main() {
  local arg_members=""
  local arg_port=""
  local arg_admins=""
  local non_interactive=0

  while [ "$#" -gt 0 ]; do
    case "$1" in
      -m|--members)
        if [ "$#" -lt 2 ]; then err "Missing value for $1"; exit 1; fi
        arg_members="$2"
        shift 2
        ;;
      --members=*)
        arg_members="${1#*=}"
        shift
        ;;
      -p|--port)
        if [ "$#" -lt 2 ]; then err "Missing value for $1"; exit 1; fi
        arg_port="$2"
        shift 2
        ;;
      --port=*)
        arg_port="${1#*=}"
        shift
        ;;
      --admins)
        if [ "$#" -lt 2 ]; then err "Missing value for $1"; exit 1; fi
        arg_admins="$2"
        shift 2
        ;;
      --admins=*)
        arg_admins="${1#*=}"
        shift
        ;;
      --dir)
        if [ "$#" -lt 2 ]; then err "Missing value for $1"; exit 1; fi
        INSTALL_DIR="$2"
        shift 2
        ;;
      --dir=*)
        INSTALL_DIR="${1#*=}"
        shift
        ;;
      -y|--non-interactive)
        non_interactive=1
        shift
        ;;
      -h|--help)
        usage
        exit 0
        ;;
      *)
        err "Unknown option: $1 (use --help for usage)"
        exit 1
        ;;
    esac
  done

  if [ -n "$arg_port" ]; then
    validate_port "$arg_port"
  fi

  check_dependencies
  sync_repository
  ensure_compose_port_support

  local env_file="$INSTALL_DIR/.env"
  local data_dir="$INSTALL_DIR/bridge-data"
  local port="$DEFAULT_PORT"
  local env_existed=0
  local member_keys=()
  local idx m k key_env

  mkdir -p "$data_dir"

  if [ -f "$env_file" ]; then
    env_existed=1
    info "Existing .env found at $env_file — preserving existing configuration, keys, and data."
    if [ -n "$arg_members" ] || [ -n "$arg_port" ] || [ -n "$arg_admins" ]; then
      warn "CLI flags (--members/--port/--admins) were ignored because $env_file already exists."
      warn "Edit $env_file directly and run 'cd $INSTALL_DIR && ${COMPOSE_CMD[*]} up -d' to apply changes."
    fi

    local existing_port
    existing_port="$(read_env_var "$env_file" "PORT")"
    if [ -n "$existing_port" ]; then
      port="$existing_port"
    fi

    local existing_members
    existing_members="$(read_env_var "$env_file" "BRIDGE_MEMBERS")"
    if [ -z "$existing_members" ]; then
      existing_members="$DEFAULT_MEMBERS"
    fi
    parse_and_validate_members "$existing_members"

    idx=0
    while [ "$idx" -lt "${#VALIDATED_MEMBERS[@]}" ]; do
      key_env="${VALIDATED_KEY_ENVS[$idx]}"
      k="$(read_env_var "$env_file" "$key_env")"
      member_keys+=("$k")
      idx=$((idx + 1))
    done
  else
    local chosen_members="$arg_members"
    if [ -z "$chosen_members" ]; then
      if [ "$non_interactive" -eq 1 ]; then
        chosen_members="$DEFAULT_MEMBERS"
      else
        chosen_members="$(prompt_members_if_needed "$DEFAULT_MEMBERS")"
      fi
    fi

    parse_and_validate_members "$chosen_members"
    validate_admins "$arg_admins"

    if [ -n "$arg_port" ]; then
      port="$arg_port"
    fi

    local members_csv
    members_csv="$(IFS=','; printf '%s' "${VALIDATED_MEMBERS[*]}")"

    info "Generating member keys and writing $env_file (mode 600)..."
    (
      umask 077
      {
        printf '# Generated by four-way-bridge install.sh\n'
        printf '# Never commit or share this file publicly.\n\n'
        printf 'BRIDGE_MEMBERS=%s\n' "$members_csv"
        if [ -n "${VALIDATED_ADMINS_CSV:-}" ]; then
          printf 'BRIDGE_ADMINS=%s\n' "$VALIDATED_ADMINS_CSV"
        else
          printf '# BRIDGE_ADMINS=\n'
        fi
        printf '\n'
      } > "$env_file"
    )

    idx=0
    while [ "$idx" -lt "${#VALIDATED_MEMBERS[@]}" ]; do
      key_env="${VALIDATED_KEY_ENVS[$idx]}"
      k="$(generate_random_key)"
      member_keys+=("$k")
      printf '%s=%s\n' "$key_env" "$k" >> "$env_file"
      idx=$((idx + 1))
    done

    {
      printf '\nBRIDGE_DATA_DIR=/app/data\n'
      printf 'PORT=%s\n' "$port"
      printf '\n# Optional Cloudflare Tunnel token:\n'
      printf '# CLOUDFLARE_TUNNEL_TOKEN=\n'
    } >> "$env_file"

    chmod 600 "$env_file"
    ok "Created $env_file (permissions 600)."
  fi

  info "Starting four-way-bridge with '${COMPOSE_CMD[*]} up -d'..."
  (cd "$INSTALL_DIR" && "${COMPOSE_CMD[@]}" up -d --build)

  local bridge_url="http://127.0.0.1:${port}"
  wait_for_health "$bridge_url"

  local sender="${VALIDATED_MEMBERS[0]}"
  local sender_key="${member_keys[0]:-<YOUR_KEY>}"
  local recipient="group"
  local recipient_label="group"
  local recipient_key="${member_keys[0]:-<YOUR_KEY>}"

  if [ "${#VALIDATED_MEMBERS[@]}" -ge 2 ]; then
    recipient="${VALIDATED_MEMBERS[1]}"
    recipient_label="$recipient"
    recipient_key="${member_keys[1]:-<YOUR_KEY>}"
  fi

  printf '\n'
  printf '============================================================\n'
  printf '  four-way-bridge is running!\n'
  printf '============================================================\n'
  printf '  Bridge URL : %s\n' "$bridge_url"
  printf '  Install Dir: %s\n' "$INSTALL_DIR"
  printf '  Config File: %s (mode 600%s)\n' "$env_file" "$( [ "$env_existed" -eq 1 ] && printf ', existing preserved' || printf '' )"
  printf '  Data Dir   : %s\n' "$data_dir"
  printf '\n'
  printf '  Member Keys:\n'
  idx=0
  while [ "$idx" -lt "${#VALIDATED_MEMBERS[@]}" ]; do
    m="${VALIDATED_MEMBERS[$idx]}"
    key_env="${VALIDATED_KEY_ENVS[$idx]}"
    k="${member_keys[$idx]:-(not set in .env)}"
    printf '    - %-14s (%s): %s\n' "$m" "$key_env" "$k"
    idx=$((idx + 1))
  done

  printf '\n'
  printf '  Quick Example — send a message (%s -> %s):\n' "$sender" "$recipient"
  printf '    curl -s -X POST %s/v1/send \\\n' "$bridge_url"
  printf '      -H "Authorization: Bearer %s" \\\n' "$sender_key"
  printf '      -H "Content-Type: application/json" \\\n'
  printf '      -d '\''{"from":"%s","to":"%s","text":"hello from %s"}'\''\n' "$sender" "$recipient" "$sender"

  if [ "${#VALIDATED_MEMBERS[@]}" -ge 2 ]; then
    printf '\n'
    printf '  Quick Example — long-poll inbox (%s):\n' "$recipient_label"
    printf '    curl -s "%s/v1/inbox?wait=25" \\\n' "$bridge_url"
    printf '      -H "Authorization: Bearer %s"\n' "$recipient_key"
  fi
  printf '============================================================\n'
}

main "$@"
