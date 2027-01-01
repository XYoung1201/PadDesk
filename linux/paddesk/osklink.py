"""Service side of the on-screen keyboard (osk.py): while it is shown, arrows and Space steer it.

Arrow keys and Space are taken from every source, so they move the highlighted key instead of reaching
the application behind the keyboard:
- gamepad and remote mappings that send an arrow key or Space, and the d-pad whatever it is mapped to;
- real keyboards and remotes, which are grabbed meanwhile; all their other keys are passed on.
"""

import threading

from . import keys
from .model import STEP_TARGETS, dpad_direction

NAV_KEYS = {103: "up", 108: "down", 105: "left", 106: "right", 57: "select"}
REPEAT_DELAY, REPEAT_INTERVAL = 0.28, 0.075
ALIVE = 4.0   # seconds without a poll after which the keyboard counts as gone


class OskLink:
    def __init__(self, clock):
        self.clock = clock
        self.cond = threading.Condition()
        self.seq = 0
        self.events = []
        self.waiting = 0
        self.seen = -1e9
        self.visible = False
        self.held = {"pad": set(), "remote": set(), "keys": set()}
        self.down = set()
        self.next_repeat = {}
        self.swallowed = {"pad": set(), "remote": set()}   # inputs hidden from the engine until released
        self.grabs = {}   # device path -> {"nav": keys used here, "sent": keys passed on}

    # ---- connection with the keyboard process ---------------------------------------------------

    def connected(self):
        return self.waiting > 0 or self.clock() - self.seen < ALIVE

    def showing(self):
        return self.visible and self.connected()

    def push(self, event):
        with self.cond:
            self.seq += 1
            self.events = (self.events + [(self.seq, event)])[-64:]
            self.cond.notify_all()

    def toggle(self):
        """Shows / hides a running keyboard; False when none is running."""
        if not self.connected():
            return False
        self.visible = not self.visible
        self.push("show" if self.visible else "hide")
        return True

    def wait(self, after, visible, timeout, stopping):
        """Long poll of the keyboard process. after < 0: first call, which reports its visibility."""
        with self.cond:
            self.waiting += 1
            try:
                if after < 0 or after > self.seq:
                    after, self.visible = self.seq, visible
                self.cond.wait_for(lambda: self.seq > after or stopping(), timeout)
                return {"seq": self.seq, "events": [e for q, e in self.events if q > after]}
            finally:
                self.waiting -= 1
                self.seen = self.clock()

    # ---- steering -------------------------------------------------------------------------------

    def step(self, now, active):
        """Emits an event for each newly held direction / select, then repeats while it stays held."""
        down = set().union(*self.held.values())
        for a in sorted(down - self.down):
            self.next_repeat[a] = now + REPEAT_DELAY
            if active:
                self.push(a)
        for a in down & self.down:
            if now >= self.next_repeat.get(a, now):
                self.next_repeat[a] = now + REPEAT_INTERVAL
                if active:
                    self.push("repeat" if a == "select" else a)
        self.down = down

    @staticmethod
    def _action(m, confirm):
        d = dpad_direction(m.input)
        if d:
            return d
        if m.target in STEP_TARGETS:
            return m.target
        if m.target == "keyboard" and len(m.keys) == 1 and m.keys[0] in NAV_KEYS:
            return NAV_KEYS[m.keys[0]]
        return "select" if confirm is not None and m.input.kind == "key" and m.input.code == confirm else None

    def take(self, scope, s, p, active):
        """Returns the snapshot without the inputs that steer the keyboard. They stay hidden until released,
        so closing the keyboard with Space does not type a space afterwards."""
        held, hidden = set(), set()
        out = s
        if p is not None and s.connected:
            confirm = None
            if scope == "pad" and not any(m.target == "keyboard" and m.keys == [57] for m in p.mappings):
                confirm = keys.BTN["EAST" if p.visual_layout == "nintendo" else "SOUTH"]   # no Space: use "A"
            taken = p.stick_axes()
            for m in p.mappings:
                i = m.input
                if not i.active(s) or (i.kind == "axis" and i.code in taken):
                    continue
                act = self._action(m, confirm)
                if act:
                    held.add(act)
                if (act and active) or i.id in self.swallowed[scope]:
                    hidden.add(i.id)
                    if out is s:
                        out = s.clone()
                    if i.kind == "axis":
                        out.axes[i.code] = i.rest
                    elif i.kind == "remote":
                        out.remote.discard(i.id)
                    else:
                        out.keys.discard(i.code)
        self.held[scope] = held
        self.swallowed[scope] = hidden
        return out

    # ---- real keyboards and remotes -------------------------------------------------------------

    def sync_grabs(self, devices, active):
        """Grabs / releases key devices, only while none of their keys is held (no stuck keys)."""
        for t in devices:
            g = self.grabs.get(t.path)
            if g is None:
                if active and not t.keys and not t.grabbed and not getattr(t, "moves", False) \
                        and NAV_KEYS.keys() & set(t.key_codes) and t.set_grab(True):
                    self.grabs[t.path] = {"nav": set(), "sent": set()}
            elif not active and not t.keys:
                t.set_grab(False)
                del self.grabs[t.path]
        for path in set(self.grabs) - {t.path for t in devices}:   # unplugged
            del self.grabs[path]
        self._hold_keys()

    def key(self, t, code, value, active):
        """One key event of a device. Returns the key to pass on as (code, down), or None."""
        g = self.grabs.get(t.path)
        if g is None or value not in (0, 1):
            return None
        out = None
        if value:
            if active and code in NAV_KEYS:
                g["nav"].add(code)
            else:
                g["sent"].add(code)
                out = (code, True)
        else:
            if code in g["sent"]:
                out = (code, False)
            g["nav"].discard(code)
            g["sent"].discard(code)
        self._hold_keys()
        return out

    def nav_keys(self, t):
        g = self.grabs.get(t.path)
        return g["nav"] if g else ()

    def _hold_keys(self):
        self.held["keys"] = {NAV_KEYS[c] for g in self.grabs.values() for c in g["nav"]}
