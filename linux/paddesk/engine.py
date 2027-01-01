"""Hold/release state, media-key repeat, sequence playback, d-pad stepping and stick motion.

A faithful port of Engine.cs. Output tokens: "M:L" / "M:R" / "M:M" mouse buttons, "K:<code>" keys.
"""

import math
from collections import deque

from . import keys


class OutputEvent:
    __slots__ = ("token", "down")

    def __init__(self, token, down):
        self.token, self.down = token, down

    def __repr__(self):
        return "%s %s" % (self.token, "down" if self.down else "up")


class FrameResult:
    def __init__(self):
        self.dx = self.dy = 0
        self.events = []
        self.actions = []   # one-shot actions started by a press, e.g. ("cec", "on")
        self.stick_x = self.stick_y = 0.0
        self.fine_x = self.fine_y = 0.0


def _priority(token):
    if not token.startswith("K:"):
        return 2
    return 0 if keys.is_modifier(int(token[2:])) else 1


def _stick(s, p, ax, ay, cx, cy, sx, sy):
    def axis(code, center, sign):
        v = s.axes.get(code)
        if v is None:
            return 0.0
        delta = v - center
        span = (1 - center) if delta >= 0 else (1 + center)
        return max(-1.0, min(1.0, delta / max(1e-6, span))) * sign
    x, y = axis(ax, cx, sx), axis(ay, cy, sy)
    mag = math.hypot(x, y)
    if mag <= p.deadzone:
        return 0.0, 0.0
    amount = ((min(1.0, mag) - p.deadzone) / (1 - p.deadzone)) ** p.curve
    return x / mag * amount, y / mag * amount


def stick(s, p):
    """The fast stick (left by default), each axis in -1..1 after deadzone and curve."""
    return _stick(s, p, p.stick_x, p.stick_y, p.center_x, p.center_y, p.sign_x, p.sign_y)


def fine_stick(s, p):
    """The slow, precise stick (right by default); same deadzone and curve as the fast one."""
    return _stick(s, p, p.fine_x, p.fine_y, p.fine_center_x, p.fine_center_y, p.fine_sign_x, p.fine_sign_y)


