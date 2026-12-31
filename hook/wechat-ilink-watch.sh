#!/usr/bin/env bash
set -euo pipefail
export ILINK_DATA_DIR="$HOME/workspace/wechat-ilink-muse-bridge/data"
export ILINK_CLIENT="$HOME/workspace/wechat-ilink-muse-bridge/ilink.py"
export ILINK_HOOK_STATE_DIR="$HOME/hooks/state"
# Boot-time restore: environment replacement wipes /etc units. The first hook
# poll after boot/wake restores them from the home copies immediately instead
# of waiting for the heartbeat-stale threshold in the watch script.
if [ ! -f /etc/systemd/system/wechat-ilink-daemon.service ] || [ ! -f /etc/systemd/system/ilink-watchdog.timer ]; then
  bash "$HOME/workspace/wechat-ilink-muse-bridge/watchdog.sh" >/dev/null 2>&1 || true
fi
exec bash "$HOME/workspace/wechat-ilink-muse-bridge/examples/muse-hook/ilink-watch.sh"
