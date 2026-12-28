#!/bin/bash
# macOS autostart of the permanent wallet operation: install, status,
# controlled stop and removal of its two launchd agents
# (RH-WALLET-INTELLIGENCE-OPTIMIZATION-02, option D; nothing here runs
# without the operator calling it).
#
#   com.rh-agents.pg-intelligence   the wallet memory's PostgreSQL (port 55438)
#   com.rh-agents.wallet-operation  the controller (discovery inside it), via supervise.sh
#
# What the data operation needs, and nothing else: the database and the
# controller. The APIs (8100, 8103, 8120), the frontends (3000, 3003) and the
# observer database (55433) only serve the dashboard; data is collected and
# analysed without them, so they are not installed here.
#
#   launchd.sh render    <runtime-repo> <series> <env-file> <out-dir>
#   launchd.sh install   <runtime-repo> <series> <env-file> --confirm-install
#   launchd.sh status    <series>
#   launchd.sh stop      <series>                       # the kill switch, waits for STOPPED
#   launchd.sh uninstall <series> --confirm-uninstall [--keep-pg]
#
# install can be repeated: an agent loaded with the same definition is kept and
# not restarted; a changed controller agent is replaced; a changed database
# agent never restarts a running database (its new definition is loaded when
# launchd does not run postgres itself, else it takes effect at the next start).
# install refuses while a controller of the series runs and its agent would
# change (stop it first), when the runtime checkout is not clean, or when the
# env file is readable by others. The database agent leaves a hand-started
# instance alone (pg-run.sh) and takes over at the next boot. The database
# agent runs pg-run.sh from the runtime checkout: keep that checkout until a
# later install has moved the agent. stop sets the
# STOP file (the kill switch outranks launchd; remove it by hand to resume).
# uninstall boots out the controller agent (SIGTERM: the controller ends
# STOPPED), then, unless --keep-pg, the database agent (a smart shutdown of a
# database launchd started).
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
launchctl=${LAUNCHCTL:-/bin/launchctl}
plutil=${PLUTIL:-/usr/bin/plutil}
agents=${AGENTS_DIR:-$HOME/Library/LaunchAgents}
pgbin=${PGBIN:-/opt/homebrew/opt/postgresql@17/bin}
pgdata=${PGDATA_DIR:-$HOME/.local/share/rh-solana-intelligence/pgdata}
pgsock=${PGSOCK:-$HOME/.local/share/rh-solana-intelligence/pgsock}
pgport=${PGPORT:-55438}
root=${SOLANA_WALLET_ENRICHMENT_ROOT:-$HOME/.local/share/rh-solana-intelligence}
logs=${LOG_DIR:-$root/logs}
domain="gui/$(id -u)"
pg_label=com.rh-agents.pg-intelligence
op_label=com.rh-agents.wallet-operation
path_value="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"

die() { echo "REFUSED: $*" >&2; exit 2; }

render() {  # <repo> <series> <env> <out-dir>
  local repo=$1 series=$2 env=$3 out=$4
  mkdir -p "$out" "$logs"
  sed -e "s#__REPO__#$repo#g" -e "s#__PGBIN__#$pgbin#g" -e "s#__PGDATA__#$pgdata#g" \
      -e "s#__LOG__#$logs/postgres-launchd.log#g" \
      "$here/com.rh-agents.pg-intelligence.plist.template" >"$out/$pg_label.plist"
  sed -e "s#__REPO__#$repo#g" -e "s#__SERIES__#$series#g" -e "s#__ENV__#$env#g" \
      -e "s#__PGSOCK__#$pgsock#g" -e "s#__PGPORT__#$pgport#g" \
      -e "s#__LOG__#$logs/wallet-operation-launchd.log#g" -e "s#__PATH__#$path_value#g" \
      "$here/com.rh-agents.wallet-operation.plist.template" >"$out/$op_label.plist"
  if [[ -x "$plutil" ]]; then
    "$plutil" -lint "$out/$pg_label.plist" "$out/$op_label.plist" >/dev/null
  else  # not macOS (CI): at least well-formed XML; install runs on macOS only
    python3 -I -c 'import sys, xml.dom.minidom as m; [m.parse(p) for p in sys.argv[1:]]' \
      "$out/$pg_label.plist" "$out/$op_label.plist" || die "PLIST_NOT_WELL_FORMED"
  fi
  if grep -q "__[A-Z]*__" "$out/$pg_label.plist" "$out/$op_label.plist"; then
    die "PLACEHOLDER_LEFT"
  fi
}

controller_running() {  # <series>
  pgrep -f "enrichctl start --series-id $1( |$)" >/dev/null 2>&1
}

loaded() { "$launchctl" print "$domain/$1" >/dev/null 2>&1; }

agent_state() {  # <label> <staged-dir>: ABSENT, KEPT (loaded, same definition) or CHANGED
  if ! loaded "$1"; then echo ABSENT
  elif cmp -s "$2/$1.plist" "$agents/$1.plist"; then echo KEPT
  else echo CHANGED; fi
}

put() {  # <label> <staged-dir>: replace the definition in one step
  mkdir -p "$agents"
  cp "$2/$1.plist" "$agents/.$1.plist.new"
  mv "$agents/.$1.plist.new" "$agents/$1.plist"
}

wait_unloaded() {  # bootout returns before the job is gone; bootstrap then fails
  for _ in $(seq 50); do loaded "$1" || return 0; sleep 0.2; done
  die "STILL_LOADED:$1"
}

