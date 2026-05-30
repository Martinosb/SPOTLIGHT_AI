#!/usr/bin/env bash
set -euo pipefail

CONFIG_DIR="$HOME/.config/ai-spotlight"
BACKUP_FILE="$CONFIG_DIR/.keybindings.backup"
AUTOSTART="$HOME/.config/autostart/ai-spotlight.desktop"
SHORTCUT_PATH_KEY="/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/ai-spotlight/"
SHORTCUT_BASE="org.gnome.settings-daemon.plugins.media-keys.custom-keybinding:$SHORTCUT_PATH_KEY"

echo "==> Stopping daemon"
pkill -f "ai_spotlight" 2>/dev/null || true

echo "==> Removing GNOME shortcut"
EXISTING=$(gsettings get org.gnome.settings-daemon.plugins.media-keys custom-keybindings)
NEW=$(echo "$EXISTING" | sed -E "s|, *'$SHORTCUT_PATH_KEY'||; s|'$SHORTCUT_PATH_KEY', *||; s|\['$SHORTCUT_PATH_KEY'\]|@as []|")
gsettings set org.gnome.settings-daemon.plugins.media-keys custom-keybindings "$NEW"
gsettings reset-recursively "org.gnome.settings-daemon.plugins.media-keys.custom-keybinding:$SHORTCUT_PATH_KEY" 2>/dev/null || true

if [[ -f "$BACKUP_FILE" ]]; then
  echo "==> Restoring previous Super+Space bindings"
  while IFS='=' read -r k v; do
    case "$k" in
      switch-input-source) gsettings set org.gnome.desktop.wm.keybindings switch-input-source "$v" ;;
      switch-input-source-backward) gsettings set org.gnome.desktop.wm.keybindings switch-input-source-backward "$v" ;;
      ibus-trigger) gsettings set org.freedesktop.ibus.general.hotkey triggers "$v" 2>/dev/null || true ;;
    esac
  done < "$BACKUP_FILE"
fi

echo "==> Removing from blur-my-shell whitelist (if present)"
BMS_SCHEMA_DIR=""
for d in "$HOME/.local/share/gnome-shell/extensions/blur-my-shell@aunetx/schemas" \
         "/usr/share/gnome-shell/extensions/blur-my-shell@aunetx/schemas"; do
  [[ -f "$d/gschemas.compiled" ]] && { BMS_SCHEMA_DIR="$d"; break; }
done
if [[ -n "$BMS_SCHEMA_DIR" ]]; then
  GS="gsettings --schemadir $BMS_SCHEMA_DIR"
  CURRENT=$($GS get org.gnome.shell.extensions.blur-my-shell.applications whitelist)
  NEW=$(echo "$CURRENT" | sed -E "s|, *'dev\.martin\.AiSpotlight'||; s|'dev\.martin\.AiSpotlight', *||; s|\['dev\.martin\.AiSpotlight'\]|@as []|")
  $GS set org.gnome.shell.extensions.blur-my-shell.applications whitelist "$NEW"
fi

echo "==> Removing autostart entry"
rm -f "$AUTOSTART"

echo
echo "Uninstalled. Config files left in $CONFIG_DIR (delete manually if desired)."
