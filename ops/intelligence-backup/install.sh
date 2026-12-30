#!/bin/bash
# The daily backup's launchd agent (macOS): show, install, status, uninstall.
# Nothing here runs without the operator calling it. No command starts a backup,
# touches an existing one, another agent, a server or its configuration.
#
#   install.sh plan      <config.toml>                      # prints the agent, changes nothing
#   install.sh install   <config.toml> --confirm-install    # loads it; the first run is by calendar
#   install.sh status    <config.toml>
#   install.sh uninstall <config.toml> --confirm-uninstall  # the backups stay
#
# Run it from the runtime checkout: the agent executes the code beside this script.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$here/../.." && pwd)
launchctl=${LAUNCHCTL:-/bin/launchctl}
agents=${AGENTS_DIR:-$HOME/Library/LaunchAgents}
log=${LOG_FILE:-$HOME/.local/share/rh-solana-intelligence/logs/intelligence-backup.log}
label=com.rh-agents.intelligence-backup
domain="gui/$(id -u)"

die() { echo "REFUSED: $*" >&2; exit 2; }
backup() { "$here/run.sh" "$config" "$@"; }
loaded() { "$launchctl" print "$domain/$label" >/dev/null 2>&1; }

render() {
  local calendar
  calendar=$(backup calendar)
  [[ $calendar == "<dict>"* ]] || die "NO_CALENDAR"
  sed -e "s#__REPO__#$repo#g" -e "s#__CONFIG__#$config#g" -e "s#__LOG__#$log#g" \
      -e "s#__CALENDAR__#$calendar#g" "$here/$label.plist.template"
}

[[ $# -ge 2 && $2 == /* ]] || die "usage: install.sh plan|install|status|uninstall /path/backup.toml [--confirm-...]"
cmd=$1 config=$2 confirm=${3:-}
[[ -f $config ]] || die "CONFIG_MISSING"
[[ "$repo$config$log" != *[\#\&\<\>\\]* ]] || die "PATH_WITH_SPECIAL_CHARACTERS"

case "$cmd" in
  plan)
    render
    ;;
  install)
    [[ $confirm == --confirm-install ]] || die "add --confirm-install"
    [[ $(uname) == Darwin ]] || die "MACOS_ONLY"
    [[ $(stat -f %Lp "$config") == 600 ]] || die "CONFIG_NOT_PRIVATE (chmod 600)"
    [[ -z $(git -C "$repo" status --porcelain) ]] || die "RUNTIME_CHECKOUT_NOT_CLEAN"
    ! loaded || die "ALREADY_LOADED (uninstall it first)"
    [[ -d $(dirname "$log") ]] || die "LOG_DIRECTORY_MISSING"
    backup check || die "NOT_READY (see above)"
    mkdir -p "$agents"
    render >"$agents/.$label.plist.new"
    plutil -lint "$agents/.$label.plist.new" >/dev/null || die "PLIST_NOT_WELL_FORMED"
    mv "$agents/.$label.plist.new" "$agents/$label.plist"
    "$launchctl" bootstrap "$domain" "$agents/$label.plist"
    backup announce --installed yes >/dev/null
    echo "$label: INSTALLED (nothing was started; the first run is the next calendar time)"
    ;;
  status)
    if loaded; then
      "$launchctl" print "$domain/$label" | grep -E '^[[:space:]]*(state|runs|last exit code) = ' || true
    else
      echo "$label: NOT_LOADED"
    fi
    backup status
    ;;
  uninstall)
    [[ $confirm == --confirm-uninstall ]] || die "add --confirm-uninstall"
    # A run in progress gets SIGTERM and ends as FAILED; its directory stays.
    if loaded; then "$launchctl" bootout "$domain/$label"; fi
    # The definition is kept beside the configuration's log, not deleted.
    if [[ -f $agents/$label.plist ]]; then
      mv "$agents/$label.plist" "$(dirname "$log")/$label.plist.uninstalled-$(date +%Y%m%dT%H%M%S)"
    fi
    backup announce --installed no >/dev/null
    echo "$label: UNINSTALLED (all backups stay)"
    ;;
  *) die "unknown command $cmd" ;;
esac