install_pg() {  # <staged-dir>: never restarts a running database
  case "$(agent_state $pg_label "$1")" in
    KEPT) echo "$pg_label: KEPT (loaded with the same definition, not restarted)" ;;
    ABSENT)
      put $pg_label "$1"
      "$launchctl" bootstrap "$domain" "$agents/$pg_label.plist"
      echo "$pg_label: INSTALLED" ;;
    CHANGED)
      put $pg_label "$1"
      if "$launchctl" print "$domain/$pg_label" 2>/dev/null | grep -qE '^[[:space:]]*pid = '; then
        # launchd itself runs postgres: booting the job out would stop it.
        echo "$pg_label: DEFINITION_REPLACED (the running database stays; effective at the next start)"
      else
        # The job is loaded but runs nothing (a hand-started postmaster): the
        # new job finds that postmaster and leaves it alone (pg-run.sh).
        "$launchctl" bootout "$domain/$pg_label" 2>/dev/null || true
        wait_unloaded $pg_label
        "$launchctl" bootstrap "$domain" "$agents/$pg_label.plist"
        echo "$pg_label: UPDATED (the running database was not touched)"
      fi ;;
  esac
}

cmd=${1:-}
case "$cmd" in
  render)
    [[ $# -eq 5 ]] || die "usage: render <runtime-repo> <series> <env-file> <out-dir>"
    render "$2" "$3" "$4" "$5"
    echo "rendered: $5/$pg_label.plist $5/$op_label.plist"
    ;;
  install)
    [[ $# -eq 5 && $5 == --confirm-install ]] || die "usage: install <runtime-repo> <series> <env-file> --confirm-install"
    repo=$2 series=$3 env=$4
    [[ -f "$repo/ops/wallet-enrichment/supervise.sh" ]] || die "NOT_A_RUNTIME_CHECKOUT"
    [[ -z "$(git -C "$repo" status --porcelain)" ]] || die "RUNTIME_CHECKOUT_NOT_CLEAN"
    [[ -f "$env" ]] || die "ENV_FILE_MISSING"
    [[ $(stat -f %Lp "$env") == 600 ]] || die "ENV_FILE_NOT_PRIVATE (chmod 600)"
    staged=$(mktemp -d)
    trap 'rm -rf "$staged"' EXIT
    render "$repo" "$series" "$env" "$staged"
    op_state=$(agent_state $op_label "$staged")
    if [[ $op_state != KEPT ]] && controller_running "$series"; then
      die "CONTROLLER_RUNNING (stop it first: launchd.sh stop, or stop.sh outside launchd)"
    fi
    install_pg "$staged"
    case "$op_state" in
      KEPT) echo "$op_label: KEPT (loaded with the same definition, not restarted)" ;;
      CHANGED)
        "$launchctl" bootout "$domain/$op_label" 2>/dev/null || true
        wait_unloaded $op_label
        put $op_label "$staged"
        "$launchctl" bootstrap "$domain" "$agents/$op_label.plist"
        echo "$op_label: UPDATED" ;;
      *)
        put $op_label "$staged"
        "$launchctl" bootstrap "$domain" "$agents/$op_label.plist"
        echo "$op_label: INSTALLED" ;;
    esac
    echo "installed: $pg_label $op_label (runtime $(git -C "$repo" rev-parse HEAD))"
    ;;
  status)
    [[ $# -eq 2 ]] || die "usage: status <series>"
    dir=$root/wallet-enrichment/$2
    for label in $pg_label $op_label; do
      if "$launchctl" print "$domain/$label" >/tmp/.launchd-status.$$ 2>/dev/null; then
        echo "$label: LOADED $(grep -E '^\s*(state|pid|last exit code) =' /tmp/.launchd-status.$$ | tr -s ' ' | tr '\n' ';')"
      else
        echo "$label: NOT_LOADED"
      fi
      rm -f /tmp/.launchd-status.$$
    done
    [[ -e "$dir/STOP" ]] && echo "STOP file: present (kill switch)"
    [[ -e "$dir/HOLD" ]] && echo "HOLD file: $(cat "$dir/HOLD")"
    [[ -f "$dir/supervisor.json" ]] && echo "supervisor: $(cat "$dir/supervisor.json")"
    if [[ -f "$dir/status.json" ]]; then
      /usr/bin/python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print("controller:", d.get("state"), d.get("reason"), "pid", d.get("pid"), "heartbeat", d.get("heartbeat_at"))' "$dir/status.json"
    fi
    ;;
  stop)
    [[ $# -eq 2 ]] || die "usage: stop <series>"
    dir=$root/wallet-enrichment/$2
    mkdir -p -m 700 "$dir"
    touch "$dir/STOP"
    echo "STOP set: $dir/STOP; waiting for the controller to end (at most ${STOP_WAIT_SECONDS:-120} s)"
    for _ in $(seq "${STOP_WAIT_SECONDS:-120}"); do
      controller_running "$2" || { echo "controller ended"; exit 0; }
      sleep 1
    done
    echo "controller still running: look at $dir/status.json" >&2
    exit 1
    ;;
  uninstall)
    [[ $# -ge 3 && $3 == --confirm-uninstall ]] || die "usage: uninstall <series> --confirm-uninstall [--keep-pg]"
    keep_pg=${4:-}
    "$launchctl" bootout "$domain/$op_label" 2>/dev/null || echo "$op_label: not loaded"
    rm -f "$agents/$op_label.plist"
    if [[ $keep_pg != --keep-pg ]]; then
      "$launchctl" bootout "$domain/$pg_label" 2>/dev/null || echo "$pg_label: not loaded"
      rm -f "$agents/$pg_label.plist"
    fi
    echo "uninstalled ($([[ $keep_pg == --keep-pg ]] && echo "database agent kept" || echo "both agents"))"
    ;;
  *)
    die "usage: launchd.sh render|install|status|stop|uninstall ..."
    ;;
esac
