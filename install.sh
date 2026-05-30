#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
VENV_DIR="$HOME/.local/share/ai-spotlight/venv"
VENV_PY="$VENV_DIR/bin/python"
CONFIG_DIR="$HOME/.config/ai-spotlight"
CONFIG_FILE="$CONFIG_DIR/config.toml"
AUTOSTART_DIR="$HOME/.config/autostart"
DESKTOP_FILE="$AUTOSTART_DIR/ai-spotlight.desktop"
BACKUP_FILE="$CONFIG_DIR/.keybindings.backup"
SHORTCUT_PATH_KEY="/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/ai-spotlight/"
SHORTCUT_BASE="org.gnome.settings-daemon.plugins.media-keys.custom-keybinding:$SHORTCUT_PATH_KEY"

mkdir -p "$CONFIG_DIR" "$AUTOSTART_DIR" "$(dirname "$VENV_DIR")"

if [[ ! -x "$VENV_PY" ]]; then
  echo "==> Creating venv at $VENV_DIR (with system site-packages so PyGObject/GTK are visible)"
  if ! python3 -m venv --system-site-packages "$VENV_DIR" 2>/dev/null; then
    echo "venv creation failed. Install python3-venv:"
    echo "  sudo apt install python3-venv python3-full"
    exit 1
  fi
fi

echo "==> Installing Python dependencies into venv"
"$VENV_PY" -m pip install --upgrade pip >/dev/null
"$VENV_PY" -m pip install --upgrade google-genai sounddevice httpx pywhispercpp piper-tts >/dev/null

echo "==> Pre-downloading default Piper voice (~60MB)"
"$VENV_PY" - <<'PY' || echo "  voice download skipped; will fetch on first use"
from pathlib import Path
from piper.download_voices import download_voice
d = Path.home() / ".local" / "share" / "ai-spotlight" / "piper-voices"
d.mkdir(parents=True, exist_ok=True)
if not (d / "en_US-amy-medium.onnx").exists():
    download_voice("en_US-amy-medium", d)
print("  voice ready")
PY

if ! dpkg -s libportaudio2 >/dev/null 2>&1; then
  echo "==> libportaudio2 missing — installing (sudo required for voice input)"
  sudo apt install -y libportaudio2 || echo "  install failed; voice input will be disabled"
fi

if ! dpkg -s gir1.2-vte-3.91 >/dev/null 2>&1; then
  echo "==> GTK4 VTE missing — installing (sudo required for the embedded terminal)"
  sudo apt install -y gir1.2-vte-3.91 libvte-2.91-gtk4-0 || echo "  install failed; terminal tab will be disabled"
fi

if ! command -v plocate >/dev/null 2>&1 && ! command -v locate >/dev/null 2>&1; then
  echo "==> plocate missing — installing (sudo required for file search)"
  if sudo apt install -y plocate; then
    sudo updatedb || echo "  initial index build failed; run 'sudo updatedb' manually"
  else
    echo "  install failed; file search will be disabled"
  fi
fi

if command -v ollama >/dev/null 2>&1; then
  if ! ollama list 2>/dev/null | grep -q "^gemma3:270m"; then
    echo "==> Pulling gemma3:270m (~290MB) as default local model"
    ollama pull gemma3:270m || echo "  pull failed; you can pull it later with: ollama pull gemma3:270m"
  fi
fi

echo "==> Verifying GTK4 + libadwaita are visible to the venv"
"$VENV_PY" - <<'PY'
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk, Adw  # noqa: F401
print("  GTK/Adw OK")
PY

if [[ ! -f "$CONFIG_FILE" ]]; then
  echo
  echo "Gemini API key (used for voice transcription only). Get one free at:"
  echo "  https://aistudio.google.com/apikey"
  echo "Input is hidden. Press Enter to skip."
  read -r -s -p "GEMINI_API_KEY: " GKEY
  echo
  echo "Groq API key (used for fast cloud chat — much higher free quota than Gemini)."
  echo "Get one free at: https://console.groq.com/keys"
  echo "Press Enter to skip and rely on local Ollama only."
  read -r -s -p "GROQ_API_KEY: " QKEY
  echo
  cp "$PROJECT_DIR/config.example.toml" "$CONFIG_FILE"
  python3 - "$CONFIG_FILE" "${GKEY:-}" "${QKEY:-}" <<'PY'
import sys, pathlib
p, gkey, qkey = sys.argv[1], sys.argv[2], sys.argv[3]
t = pathlib.Path(p).read_text()
if gkey:
    t = t.replace("PASTE_YOUR_GEMINI_KEY_HERE", gkey)
if qkey:
    t = t.replace('groq_api_key = ""', f'groq_api_key = "{qkey}"')
pathlib.Path(p).write_text(t)
PY
  chmod 600 "$CONFIG_FILE"
  echo "  wrote $CONFIG_FILE"
else
  echo "==> Config already exists at $CONFIG_FILE (leaving untouched)"
fi

echo "==> Freeing Super+Space (backing up existing bindings)"
if [[ ! -f "$BACKUP_FILE" ]]; then
  {
    echo "switch-input-source=$(gsettings get org.gnome.desktop.wm.keybindings switch-input-source)"
    echo "switch-input-source-backward=$(gsettings get org.gnome.desktop.wm.keybindings switch-input-source-backward)"
    echo "ibus-trigger=$(gsettings get org.freedesktop.ibus.general.hotkey triggers 2>/dev/null || echo '[]')"
  } > "$BACKUP_FILE"
  echo "  backup saved to $BACKUP_FILE"
