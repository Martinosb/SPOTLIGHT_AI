#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
HOST_PY="$DIR/native_host.py"
EXT_ID="$(cat "$DIR/extension/.extid")"
HOST_NAME="com.aispotlight.tabs"

chmod +x "$HOST_PY"

MANIFEST_JSON=$(cat <<EOF
{
  "name": "$HOST_NAME",
  "description": "AI Spotlight tab bridge",
  "path": "$HOST_PY",
  "type": "stdio",
  "allowed_origins": ["chrome-extension://$EXT_ID/"]
}
EOF
)

for d in \
  "$HOME/.config/google-chrome/NativeMessagingHosts" \
  "$HOME/.config/google-chrome-beta/NativeMessagingHosts" \
  "$HOME/.config/chromium/NativeMessagingHosts"; do
  if [[ -d "$(dirname "$d")" ]]; then
    mkdir -p "$d"
    echo "$MANIFEST_JSON" > "$d/$HOST_NAME.json"
    echo "  installed host manifest -> $d/$HOST_NAME.json"
  fi
done

echo
echo "Native host registered for extension id: $EXT_ID"
echo
echo "Next, load the extension in Chrome:"
echo "  1. Open chrome://extensions"
echo "  2. Toggle 'Developer mode' (top-right) ON"
echo "  3. Click 'Load unpacked'"
echo "  4. Select:  $DIR/extension"
echo "  5. Confirm the extension ID shows as: $EXT_ID"
echo "  6. Fully quit and reopen Chrome so the background connection starts."
