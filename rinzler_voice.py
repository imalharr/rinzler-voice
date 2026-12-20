#!/usr/bin/env python3
"""RINZLER Voice Pill — Smoked-glass GTK4 Layer-Shell overlay for KDE Plasma Wayland."""

import json
import math
import os
import signal
import socket
import subprocess
import sys
import threading

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Gtk4LayerShell", "1.0")
from gi.repository import Gdk, GLib, Gtk, Gtk4LayerShell  # noqa: E402

SOCK_PATH = "/tmp/rinzler_voice.sock"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WORKER_PY = os.environ.get("RINZLER_VOICE_PYTHON", os.path.join(BASE_DIR, ".venv", "bin", "python"))
WORKER_SCRIPT = os.path.join(BASE_DIR, "voice_worker.py")

CSS = """
window.rinzler-overlay {
    background-color: transparent;
}

.pill-shell {
    background-image: linear-gradient(
        180deg,
        rgba(28, 20, 24, 0.46) 0%,
        rgba(9, 9, 13, 0.36) 100%
    );
    border: 1px solid rgba(255, 255, 255, 0.14);
    border-radius: 9999px;
    padding: 5px 15px 4px 12px;
    box-shadow:
        inset 0 1px 0 rgba(255, 255, 255, 0.16),
        inset 0 -1px 0 rgba(255, 30, 56, 0.18),
        0 8px 24px rgba(0, 0, 0, 0.30);
}

.pill-shell.agent-mode {
    background-image: linear-gradient(
        180deg,
        rgba(46, 14, 22, 0.52) 0%,
        rgba(12, 8, 12, 0.40) 100%
    );
    border: 1px solid rgba(255, 42, 68, 0.52);
    box-shadow:
        inset 0 1px 0 rgba(255, 160, 175, 0.22),
        0 0 18px rgba(255, 30, 56, 0.22),
        0 8px 24px rgba(0, 0, 0, 0.34);
}

.pill-status {
    color: rgba(246, 246, 250, 0.88);
    font-family: "JetBrains Mono", "Fira Code", monospace;
    font-size: 9.5px;
    font-weight: 700;
    letter-spacing: 2.0px;
}

.pill-status.agent-mode {
    color: rgba(255, 78, 98, 0.98);
}

.glass-caption {
    background-image: linear-gradient(
        180deg,
        rgba(22, 18, 22, 0.38) 0%,
        rgba(8, 8, 12, 0.30) 100%
    );
    border: 1px solid rgba(255, 255, 255, 0.11);
    border-radius: 14px;
    padding: 4px 13px;
    box-shadow:
        inset 0 1px 0 rgba(255, 255, 255, 0.12),
        0 6px 18px rgba(0, 0, 0, 0.22);
}

.caption-text {
    color: rgba(248, 248, 252, 0.94);
    font-family: "Inter", "Noto Sans", sans-serif;
    font-size: 11px;
    font-weight: 400;
    letter-spacing: 0.1px;
}

.caption-reply {
    color: rgba(255, 232, 236, 0.96);
    font-family: "Inter", "Noto Sans", sans-serif;
    font-size: 11.5px;
    font-weight: 400;
}
"""


