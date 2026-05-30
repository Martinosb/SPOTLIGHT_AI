from __future__ import annotations

import html as _html
import markdown


_md = markdown.Markdown(
    extensions=["fenced_code", "tables", "sane_lists", "nl2br"],
    output_format="html5",
)


def render_markdown(text: str) -> str:
    _md.reset()
    return _md.convert(text or "")


def escape(text: str) -> str:
    return _html.escape(text, quote=True)


PAGE_HTML = r"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><style>
:root {
  color-scheme: dark;
  --fg: #ececef;
  --fg-dim: #9aa0a6;
  --accent: #8ab4ff;
  --code-bg: rgba(255,255,255,0.06);
  --code-border: rgba(255,255,255,0.10);
}
html, body {
  margin: 0; padding: 0;
  background: transparent;
  color: var(--fg);
  font: 14px/1.55 -apple-system, "SF Pro Text", "Inter", "Segoe UI", system-ui, sans-serif;
  -webkit-font-smoothing: antialiased;
  text-rendering: optimizeLegibility;
}
body { padding: 6px 22px 20px; }
.turn { animation: fadeUp 220ms ease-out; }
.role {
  display: flex; align-items: center; gap: 10px;
  font-size: 11px; letter-spacing: 0.04em; text-transform: uppercase;
  color: var(--fg-dim); margin: 14px 0 6px;
}
.speak-btn {
  font: inherit;
  text-transform: none; letter-spacing: 0;
  background: rgba(255,255,255,0.06);
  border: 1px solid rgba(255,255,255,0.10);
  color: rgba(255,255,255,0.7);
  padding: 1px 9px; border-radius: 999px;
  cursor: pointer; opacity: 0; transition: opacity 120ms ease;
}
.assistant:hover .speak-btn { opacity: 1; }
.speak-btn:hover { background: rgba(255,255,255,0.14); color: #fff; }
.speak-btn.speaking { opacity: 1; color: #8ab4ff; border-color: rgba(138,180,255,0.45); }
.user .body { font-weight: 600; color: #fff; }
.assistant .body p { margin: 0 0 8px; }
.assistant .body p:last-child { margin-bottom: 0; }
.assistant .body ul, .assistant .body ol { margin: 4px 0 8px 22px; padding: 0; }
.assistant .body li { margin: 2px 0; }
.assistant .body h1, .assistant .body h2, .assistant .body h3 {
  margin: 14px 0 6px; font-weight: 600; line-height: 1.3;
}
.assistant .body h1 { font-size: 17px; }
.assistant .body h2 { font-size: 15px; }
.assistant .body h3 { font-size: 14px; color: var(--fg-dim); }
.assistant .body a { color: var(--accent); text-decoration: none; }
.assistant .body a:hover { text-decoration: underline; }
.assistant .body code {
  font-family: "JetBrainsMono Nerd Font", "JetBrains Mono", "SF Mono", ui-monospace, Menlo, monospace;
  font-size: 12.5px;
  background: var(--code-bg);
  padding: 1.5px 5px; border-radius: 5px;
  border: 1px solid var(--code-border);
}
.assistant .body pre {
  position: relative;
  margin: 8px 0;
  padding: 12px 14px;
  background: rgba(0,0,0,0.32);
  border: 1px solid var(--code-border);
  border-radius: 10px;
  overflow-x: auto;
}
.assistant .body pre code {
  background: transparent; border: none; padding: 0;
  font-size: 12.5px; color: #f5f5f7;
  white-space: pre;
}
.copy-btn {
  position: absolute; top: 8px; right: 8px;
  background: rgba(255,255,255,0.08);
  border: 1px solid rgba(255,255,255,0.12);
  color: rgba(255,255,255,0.78);
  font-size: 10.5px; letter-spacing: 0.04em;
  padding: 3px 8px; border-radius: 999px;
  cursor: pointer;
  opacity: 0; transition: opacity 120ms ease;
}
.assistant .body pre:hover .copy-btn { opacity: 1; }
.copy-btn:hover { background: rgba(255,255,255,0.16); color: #fff; }
.copy-btn.copied { color: #8af0a3; border-color: rgba(138,240,163,0.4); opacity: 1; }
.assistant .body blockquote {
  margin: 6px 0; padding: 2px 12px;
  border-left: 2px solid rgba(255,255,255,0.15); color: var(--fg-dim);
}
.assistant .body table { border-collapse: collapse; margin: 8px 0; }
.assistant .body th, .assistant .body td {
  border: 1px solid var(--code-border); padding: 4px 10px; font-size: 13px;
}
.error { color: #ff9595; font-style: italic; }

.activity { margin: 2px 0 6px; display: flex; flex-direction: column; gap: 4px; }
.tool-chip {
  display: flex; align-items: center; gap: 8px;
  font-size: 12px; color: #c9cdd4;
  background: rgba(255,255,255,0.05);
  border: 1px solid rgba(255,255,255,0.08);
  border-radius: 8px; padding: 4px 10px;
  animation: fadeUp 180ms ease-out;
}
.tool-chip .tool-ico { font-size: 12px; opacity: 0.9; }
.tool-chip .tool-label { font-family: ui-monospace, "JetBrains Mono", Menlo, monospace; font-size: 11.5px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.tool-edit { border-color: rgba(255,200,120,0.30); }
.tool-bash { border-color: rgba(140,180,255,0.30); }
.agent-status {
  display: flex; align-items: center; gap: 9px;
  font-size: 12.5px; color: #9aa0a6; padding: 3px 2px;
}
.agent-status-text { animation: pulse 1.4s ease-in-out infinite; }
.spinner {
  width: 13px; height: 13px; border-radius: 50%;
  border: 2px solid rgba(255,255,255,0.18);
  border-top-color: #8ab4ff;
  display: inline-block;
  animation: spin 0.7s linear infinite;
}
@keyframes spin { to { transform: rotate(360deg); } }
@keyframes pulse { 0%,100% { opacity: 0.55; } 50% { opacity: 1; } }
@keyframes fadeUp { from { opacity: 0; transform: translateY(4px); } to { opacity: 1; transform: none; } }
::-webkit-scrollbar { width: 0; height: 0; }
</style></head>
<body><div id="convo"></div>
<script>
let currentBody = null;

function addUser(text) {
  const t = document.createElement('div');
  t.className = 'turn user';
  t.innerHTML = '<div class="role">You</div><div class="body"></div>';
  t.querySelector('.body').textContent = text;
  document.getElementById('convo').appendChild(t);
  scrollBottom();
}

let currentActivity = null;

function startAssistant() {
  const t = document.createElement('div');
  t.className = 'turn assistant';
  t.innerHTML = '<div class="role">Claude</div><div class="activity"></div><div class="body"></div>';
  document.getElementById('convo').appendChild(t);
  currentBody = t.querySelector('.body');
  currentActivity = t.querySelector('.activity');
  scrollBottom();
}

function agentBusy(label) {
  if (!currentActivity) return;
  let s = currentActivity.querySelector('.agent-status');
  if (!s) {
    s = document.createElement('div');
    s.className = 'agent-status';
    s.innerHTML = '<span class="spinner"></span><span class="agent-status-text"></span>';
    currentActivity.appendChild(s);
  }
  s.querySelector('.agent-status-text').textContent = label || 'Working…';
  scrollBottom();
}

function agentTool(kind, label) {
  if (!currentActivity) return;
  const chip = document.createElement('div');
  chip.className = 'tool-chip tool-' + kind;
  const icons = { bash: '⌘', edit: '✏️', read: '📖', search: '🔎', web: '🌐', task: '◆', tool: '🔧' };
  chip.innerHTML = '<span class="tool-ico"></span><span class="tool-label"></span>';
  chip.querySelector('.tool-ico').textContent = icons[kind] || '🔧';
  chip.querySelector('.tool-label').textContent = label;
  const status = currentActivity.querySelector('.agent-status');
  if (status) currentActivity.insertBefore(chip, status);
  else currentActivity.appendChild(chip);
  scrollBottom();
}

function agentDone() {
  if (!currentActivity) return;
  const s = currentActivity.querySelector('.agent-status');
  if (s) s.remove();
}

function updateAssistant(html) {
  if (!currentBody) return;
  currentBody.innerHTML = html;
  attachCopyButtons(currentBody);
  scrollBottom();
}

function finishAssistant() {
  agentDone();
  if (currentBody) {
    attachCopyButtons(currentBody);
    addSpeakButton(currentBody.closest('.turn'), currentBody);
  }
  currentBody = null;
  currentActivity = null;
}

let speakingTurn = null;

function addSpeakButton(turn, body) {
  if (!turn) return;
  const role = turn.querySelector('.role');
  if (!role || role.querySelector('.speak-btn')) return;
  const btn = document.createElement('button');
  btn.className = 'speak-btn';
  btn.textContent = '🔊 Speak';
  btn.addEventListener('click', () => {
    if (turn === speakingTurn) {
      window.webkit.messageHandlers.tts.postMessage(JSON.stringify({action: 'stop'}));
      resetSpeak();
    } else {
      if (speakingTurn) {
        window.webkit.messageHandlers.tts.postMessage(JSON.stringify({action: 'stop'}));
        resetSpeak();
      }
      window.webkit.messageHandlers.tts.postMessage(JSON.stringify({action: 'speak', text: body.innerText}));
      speakingTurn = turn;
      btn.textContent = '⏹ Stop';
      btn.classList.add('speaking');
    }
  });
  role.appendChild(btn);
}

function resetSpeak() {
  if (speakingTurn) {
    const b = speakingTurn.querySelector('.speak-btn');
    if (b) { b.textContent = '🔊 Speak'; b.classList.remove('speaking'); }
    speakingTurn = null;
  }
}

function ttsStatus(msg) {
  if (speakingTurn) {
    const b = speakingTurn.querySelector('.speak-btn');
    if (b) b.textContent = '⏹ ' + msg;
  }
}

function ttsFinished() { resetSpeak(); }

function attachCopyButtons(root) {
  root.querySelectorAll('pre').forEach(pre => {
    if (pre.querySelector('.copy-btn')) return;
    const btn = document.createElement('button');
    btn.className = 'copy-btn';
    btn.textContent = 'Copy';
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      const code = pre.querySelector('code');
      const text = code ? code.innerText : pre.innerText;
      window.webkit.messageHandlers.copy.postMessage(text);
      btn.textContent = 'Copied';
      btn.classList.add('copied');
      setTimeout(() => { btn.textContent = 'Copy'; btn.classList.remove('copied'); }, 1100);
    });
    pre.appendChild(btn);
  });
}

function clearConvo() {
  document.getElementById('convo').innerHTML = '';
  currentBody = null;
}

function showError(msg) {
  if (currentBody) {
    const e = document.createElement('div');
    e.className = 'error';
    e.textContent = '⚠ ' + msg;
    currentBody.appendChild(e);
  }
}

function scrollBottom() {
  window.scrollTo({ top: document.body.scrollHeight, behavior: 'smooth' });
}
</script></body></html>
"""
