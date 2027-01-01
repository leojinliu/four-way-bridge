#!/usr/bin/env bash
# Runs only when explicitly invoked on the intended NAS. Never generates keys.
set -euo pipefail
set +x
umask 077
script_dir=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
env_file="$script_dir/.env"
if [[ ! -f "$env_file" || -L "$env_file" ]]; then
  echo 'Missing regular .env. Prepare it from .env.example and fill keys privately.' >&2
  exit 1
fi
if [[ $(stat -c '%a' -- "$env_file") != 600 || $(stat -c '%h' -- "$env_file") != 1 \
      || $(stat -c '%u' -- "$env_file") != "$EUID" ]]; then
  echo '.env must belong to this user, have mode 600 and one link; no deployment was attempted.' >&2
  exit 1
fi
command -v docker >/dev/null
command -v curl >/dev/null
docker compose version >/dev/null
compose=(docker compose --env-file "$env_file" -f "$script_dir/docker-compose.nas.yml")
# --quiet avoids expanding key values to stdout.
# Even parser/interpolation errors can quote a line containing credentials.
if ! "${compose[@]}" config --quiet >/dev/null 2>&1; then
  echo 'Compose validation failed; inspect the local configuration privately.' >&2
  exit 1
fi
if ! "${compose[@]}" up -d --build workspace >/dev/null 2>&1; then
  echo 'Compose startup failed; inspect the local deployment privately.' >&2
  exit 1
fi
for attempt in {1..30}; do
  if response=$(curl --noproxy '*' --fail --silent --show-error --max-time 3 \
      http://127.0.0.1:8010/health 2>/dev/null); then
    if [[ "$response" =~ ^\{\"ok\":true,\"members\":[1-9][0-9]*\}$ ]]; then
      echo 'Workspace health check passed on 127.0.0.1:8010.'
      exit 0
    fi
  fi
  sleep 2
done
echo 'Health check failed. Inspect the workspace container locally; no keys were printed.' >&2
exit 1
