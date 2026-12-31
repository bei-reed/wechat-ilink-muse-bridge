#!/bin/bash
# Zero-token watchdog: pure shell, no agent. Runs via systemd timer every 5m.
set -u
HOME="${HOME:-/home/hatch}"
DATA="$HOME/workspace/wechat-ilink-muse-bridge/data"
LOG="$DATA/watchdog.log"
ts() { date '+%F %T'; }
log() { echo "$(ts) $*" >> "$LOG"; }

[ -e "$DATA/ilink-watchdog-off" ] && exit 0

# Restore units if VM replacement wiped /etc
need_reload=0
for u in wechat-ilink-daemon.service ilink-dispatch.service ilink-dispatch.timer ilink-watchdog.service ilink-watchdog.timer ilink-shared-context.service ilink-shared-context.timer; do
  if [ ! -f "/etc/systemd/system/$u" ] && [ -f "$DATA/$u" ]; then
    cp "$DATA/$u" "/etc/systemd/system/$u" && need_reload=1 && log "restored unit $u"
  fi
done
[ "$need_reload" = 1 ] && systemctl daemon-reload
systemctl is-enabled wechat-ilink-daemon >/dev/null 2>&1 || systemctl enable wechat-ilink-daemon >/dev/null 2>&1
for t in ilink-dispatch.timer ilink-watchdog.timer ilink-shared-context.timer; do
  systemctl is-enabled "$t" >/dev/null 2>&1 || systemctl enable "$t" >/dev/null 2>&1
  systemctl is-active --quiet "$t" || systemctl start "$t"
done

out=$(ILINK_DATA_DIR="$DATA" ILINK_HOOK_STATE_DIR="$HOME/hooks/state" python3 "$HOME/workspace/wechat-ilink-muse-bridge/ilink.py" watchdog --max-age-mins 5 2>&1)
rc=$?
case "$out" in
  *WATCHDOG_OK*|*WATCHDOG_DISABLED*|*WATCHDOG_RECOVERED*)
    systemctl is-active --quiet wechat-ilink-daemon || systemctl start wechat-ilink-daemon
    exit 0 ;;
  *token_expired*)
    log "ALERT token_expired needs rescan: $out"; exit 0 ;;
  *)
    log "watchdog rc=$rc out=$out"
    if ! systemctl is-active --quiet wechat-ilink-daemon; then
      systemctl reset-failed wechat-ilink-daemon 2>/dev/null
      systemctl restart wechat-ilink-daemon && log "restarted daemon (was inactive)"
    elif echo "$out" | grep -qiE 'heartbeat|stale|expired|age'; then
      systemctl reset-failed wechat-ilink-daemon 2>/dev/null
      systemctl restart wechat-ilink-daemon && log "restarted daemon (heartbeat stale)"
    fi
    exit 0 ;;
esac
