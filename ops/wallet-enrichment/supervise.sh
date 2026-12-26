#!/bin/bash
# launchd entry of the permanent wallet operation (RH-PERMANENT-WALLET-
# INTELLIGENCE-01, operating option E). It waits (bounded) for the dedicated
# PostgreSQL instance, starts the controller in the foreground (run.sh) and
# turns its end into launchd's restart decision:
#
#   exit 0  -> launchd does NOT restart: STOPPED (STOP file, revocation, SIGTERM
#              at shutdown), ERROR (hard stop: needs the operator's
#              --acknowledge-error), or a refusal (exit 3: another controller,
#              another series in force, a previous ERROR, an unbound code, ...).
#   exit !0 -> launchd restarts it after ThrottleInterval: the process died
#              without a final state (killed, out of memory), or the database
#              was not reachable within the wait (exit 75, EX_TEMPFAIL).
#
# A STOP file present at start is respected (nothing runs). The controller
# itself resumes a window a crash left open (waited out, never reused) and
# refuses after an ERROR. No secrets here; the env file names the databases.
#
#   ops/wallet-enrichment/supervise.sh <operation-id> <env-file> <pg-socket-dir> <pg-port>
set -uo pipefail
series=${1:?operation id}
envfile=${2:?env file}
pgsock=${3:?postgres socket directory}
pgport=${4:?postgres port}
repo=$(cd "$(dirname "$0")/../.." && pwd)
root=${SOLANA_WALLET_ENRICHMENT_ROOT:-$HOME/.local/share/rh-solana-intelligence}
dir=$root/wallet-enrichment/$series
isready=${PG_ISREADY:-/opt/homebrew/opt/postgresql@17/bin/pg_isready}
runner=${WALLET_RUN_SCRIPT:-$repo/ops/wallet-enrichment/run.sh}  # tests replace it
waits=${PG_WAIT_TRIES:-60}
mkdir -p -m 700 "$dir"
stamp() { date -u +%FT%TZ; }
echo "=== supervise $series $(stamp) ==="
if [[ -e "$dir/STOP" ]]; then
  echo "STOP file present: not starting (remove $dir/STOP to resume)"
  exit 0
fi
ready=0
for _ in $(seq "$waits"); do  # at most 5 minutes
  if "$isready" -q -h "$pgsock" -p "$pgport"; then ready=1; break; fi
  sleep "${PG_WAIT_SECONDS:-5}"
done
if [[ $ready -ne 1 ]]; then
  echo "database $pgsock:$pgport not ready after 5 min: launchd retries later"
  exit 75
fi
/bin/bash "$runner" "$series" "$envfile"
code=$?
state=$(/usr/bin/python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("state",""))' \
  "$dir/status.json" 2>/dev/null || echo "")
echo "=== controller ended code=$code state=$state $(stamp) ==="
if [[ -e "$dir/STOP" || $code -eq 0 || $code -eq 3 || $state == "STOPPED" || $state == "ERROR" ]]; then
  exit 0
fi
exit "$code"