fi
gsettings set org.gnome.desktop.wm.keybindings switch-input-source "['XF86Keyboard']" || true
gsettings set org.gnome.desktop.wm.keybindings switch-input-source-backward "['<Shift>XF86Keyboard']" || true
gsettings set org.freedesktop.ibus.general.hotkey triggers "[]" 2>/dev/null || true

LAUNCH_CMD="$VENV_PY -m ai_spotlight --toggle"
DAEMON_CMD="$VENV_PY -m ai_spotlight"

echo "==> Registering Super+Space → ai-spotlight --toggle"
EXISTING=$(gsettings get org.gnome.settings-daemon.plugins.media-keys custom-keybindings)
if [[ "$EXISTING" != *"ai-spotlight"* ]]; then
  if [[ "$EXISTING" == "@as []" || "$EXISTING" == "[]" ]]; then
    NEW="['$SHORTCUT_PATH_KEY']"
  else
    NEW="${EXISTING%]}, '$SHORTCUT_PATH_KEY']"
  fi
  gsettings set org.gnome.settings-daemon.plugins.media-keys custom-keybindings "$NEW"
fi
gsettings set "$SHORTCUT_BASE" name 'AI Spotlight'
gsettings set "$SHORTCUT_BASE" command "sh -c 'cd $PROJECT_DIR && $LAUNCH_CMD'"
gsettings set "$SHORTCUT_BASE" binding '<Super>space'

echo "==> Enabling backdrop blur via blur-my-shell (if installed)"
BMS_SCHEMA_DIR=""
for d in "$HOME/.local/share/gnome-shell/extensions/blur-my-shell@aunetx/schemas" \
         "/usr/share/gnome-shell/extensions/blur-my-shell@aunetx/schemas"; do
  [[ -f "$d/gschemas.compiled" ]] && { BMS_SCHEMA_DIR="$d"; break; }
done
if [[ -n "$BMS_SCHEMA_DIR" ]]; then
  GS="gsettings --schemadir $BMS_SCHEMA_DIR"
  CURRENT=$($GS get org.gnome.shell.extensions.blur-my-shell.applications whitelist)
  if [[ "$CURRENT" != *"dev.martin.AiSpotlight"* ]]; then
    if [[ "$CURRENT" == "@as []" || "$CURRENT" == "[]" ]]; then
      $GS set org.gnome.shell.extensions.blur-my-shell.applications whitelist "['dev.martin.AiSpotlight']"
    else
      $GS set org.gnome.shell.extensions.blur-my-shell.applications whitelist "${CURRENT%]}, 'dev.martin.AiSpotlight']"
    fi
  fi
  $GS set org.gnome.shell.extensions.blur-my-shell.applications blur true
  $GS set org.gnome.shell.extensions.blur-my-shell.applications sigma 30
  $GS set org.gnome.shell.extensions.blur-my-shell.applications opacity 255
  $GS set org.gnome.shell.extensions.blur-my-shell.applications dynamic-opacity false
  $GS set org.gnome.shell.extensions.blur-my-shell.applications corner-radius 22
  echo "  added dev.martin.AiSpotlight to blur-my-shell whitelist"
else
  echo "  blur-my-shell not detected — skipping (the card still looks fine, just no live blur)"
fi

echo "==> Installing the window-switcher GNOME Shell extension"
EXT_UUID="aiwindows@martin"
EXT_SRC="$PROJECT_DIR/gnome-extension/$EXT_UUID"
EXT_DST="$HOME/.local/share/gnome-shell/extensions/$EXT_UUID"
if [[ -d "$EXT_SRC" ]]; then
  mkdir -p "$EXT_DST"
  cp "$EXT_SRC/metadata.json" "$EXT_SRC/extension.js" "$EXT_DST/"
  ENABLED=$(gsettings get org.gnome.shell enabled-extensions)
  if [[ "$ENABLED" != *"$EXT_UUID"* ]]; then
    if [[ "$ENABLED" == "@as []" || "$ENABLED" == "[]" ]]; then
      gsettings set org.gnome.shell enabled-extensions "['$EXT_UUID']"
    else
      gsettings set org.gnome.shell enabled-extensions "${ENABLED%]}, '$EXT_UUID']"
    fi
  fi
  # Works immediately on X11 / if already loaded; on Wayland it activates at next login.
  gnome-extensions enable "$EXT_UUID" 2>/dev/null || true
  echo "  installed $EXT_UUID (window switching activates after your next LOG OUT/IN on Wayland)"
else
  echo "  extension source not found — window switching will be disabled"
fi

echo "==> Installing autostart entry"
cat > "$DESKTOP_FILE" <<EOF
[Desktop Entry]
Type=Application
Name=AI Spotlight
Comment=Spotlight-style AI chat overlay
Exec=sh -c "cd $PROJECT_DIR && $DAEMON_CMD"
Path=$PROJECT_DIR
X-GNOME-Autostart-enabled=true
NoDisplay=true
Terminal=false
EOF

echo "==> Starting daemon now"
pkill -f "ai_spotlight" 2>/dev/null || true
(cd "$PROJECT_DIR" && nohup $DAEMON_CMD >/tmp/ai-spotlight.log 2>&1 &) || true

echo
echo "Done. Press Super+Space to summon AI Spotlight."
echo "Config:       $CONFIG_FILE"
echo "Venv:         $VENV_DIR"
echo "Daemon log:   /tmp/ai-spotlight.log"
echo "Restart with: pkill -f ai_spotlight && (cd $PROJECT_DIR && $DAEMON_CMD &)"
