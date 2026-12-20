#!/bin/bash
J="gui/$(id -u)/local.vps-tunnel"
STATE_DIR="${TMPDIR:-$(/usr/bin/getconf DARWIN_USER_TEMP_DIR)}"
S="${STATE_DIR%/}/vps-tunnel.state"   # user-private temp dir, cleared on reboot
/bin/launchctl print "$J" 2>/dev/null | /usr/bin/grep -q "state = running" && now="running" || now="not running"
if [ "$now" != "$(cat "$S" 2>/dev/null)" ]; then
  echo "$now" > "$S"
  [ "$now" = "running" ] && icon="🟢" || icon="🔴"
  /usr/bin/osascript -e "display notification \"Tunnel is $now\" with title \"$icon Langfuse tunnel\""
fi