class InputEngine:
    def __init__(self):
        self.held = set()
        self.armed = False
        self.device = ""
        self.last_time = 0.0
        self.residual_x = self.residual_y = 0.0
        self.next_x = self.next_y = 0.0
        self.old_x = self.old_y = 0
        self.pending = deque()
        self.step = None
        self.step_down = False
        self.was_active = set()
        self.repeat_next = {}
        self.repeat_gap = set()

    @property
    def sequence_pending(self):
        return self.step_down or bool(self.pending)

    def _change(self, desired, result):
        for t in sorted(self.held - desired, key=lambda t: (-_priority(t), t)):
            result.events.append(OutputEvent(t, False))
        for t in sorted(desired - self.held, key=lambda t: (_priority(t), t)):
            result.events.append(OutputEvent(t, True))
        self.held = desired

    def _disarm(self):
        self.armed = False
        self.old_x = self.old_y = 0
        self.next_x = self.next_y = 0.0
        self.residual_x = self.residual_y = 0.0
        self.pending.clear()
        self.step = None
        self.step_down = False
        self.was_active = set()
        self.repeat_next.clear()
        self.repeat_gap.clear()

    def _step(self, direction, axis, now, p):
        prev, nxt = (self.old_x, self.next_x) if axis == "x" else (self.old_y, self.next_y)
        out = 0
        if direction == 0:
            prev, nxt = 0, 0.0
        elif prev != direction:
            prev, nxt, out = direction, now + p.repeat_delay_ms / 1000.0, direction
        elif p.repeat_enabled and now >= nxt:
            nxt, out = now + p.repeat_interval_ms / 1000.0, direction
        if axis == "x":
            self.old_x, self.next_x = prev, nxt
        else:
            self.old_y, self.next_y = prev, nxt
        return out

    def tick(self, s, now, p, enabled, partial=False):
        """partial=True evaluates an in-between state (each evdev report): buttons are mirrored exactly,
        but time-based work (stick motion, repeats, sequence steps) waits for the next full frame."""
        result = FrameResult()
        desired = set()
        fresh = not partial and now > self.last_time
        dt = 0.0 if partial else max(0.0, min(0.05, now - self.last_time))
        if not partial:
            self.last_time = now
        if self.device != s.device_id:
            self._disarm()
            self.device = s.device_id
            self._change(desired, result)
        if not enabled or not s.connected or p is None:
            self._disarm()
            self._change(desired, result)
            return result
        sx, sy = stick(s, p) if p.stick_enabled else (0.0, 0.0)
        fx, fy = fine_stick(s, p) if p.fine_enabled else (0.0, 0.0)
        result.stick_x, result.stick_y = sx, sy
        result.fine_x, result.fine_y = fx, fy
        moving = sx != 0 or sy != 0 or fx != 0 or fy != 0
        taken = p.stick_axes()
        if not self.armed:
            if not s.keys and all(not m.input.active(s) for m in p.mappings if m.target != "none" and not (m.input.kind == "axis" and m.input.code in taken)) and not moving:
                self.armed = True
            return result
        x = y = 0
        now_active = set()
        for m in p.mappings:
            if not m.input.active(s):
                continue
            if m.input.kind == "axis" and m.input.code in taken:
                continue
            t = m.target
            if t in ("up", "down", "left", "right"):
                x += (t == "right") - (t == "left")
                y += (t == "down") - (t == "up")
                continue
            if t == "mouse_left":
                desired.add("M:L")
            elif t == "mouse_right":
                desired.add("M:R")
            elif t == "mouse_middle":
                desired.add("M:M")
            elif t == "keyboard":
                desired.update("K:%d" % k for k in m.keys)
            elif t == "media" and len(m.keys) == 1:
                sid, token = m.input.id, "K:%d" % m.keys[0]
                now_active.add(sid)
                if not p.repeat_enabled or m.keys[0] not in keys.REPEATING:
                    desired.add(token)
                elif sid not in self.repeat_next:
                    self.repeat_next[sid] = now + p.repeat_delay_ms / 1000.0
                    desired.add(token)
                elif sid in self.repeat_gap:
                    if fresh:
                        self.repeat_gap.discard(sid)
                        desired.add(token)
                elif fresh and now >= self.repeat_next[sid]:
                    self.repeat_next[sid] = now + p.repeat_interval_ms / 1000.0
                    self.repeat_gap.add(sid)
                else:
                    desired.add(token)
            elif t == "cec" and m.cec_action:
                sid = m.input.id
                now_active.add(sid)
                if sid not in self.was_active:
                    result.actions.append(("cec", m.cec_action))
            elif t == "sequence" and m.steps:
                sid = m.input.id
                now_active.add(sid)
                if sid not in self.was_active:
                    self.pending.extend(m.steps)
        for sid in [k for k in self.repeat_next if k not in now_active]:
            del self.repeat_next[sid]
            self.repeat_gap.discard(sid)
        self.was_active = now_active
        if fresh:
            if self.step_down:
                self.step_down = False
            elif self.pending:
                self.step = self.pending.popleft()
                self.step_down = True
        if self.step_down:
            desired.update("K:%d" % k for k in self.step)
        result.dx = self._step((x > 0) - (x < 0), "x", now, p) * p.h_step
        result.dy = self._step((y > 0) - (y < 0), "y", now, p) * p.v_step
        if not partial:
            if not moving:
                self.residual_x = self.residual_y = 0.0
            else:
                self.residual_x += (sx * p.speed + fx * p.fine_speed) * dt
                self.residual_y += (sy * p.speed + fy * p.fine_speed) * dt
                ix, iy = int(self.residual_x), int(self.residual_y)
                self.residual_x -= ix
                self.residual_y -= iy
                result.dx += ix
                result.dy += iy
        self._change(desired, result)
        return result


