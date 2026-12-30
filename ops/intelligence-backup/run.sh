#!/bin/bash
# One command of the local backup in the foreground, for launchd
# (com.rh-agents.intelligence-backup) and for the operator:
#   run.sh <config.toml> <check|run|verify|restore-check|status|retention> [options]
# No variable of the caller reaches it: no provider key, no PG* setting.
set -euo pipefail
[[ $# -ge 2 && $1 == /* ]] || { echo "usage: run.sh /path/backup.toml <command> [options]" >&2; exit 2; }
config=$1 command=$2; shift 2
cd "$(dirname "$0")/../../backend"
exec /usr/bin/env -i HOME="$HOME" PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin" \
  uv run --locked --offline python -m src.solana.backup "$command" --config "$config" "$@"
