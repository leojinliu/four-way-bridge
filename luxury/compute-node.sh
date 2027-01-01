#!/usr/bin/env bash
set -euo pipefail
set +x
umask 077
script_dir=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
exec python3 "$script_dir/compute_node.py" "$@"
