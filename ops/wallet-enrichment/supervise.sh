#!/bin/bash
# launchd entry of the permanent wallet operation (RH-PERMANENT-WALLET-
# INTELLIGENCE-01, operating option E; hardened in RH-WALLET-INTELLIGENCE-
# OPTIMIZATION-02). It waits (bounded) for the dedicated PostgreSQL instance,
# starts the controller in the foreground (run.sh) and turns its end into
# launchd's restart decision:
#
#   exit 0  -> launchd does NOT restart: STOPPED (STOP file, revocation, SIGTERM
#              at shutdown), ERROR (hard stop: refused credentials 401/403, a
#              ledger or clock refusal, a security fault; needs the operator's
#              --acknowledge-error), a refusal (exit 3: another controller,
#              another series in force, a previous ERROR, an unbound code, ...),
#              a HOLD (crash loop, below).
#   exit !0 -> launchd restarts it after ThrottleInterval: the process died
#              without a final state (killed, out of memory), or the database
#              was not reachable within the wait (exit 75, EX_TEMPFAIL).
#
# Crash-loop guard: more than MAX_RESTARTS (5) starts within an hour that ended
# without a final state set a HOLD file and exit 0: nothing restarts until the
# operator has looked and removed it (named cause in supervisor.json).
# A STOP or HOLD file present at start is respected (nothing runs): the kill
# switch outranks launchd, across reboots. The controller resumes a window a
# crash left open (waited out, never reused), waits out a database, provider,
# network or time-source outage itself (RECOVERING) and refuses after an ERROR.
# No secrets here; the env file names the databases.
#
# supervisor.json (read by the controller into the dashboard): kind LAUNCHD,
# label, started_at, restarts in the last hour, last exit and its time, hold.
# Logs: with SUPERVISE_LOG_SELF=1 (the plist sets it) this script writes its
# own log, supervise.log in the state directory, rotated at 10 MiB (3 kept).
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
max_restarts=${MAX_RESTARTS:-5}
label=${SUPERVISE_LABEL:-com.rh-agents.wallet-operation}
log_limit=${SUPERVISE_LOG_BYTES:-10485760}
mkdir -p -m 700 "$dir"
stamp() { date -u +%FT%TZ; }
now_s() { date -u +%s; }

if [[ ${SUPERVISE_LOG_SELF:-0} == 1 ]]; then
  log=$dir/supervise.log
  if [[ -f "$log" ]] && (( $(stat -f %z "$log" 2>/dev/null || echo 0) > log_limit )); then
    for n in 2 1; do [[ -f "$log.$n" ]] && mv -f "$log.$n" "$log.$((n + 1))"; done
    mv -f "$log" "$log.1"
  fi
  exec >>"$log" 2>&1
fi

restarts_file=$dir/supervisor.restarts
started=$(stamp)
# Starts within the last hour that ended without a final state.
recent() {
  local cutoff=$(( $(now_s) - 3600 ))
  [[ -f "$restarts_file" ]] || { echo 0; return; }
  awk -v c="$cutoff" '$1 >= c' "$restarts_file" | wc -l | tr -d ' '
}
write_status() {  # <last_exit> <hold>
  local hold_json=null
  [[ -n "$2" ]] && hold_json="\"$2\""
  local last=null
  [[ -n "$1" ]] && last=$1
  printf '{"kind": "LAUNCHD", "label": "%s", "started_at": "%s", "restarts": %s, "last_exit": %s, "last_exit_at": "%s", "hold": %s}\n' \
    "$label" "$started" "$(recent)" "$last" "$(stamp)" "$hold_json" >"$dir/supervisor.json.tmp" \
    && mv -f "$dir/supervisor.json.tmp" "$dir/supervisor.json"
}

echo "=== supervise $series $(stamp) ==="
if [[ -e "$dir/STOP" ]]; then
  echo "STOP file present: not starting (remove $dir/STOP to resume)"
  write_status "" "STOP_FILE"
  exit 0
fi
if [[ -e "$dir/HOLD" ]]; then
  echo "HOLD file present ($(cat "$dir/HOLD" 2>/dev/null)): not starting (remove $dir/HOLD after review)"
  write_status "" "$(head -c 60 "$dir/HOLD" 2>/dev/null || echo HOLD)"
  exit 0
fi
if (( $(recent) >= max_restarts )); then
  echo "CRASH_LOOP: $(recent) starts without a final state within an hour: HOLD set"
  echo "CRASH_LOOP $(stamp)" >"$dir/HOLD"
  write_status "" "CRASH_LOOP"
  exit 0
fi
ready=0
for _ in $(seq "$waits"); do  # at most 5 minutes
  if "$isready" -q -h "$pgsock" -p "$pgport"; then ready=1; break; fi
  sleep "${PG_WAIT_SECONDS:-5}"
done
if [[ $ready -ne 1 ]]; then
  echo "database $pgsock:$pgport not ready after 5 min: launchd retries later"
  write_status 75 ""
  exit 75
fi
write_status "" ""
/bin/bash "$runner" "$series" "$envfile"
code=$?
state=$(/usr/bin/python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("state",""))' \
  "$dir/status.json" 2>/dev/null || echo "")
echo "=== controller ended code=$code state=$state $(stamp) ==="
if [[ -e "$dir/STOP" || $code -eq 0 || $code -eq 3 || $state == "STOPPED" || $state == "ERROR" ]]; then
  write_status "$code" ""
  exit 0
fi
# An end without a final state: counted for the crash-loop guard, restarted.
now_s >>"$restarts_file"
write_status "$code" ""
exit "$code"