class TriggerChord:
    """Detects ZL + ZR (L2 + R2) pressed together, which toggles the on-screen keyboard.

    Sits in front of the engine. With outputs mapped on either trigger, a press is held back for WINDOW
    seconds so the chord does not also send them, and only a press within that window counts as
    "together" (holding one while using the other keeps working). Without outputs any overlap counts."""

    WINDOW = 0.08
    SIDES = ((keys.BTN["TL2"], (keys.ABS["Z"], keys.ABS["BRAKE"])),
             (keys.BTN["TR2"], (keys.ABS["RZ"], keys.ABS["GAS"])))

    def __init__(self):
        self.reset()

    def reset(self):
        self.ready = False            # both triggers must be seen released first
        self.fired = False            # chord done: swallow both until both are released
        self.since = [None, None]     # when a held-back press started
        self.down = [False, False]
        self.others = set()

    @staticmethod
    def _analog(p, axes):
        """Trigger-like axes: resting at the low end. On some pads the same codes are the right stick."""
        taken = p.stick_axes()
        return [m for m in p.mappings if m.input.kind == "axis" and m.input.code in axes and m.input.code not in taken
                and m.input.direction > 0 and m.input.rest < -0.7]

    def filter(self, s, now, p):
        """Returns (snapshot for the engine, True when the chord was just pressed)."""
        analog = [self._analog(p, axes) for _, axes in self.SIDES]
        down = [key in s.keys or any(m.input.active(s) for m in analog[i]) for i, (key, _) in enumerate(self.SIDES)]
        own = {"key:%d" % key for key, _ in self.SIDES} | {m.input.id for ms in analog for m in ms}
        mapped = any(m.target != "none" and m.input.id in own for m in p.mappings)
        others = {"key:%d" % k for k in s.keys} | {m.input.id for m in p.mappings if m.target != "none" and m.input.active(s)}
        others -= own
        interrupted, self.others = bool(others - self.others), others
        was, self.down = self.down, down
        if not self.ready or self.fired:
            if not any(down):
                self.ready, self.fired = True, False
            return (self._mask(s, analog, (True, True)) if self.fired else s), False
        tapped = [False, False]
        for i in (0, 1):
            if down[i] and not was[i]:
                self.since[i] = now
        if all(down) and (not mapped or None not in self.since):
            self.fired, self.since = True, [None, None]
            return self._mask(s, analog, (True, True)), True
        for i in (0, 1):
            if self.since[i] is None:
                continue
            if not down[i]:           # released within the window: still deliver the tap
                self.since[i], tapped[i] = None, True
            elif not mapped or interrupted or now - self.since[i] >= self.WINDOW or down[1 - i]:
                self.since[i] = None
        out = self._mask(s, analog, [t is not None for t in self.since])
        if mapped and any(tapped):
            out = out.clone()
            for i in (0, 1):
                if tapped[i]:
                    out.keys.add(self.SIDES[i][0])
                    out.axes.update((m.input.code, 1.0) for m in analog[i])
        return out, False

    def _mask(self, s, analog, hide):
        if not any(hide):
            return s
        s = s.clone()
        for i in (0, 1):
            if hide[i]:
                s.keys.discard(self.SIDES[i][0])
                s.axes.update((m.input.code, m.input.rest) for m in analog[i] if m.input.code in s.axes)
        return s


class CaptureDetector:
    """Finds the first gamepad input pressed after everything was released (按键定位 / learning)."""

    def __init__(self, initial, ignore=()):
        self.baseline = initial.clone()
        self.ready = False
        self.ignore = set(ignore)

    def poll(self, s):
        if not s.connected:
            return None
        from .model import Source
        b = self.baseline.axes
        if not self.ready:
            if not s.keys and all(c in self.ignore or c not in b or abs(v - b[c]) < 0.18 for c, v in s.axes.items()):
                self.ready = True
            return None
        if s.keys:
            return Source("key", min(s.keys))
        best, code = 0.43, None
        for c, v in s.axes.items():
            if c in self.ignore or c not in b:
                continue
            change = abs(v - b[c])
            if change > best:
                best, code = change, c
        if code is None:
            return None
        return Source("axis", code, 1 if s.axes[code] > b[code] else -1, b[code], max(0.21, best * 0.5))
