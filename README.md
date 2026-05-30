# AI Spotlight

A macOS Spotlight-style overlay for chatting with Gemini, designed for GNOME on Wayland (built and tested on Zorin OS 18.1 / Ubuntu 24.04).

- Press **Super+Space** anywhere to summon a centered, glassmorphic chat bar
- Type a question, hit Enter, watch the answer reveal as it streams
- **Esc** hides. **Ctrl+N** starts a new conversation. Conversation persists until cleared
- Single resident daemon — toggle latency is essentially instant

## Install

```bash
cd ~/Documents/WORKHORSE/AI_ASSISTANT
./install.sh
```

The installer:
1. Installs `google-genai` to your user site-packages
2. Prompts for your **Gemini API key** (free at https://aistudio.google.com/apikey) and writes `~/.config/ai-spotlight/config.toml`
3. Frees `Super+Space` from the GNOME keyboard-layout switcher and IBus (backed up — uninstall restores)
4. Registers `Super+Space` → `python3 -m ai_spotlight --toggle`
5. Installs an autostart entry so the daemon launches at login
6. Starts the daemon now

Once installed: press **Super+Space**.

## Uninstall

```bash
./uninstall.sh
```

Stops the daemon, removes the shortcut, restores your previous Super+Space bindings, removes the autostart entry. Your config in `~/.config/ai-spotlight/` is left alone.

## Configuration

`~/.config/ai-spotlight/config.toml`:

```toml
api_key = "..."
model = "gemini-2.5-flash"          # or "gemini-2.5-pro"
system_prompt = "..."
```

Restart the daemon to pick up changes:
```bash
pkill -f ai_spotlight && python3 -m ai_spotlight &
```

## Making the glass *actually* blur

GTK4 on Wayland can't blur the desktop behind a window — that's the compositor's job. You already have the **Blur My Shell** GNOME extension installed. To get real backdrop blur:

1. Open **Extensions → Blur My Shell → Settings → Applications**
2. Add `dev.martin.AiSpotlight` (the app ID) to the blurred apps list
3. Set blur sigma to ~30 and brightness ~0.6 for a Big-Sur-ish look

Without that, the card uses a semi-opaque dark fill that still looks clean.

## Troubleshooting

- **Shortcut doesn't fire** — check **Settings → Keyboard → View and Customize Shortcuts → Custom Shortcuts**. The entry should be `AI Spotlight` bound to `Super+Space`.
- **"No Gemini API key"** error — fill in `api_key` in the config file, then restart the daemon.
- **Window opens but stays empty** — confirm `google-genai` is installed for *your* python: `python3 -c "import google.genai"`.
- **Want a different hotkey** — edit it in GNOME Settings → Keyboard → Custom Shortcuts (or change the `binding` gsetting under `…custom-keybindings/ai-spotlight/`).

## File layout

```
ai_spotlight/
  __main__.py       entrypoint, flag dispatch
  app.py            Adw.Application, single-instance via D-Bus, toggle
  window.py         frameless overlay, input, streaming reveal
  gemini_client.py  google-genai streaming + in-memory history
  style.css         squircle + glass styling
install.sh / uninstall.sh
config.example.toml
```
