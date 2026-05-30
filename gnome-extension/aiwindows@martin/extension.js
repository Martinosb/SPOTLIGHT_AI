// AI Spotlight Windows — exposes window list + activation over D-Bus.
//
// On Wayland a normal application cannot enumerate or focus other apps'
// windows; only code running inside the compositor (GNOME Shell) can.
// This extension exports a small D-Bus interface on the shell's session-bus
// connection (well-known name org.gnome.Shell), which the Python launcher
// calls to list windows (most-recently-used first, with real desktop app
// ids so icons match) and to activate one.

import Gio from 'gi://Gio';
import Shell from 'gi://Shell';
import Meta from 'gi://Meta';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const OBJECT_PATH = '/dev/martin/AiSpotlight/Windows';
const IFACE = `
<node>
  <interface name="dev.martin.AiSpotlight.Windows">
    <method name="List">
      <arg type="s" direction="out" name="json"/>
    </method>
    <method name="Activate">
      <arg type="t" direction="in" name="id"/>
    </method>
  </interface>
</node>`;

// Windows belonging to Spotlight itself should never appear in its own list.
function isOwnWindow(w) {
    if (w.get_gtk_application_id() === 'dev.martin.AiSpotlight')
        return true;
    const cls = (w.get_wm_class() || '').toLowerCase();
    return cls.includes('aispotlight') || cls.includes('ai_spotlight');
}

function metaWindows() {
    return global.get_window_actors()
        .map(a => a.meta_window)
        .filter(w => w
            && w.get_window_type() === Meta.WindowType.NORMAL
            && !w.is_skip_taskbar()
            && !isOwnWindow(w));
}

export default class AiWindowsExtension extends Extension {
    enable() {
        this._dbus = Gio.DBusExportedObject.wrapJSObject(IFACE, this);
        this._dbus.export(Gio.DBus.session, OBJECT_PATH);
    }

    disable() {
        if (this._dbus) {
            this._dbus.unexport();
            this._dbus = null;
        }
    }

    List() {
        const tracker = Shell.WindowTracker.get_default();
        const out = [];
        for (const w of metaWindows()) {
            const app = tracker.get_window_app(w);
            const ws = w.get_workspace();
            out.push({
                id: String(w.get_id()),
                title: w.get_title() || '',
                wm_class: w.get_wm_class() || '',
                app_id: app ? app.get_id() || '' : '',
                app_name: app ? app.get_name() || '' : (w.get_wm_class() || ''),
                ws: ws ? ws.index() : -1,
                focus: w.has_focus(),
                user_time: w.get_user_time(),
            });
        }
        // Most-recently-used first (last interaction time, descending).
        out.sort((a, b) => b.user_time - a.user_time);
        return JSON.stringify(out);
    }

    Activate(id) {
        const target = String(id);
        const w = metaWindows().find(w => String(w.get_id()) === target);
        if (!w)
            return;
        const now = global.get_current_time();
        const ws = w.get_workspace();
        if (ws)
            ws.activate(now);
        w.activate(now);
    }
}