class RinzlerVoiceApp(Gtk.Application):
    def __init__(self):
        super().__init__(application_id="dev.rinzler.voice")
        self.win = None
        self.pill_box = None
        self.status_lbl = None
        self.caption_box = None
        self.caption_lbl = None
        self.wave_area = None

        self.state = "idle"  # idle, listening, thinking, reply
        self.mode = "dictate"  # dictate, agent
        self.rms_target = 0.0
        self.rms_smooth = 0.0
        self.silence_frac = 0.0
        self.phase = 0.0
        self.bars = [0.16] * 11
        self.hide_timeout_id = None

        self.worker = None
        self.worker_lock = threading.Lock()

    def do_activate(self):
        if self.win is not None:
            return

        provider = Gtk.CssProvider()
        provider.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(),
            provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

        self.win = Gtk.Window(application=self)
        self.win.add_css_class("rinzler-overlay")
        self.win.set_decorated(False)
        self.win.set_resizable(False)

        Gtk4LayerShell.init_for_window(self.win)
        Gtk4LayerShell.set_namespace(self.win, "rinzler-voice")
        Gtk4LayerShell.set_layer(self.win, Gtk4LayerShell.Layer.OVERLAY)
        Gtk4LayerShell.set_anchor(self.win, Gtk4LayerShell.Edge.BOTTOM, True)
        Gtk4LayerShell.set_margin(self.win, Gtk4LayerShell.Edge.BOTTOM, 10)
        Gtk4LayerShell.set_exclusive_zone(self.win, 0)
        Gtk4LayerShell.set_keyboard_mode(self.win, Gtk4LayerShell.KeyboardMode.NONE)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        root.set_halign(Gtk.Align.CENTER)
        root.set_valign(Gtk.Align.END)

        # Smoked-glass capsule pill
        self.pill_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.pill_box.add_css_class("pill-shell")
        self.pill_box.set_halign(Gtk.Align.CENTER)

        self.wave_area = Gtk.DrawingArea()
        self.wave_area.set_content_width(72)
        self.wave_area.set_content_height(22)
        self.wave_area.set_draw_func(self._draw_wave)
        self.pill_box.append(self.wave_area)

        self.status_lbl = Gtk.Label(label="DICTATE")
        self.status_lbl.add_css_class("pill-status")
        self.pill_box.append(self.status_lbl)

        root.append(self.pill_box)

        # Dynamic floating smoked-glass caption box (hidden until words arrive)
        self.caption_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        self.caption_box.add_css_class("glass-caption")
        self.caption_box.set_halign(Gtk.Align.CENTER)
        self.caption_box.set_visible(False)

        self.caption_lbl = Gtk.Label(label="")
        self.caption_lbl.add_css_class("caption-text")
        self.caption_lbl.set_wrap(True)
        self.caption_lbl.set_max_width_chars(46)
        self.caption_lbl.set_justify(Gtk.Justification.CENTER)
        self.caption_box.append(self.caption_lbl)

        root.append(self.caption_box)

        click = Gtk.GestureClick()
        click.connect("pressed", lambda *_a: self.dismiss())
        root.add_controller(click)

        self.win.set_child(root)
        self.win.set_visible(False)

        GLib.timeout_add(33, self._tick_wave)

        self._start_worker()
        threading.Thread(target=self._socket_loop, daemon=True).start()

    def _draw_wave(self, _area, cr, width, height):
        # 1. Living crimson status dot on the left
        dot_x = 5.0
        dot_y = height / 2.0 - 1.0
        pulse = 0.65 + 0.35 * math.sin(self.phase * 1.4)
        # Soft outer halo
        cr.set_source_rgba(1.0, 0.14, 0.25, 0.22 * pulse)
        cr.arc(dot_x, dot_y, 4.6, 0, math.tau)
        cr.fill()
        # Crisp core dot
        cr.set_source_rgba(1.0, 0.22, 0.34, 0.95)
        cr.arc(dot_x, dot_y, 2.2, 0, math.tau)
        cr.fill()

        # 2. Symmetric 11-bar reactive spectrum
        n = len(self.bars)
        bar_w = 2.4
        gap = 2.6
        start_x = 15.0
        avail_h = height - 6.0

        for i, val in enumerate(self.bars):
            bh = max(3.0, val * avail_h)
            x = start_x + i * (bar_w + gap)
            y = (height - 2.0 - bh) / 2.0
            r = bar_w / 2.0

            # Brighter warm crimson-white tint at high peaks
            hot = max(0.0, (val - 0.6) * 1.6)
            cr.set_source_rgba(1.0, 0.18 + 0.45 * hot, 0.28 + 0.45 * hot, 0.68 + 0.30 * val)
            cr.new_sub_path()
            cr.arc(x + r, y + r, r, math.pi, 0)
            cr.arc(x + r, y + bh - r, r, 0, math.pi)
            cr.close_path()
            cr.fill()

        # 3. Subtle 1.5px silence auto-commit countdown hairline along bottom
        if self.state == "listening" and self.silence_frac > 0.02:
            rem = max(0.0, 1.0 - self.silence_frac)
            line_w = (width - 14.0) * rem
            lx = 14.0 + ((width - 14.0) - line_w) / 2.0
            cr.set_source_rgba(1.0, 0.24, 0.36, 0.72)
            cr.rectangle(lx, height - 2.0, line_w, 1.5)
            cr.fill()

    def _tick_wave(self):
        if not self.win or not self.win.get_visible():
            return True

        self.phase += 0.22
        if self.state == "listening":
            self.rms_smooth = self.rms_smooth * 0.62 + self.rms_target * 0.38
            base = max(0.14, self.rms_smooth)
            weights = [0.35, 0.55, 0.75, 0.90, 0.98, 1.0, 0.98, 0.90, 0.75, 0.55, 0.35]
            self.bars = [
                min(1.0, max(0.14, base * w * (0.76 + 0.28 * math.sin(self.phase + i * 0.72))))
                for i, w in enumerate(weights)
            ]
        elif self.state == "thinking":
            self.bars = [
                0.20 + 0.52 * (0.5 + 0.5 * math.sin(self.phase * 1.35 - i * 0.55))
                for i in range(11)
            ]
        else:
            self.bars = [0.18] * 11

        self.wave_area.queue_draw()
        return True

    def _start_worker(self):
        self.worker = subprocess.Popen(
            [WORKER_PY, WORKER_SCRIPT],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=sys.stderr,
            text=True,
            bufsize=1,
        )
        threading.Thread(target=self._read_worker_events, daemon=True).start()

    def _send_worker(self, obj: dict):
        with self.worker_lock:
            if not self.worker or self.worker.poll() is not None:
                self._start_worker()
            try:
                self.worker.stdin.write(json.dumps(obj) + "\n")
                self.worker.stdin.flush()
            except Exception:
                pass

    def _read_worker_events(self):
        proc = self.worker
        if not proc or not proc.stdout:
            return
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            GLib.idle_add(self._handle_worker_event, ev)

    def _set_mode_style(self, mode: str):
        self.mode = mode
        if mode == "agent":
            self.pill_box.add_css_class("agent-mode")
            self.status_lbl.add_css_class("agent-mode")
        else:
            self.pill_box.remove_css_class("agent-mode")
            self.status_lbl.remove_css_class("agent-mode")

    def _handle_worker_event(self, ev: dict):
        etype = ev.get("event")
        if etype == "level":
            self.rms_target = float(ev.get("rms", 0.0))
            self.silence_frac = float(ev.get("silence", 0.0))
        elif etype == "mode":
            self._set_mode_style(ev.get("mode", "dictate"))
            if ev.get("label"):
                self.status_lbl.set_text(ev["label"])
        elif etype == "partial":
            text = ev.get("text", "").strip()
            if text:
                self._set_caption(text, is_reply=False)
        elif etype == "state":
            st = ev.get("state", "listening")
            lbl = ev.get("label", st.upper())
            if ev.get("mode"):
                self._set_mode_style(ev["mode"])
            self._apply_state(st, lbl)
        elif etype == "reply":
            self._set_mode_style("agent")
            self._apply_state("reply", "RINZLER")
            self._set_caption(ev.get("text", ""), is_reply=True)
            self._schedule_hide(12000)
        elif etype == "hide":
            self._hide_overlay()
        elif etype == "error":
            print(ev.get("message", ""), file=sys.stderr)
        return False

    def _cancel_hide_timer(self):
        if self.hide_timeout_id is not None:
            GLib.source_remove(self.hide_timeout_id)
            self.hide_timeout_id = None

    def _schedule_hide(self, ms: int):
        self._cancel_hide_timer()
        self.hide_timeout_id = GLib.timeout_add(ms, self._on_hide_timeout)

    def _on_hide_timeout(self):
        self.hide_timeout_id = None
        self._hide_overlay()
        return False

    def _set_caption(self, text: str, is_reply: bool = False):
        self.caption_lbl.remove_css_class("caption-text")
        self.caption_lbl.remove_css_class("caption-reply")
        self.caption_lbl.add_css_class("caption-reply" if is_reply else "caption-text")
        display = text if is_reply else f"{text} ▏"
        self.caption_lbl.set_text(display)
        self.caption_box.set_visible(True)

    def _apply_state(self, state: str, label: str):
        self._cancel_hide_timer()
        self.state = state
        self.status_lbl.set_text(label)
        if state == "listening":
            self.rms_target = 0.14
            self.silence_frac = 0.0
            self.caption_box.set_visible(False)
        self.win.set_visible(True)
        self.win.present()

    def _hide_overlay(self):
        self._cancel_hide_timer()
        self.state = "idle"
        self.rms_target = 0.0
        self.silence_frac = 0.0
        self._set_mode_style("dictate")
        if self.caption_box:
            self.caption_box.set_visible(False)
        if self.win:
            self.win.set_visible(False)

    def dismiss(self):
        self._send_worker({"cmd": "cancel"})
        self._hide_overlay()

    def on_toggle(self):
        if self.state == "listening":
            self._send_worker({"cmd": "stop"})
        else:
            self._set_mode_style("dictate")
            self._apply_state("listening", "DICTATE")
            self._send_worker({"cmd": "start"})
        return False

    def on_demo(self, text: str):
        self._set_mode_style("dictate")
        self._apply_state("listening", "DICTATE")
        self.rms_target = 0.72
        self.silence_frac = 0.35
        self._set_caption(text or "making this actually look like smoked glass", is_reply=False)
        return False

    def _socket_loop(self):
        if os.path.exists(SOCK_PATH):
            os.remove(SOCK_PATH)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(SOCK_PATH)
        srv.listen(5)
        while True:
            conn, _ = srv.accept()
            try:
                data = conn.recv(512).decode().strip()
                if data == "toggle":
                    GLib.idle_add(self.on_toggle)
                elif data == "hide":
                    GLib.idle_add(self.dismiss)
                elif data.startswith("demo"):
                    sample = data[4:].strip()
                    GLib.idle_add(self.on_demo, sample)
            finally:
                conn.close()

    def cleanup(self):
        self._send_worker({"cmd": "cancel"})
        if self.worker and self.worker.poll() is None:
            try:
                self.worker.terminate()
            except Exception:
                pass


def main():
    os.environ["GDK_BACKEND"] = "wayland"
    app = RinzlerVoiceApp()

    def _sig(*_args):
        app.cleanup()
        app.quit()

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)
    sys.exit(app.run(None))


if __name__ == "__main__":
    main()
