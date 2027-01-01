"""`paddesk osk`: the on-screen keyboard.

A panel along the bottom of the screen that never takes keyboard focus. The highlighted key is moved with
the arrow keys and pressed with Space; the service collects those (osklink.py) and also types the chosen
keys through its virtual keyboard, so input methods such as fcitx work as usual. Mouse and touch work too.

Layout, navigation and drawing do not need GTK and are tested separately.
"""

import json
import math
import queue
import threading
import time
import urllib.error

SHIFT, CTRL, ALT, SUPER, SPACE = 42, 29, 56, 125, 57
MODS = (SHIFT, CTRL, ALT, SUPER)
REPEATABLE = {14, 103, 105, 106, 108, 57}
UNITS, GAP = 15.0, 0.1          # row width in key widths; gap between keys

# (label, shifted label, key code or action, width)
_C = lambda chars, codes: [(a, b, c, 1) for (a, b), c in zip(chars, codes)]
ROWS = [
    _C(["`~", "1!", "2@", "3#", "4$", "5%", "6^", "7&", "8*", "9(", "0)", "-_", "=+"], [41] + list(range(2, 14)))
    + [("⌫", None, 14, 2)],
    [("Tab", None, 15, 1.5)] + _C([(c, c.upper()) for c in "qwertyuiop"], range(16, 26))
    + _C(["[{", "]}"], (26, 27)) + [("\\", "|", 43, 1.5)],
    [("Esc", None, 1, 1.75)] + _C([(c, c.upper()) for c in "asdfghjkl"], range(30, 39))
    + _C([";:", "'\""], (39, 40)) + [("Enter", None, 28, 2.25)],
    [("Shift", None, SHIFT, 2.25)] + _C([(c, c.upper()) for c in "zxcvbnm"], range(44, 51))
    + _C([",<", ".>", "/?"], (51, 52, 53)) + [("↑", None, 103, 1), ("Del", None, 111, 1.75)],
    [("Ctrl", None, CTRL, 1.25), ("Super", None, SUPER, 1.25), ("Alt", None, ALT, 1.25), ("中/英", None, "ime", 1.25),
     ("空格", None, SPACE, 5.25), ("←", None, 105, 1), ("↓", None, 108, 1), ("→", None, 106, 1), ("收起", None, "hide", 1.75)],
]


class Key:
    __slots__ = ("label", "shifted", "code", "row", "col", "x", "w")

    def __init__(self, spec, row, col, x):
        self.label, self.shifted, self.code, self.w = spec
        self.row, self.col, self.x = row, col, x

    @property
    def special(self):
        return self.shifted is None and self.code != SPACE


def build():
    out = []
    for r, specs in enumerate(ROWS):
        x, row = 0.0, []
        for c, spec in enumerate(specs):
            row.append(Key(spec, r, c, x))
            x += spec[3]
        out.append(row)
    return out


class Board:
    """Highlight position and modifier state."""

    def __init__(self):
        self.rows = build()
        self.mods = {}            # modifier -> "once" | "lock"
        self.move_to(self.rows[2][5])

    def move_to(self, key):
        self.focus = key
        self.column = key.x + key.w / 2   # remembered so up / down keeps to one column

    def move(self, direction):
        row = self.rows[self.focus.row]
        if direction in ("left", "right"):
            self.move_to(row[(self.focus.col + (1 if direction == "right" else -1)) % len(row)])
            return
        row = self.rows[(self.focus.row + (1 if direction == "down" else -1)) % len(self.rows)]
        self.focus = min(row, key=lambda k: max(k.x - self.column, self.column - k.x - k.w, 0))

    def press(self, key):
        """Returns a list of key codes to tap together, "hide", or None for a modifier."""
        if key.code == "hide":
            return "hide"
        if key.code in MODS:          # once, then locked, then off
            state = {None: "once", "once": "lock"}.get(self.mods.pop(key.code, None))
            if state:
                self.mods[key.code] = state
            return None
        if key.code == "ime":
            return [CTRL, SPACE]
        chord = [m for m in (CTRL, ALT, SUPER, SHIFT) if m in self.mods] + [key.code]
        self.mods = {m: s for m, s in self.mods.items() if s == "lock"}
        return chord

    def text(self, key):
        return key.shifted if key.shifted and SHIFT in self.mods else key.label


# ---- geometry and drawing ------------------------------------------------------------------------

BG, EDGE = (0.898, 0.910, 0.929), (0.76, 0.785, 0.825)
FACE, FACE2, LIP = (1, 1, 1), (0.815, 0.838, 0.872), (0.66, 0.69, 0.74)
INK, SOFT, RED = (0.05, 0.06, 0.075), (0.40, 0.43, 0.48), (0.722, 0.212, 0.102)
FONT = "Noto Sans CJK SC, WenQuanYi Micro Hei, Sans"


class Geometry:
    def __init__(self, width, height):
        pad = height * 0.055
        self.unit_h = (height - 2 * pad) / len(ROWS)
        self.unit_w = min((width - 2 * pad) / UNITS, self.unit_h * 1.32)
        self.left = (width - self.unit_w * UNITS) / 2
        self.top = pad

    def rect(self, k):
        g = self.unit_h * GAP
        return (self.left + k.x * self.unit_w + g / 2, self.top + k.row * self.unit_h + g / 2,
                k.w * self.unit_w - g, self.unit_h - g)

    def hit(self, rows, x, y):
        r, u = int((y - self.top) // self.unit_h), (x - self.left) / self.unit_w
        if 0 <= r < len(rows):
            for k in rows[r]:
                if k.x <= u < k.x + k.w:
                    return k
        return None


def _rounded(cr, x, y, w, h, r):
    cr.new_sub_path()
    for cx, cy, a in ((x + w - r, y + r, -90), (x + w - r, y + h - r, 0), (x + r, y + h - r, 90), (x + r, y + r, 180)):
        cr.arc(cx, cy, r, math.radians(a), math.radians(a + 90))
    cr.close_path()


def draw(cr, width, height, board, ring=None, pressed=None):
    """ring: animated highlight rectangle (defaults to the focused key); pressed: key shown pushed down."""
    import gi
    gi.require_version("Pango", "1.0")
    gi.require_version("PangoCairo", "1.0")
    from gi.repository import Pango, PangoCairo
    geo = Geometry(width, height)
    cr.set_source_rgb(*BG)
    cr.paint()
    cr.set_source_rgb(*EDGE)
    cr.rectangle(0, 0, width, 1)
    cr.fill()
    radius = geo.unit_h * 0.15

    def text(s, x, y, w, h, size, color, bold=False):
        lay = PangoCairo.create_layout(cr)
        font = Pango.FontDescription(FONT)
        font.set_weight(Pango.Weight.SEMIBOLD if bold else Pango.Weight.NORMAL)
        font.set_absolute_size(size * Pango.SCALE)
        lay.set_font_description(font)
        lay.set_text(s, -1)
        tw, th = lay.get_pixel_size()
        cr.set_source_rgb(*color)
        cr.move_to(x + (w - tw) / 2, y + (h - th) / 2)
        PangoCairo.show_layout(cr, lay)

    def face(k, x, y, w, h, hot):
        down = geo.unit_h * 0.03 if k is pressed else 0
        state = board.mods.get(k.code)
        if not hot:
            _rounded(cr, x, y + geo.unit_h * 0.03, w, h, radius)
            cr.set_source_rgb(*LIP)
            cr.fill()
        _rounded(cr, x, y + down, w, h, radius)
        cr.set_source_rgb(*(RED if hot else INK if state else FACE2 if k.special else FACE))
        cr.fill()
        ink = (1, 1, 1) if hot or state else INK
        big = geo.unit_h * (0.30 if k.special and len(k.label) > 1 or k.code == SPACE else 0.40)
        text(board.text(k), x, y + down, w, h, big, ink, hot or not k.special)
        if k.shifted and not k.label.isalpha():   # the other symbol, small in the corner
            other = k.label if SHIFT in board.mods else k.shifted
            text(other, x + w * 0.66, y + down + h * 0.04, w * 0.3, h * 0.34, geo.unit_h * 0.2,
                 (1, 0.86, 0.81) if hot else SOFT)
        if state == "lock":   # bar under a locked modifier
            cr.set_source_rgb(1, 1, 1)
            cr.rectangle(x + w * 0.3, y + down + h * 0.82, w * 0.4, max(2, h * 0.045))
            cr.fill()

    for row in board.rows:
        for k in row:
            face(k, *geo.rect(k), hot=False)
    f = board.focus
    x, y, w, h = ring or geo.rect(f)
    grow = geo.unit_h * 0.045
    _rounded(cr, x - grow, y - grow + geo.unit_h * 0.05, w + 2 * grow, h + 2 * grow, radius * 1.25)
    cr.set_source_rgba(0.1, 0.05, 0.03, 0.28)
    cr.fill()
    face(f, x - grow, y - grow, w + 2 * grow, h + 2 * grow, hot=True)


# ---- window --------------------------------------------------------------------------------------

def run(call):
    """call(method, path, body=None, timeout=...) talks to the service. Returns an exit code."""
    try:
        import gi
        gi.require_version("Gtk", "3.0")
        gi.require_version("Gdk", "3.0")
        gi.require_foreign("cairo")
        from gi.repository import Gdk, GLib, Gtk
        try:
            gi.require_version("GtkLayerShell", "0.1")
            from gi.repository import GtkLayerShell
        except (ImportError, ValueError):
            GtkLayerShell = None
    except (ImportError, ValueError):
        return 3
    if not Gtk.init_check(None)[0]:
        return 3
    layered = GtkLayerShell is not None and GtkLayerShell.is_supported()
    if not layered and "Wayland" in type(Gdk.Display.get_default()).__name__:
        return 3   # a plain Wayland window would steal the focus from the text field

    board = Board()
    outbox = queue.Queue()
    state = {"visible": True, "ring": None, "anim": None, "pressed": None}

    win = Gtk.Window(type=Gtk.WindowType.TOPLEVEL if layered else Gtk.WindowType.POPUP)
    win.set_title("PadDesk 虚拟键盘")
    win.set_accept_focus(False)
    area = Gtk.DrawingArea()
    area.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
    win.add(area)
    display = Gdk.Display.get_default()

    def place():
        mon = display.get_primary_monitor() or display.get_monitor(0)
        if mon is None:
            return
        g = mon.get_geometry()
        h = int(min(g.height * 0.42, g.width * 0.30))
        if layered:
            area.set_size_request(-1, h)
            win.resize(1, h)
        else:
            win.set_default_size(g.width, h)
            win.resize(g.width, h)
            win.move(g.x, g.y + g.height - h)

    if layered:
        GtkLayerShell.init_for_window(win)
        GtkLayerShell.set_namespace(win, "paddesk-osk")
        GtkLayerShell.set_layer(win, GtkLayerShell.Layer.OVERLAY)
        for edge in (GtkLayerShell.Edge.LEFT, GtkLayerShell.Edge.RIGHT, GtkLayerShell.Edge.BOTTOM):
            GtkLayerShell.set_anchor(win, edge, True)
        GtkLayerShell.auto_exclusive_zone_enable(win)   # windows shrink, so the text field stays visible

    def geometry():
        return Geometry(area.get_allocated_width(), area.get_allocated_height())

    def slide(old):
        """Moves the highlight from the old rectangle to the focused key in about 90 ms."""
        start = time.monotonic()
        target = geometry().rect(board.focus)
        if state["anim"]:
            GLib.source_remove(state["anim"])

        def frame():
            t = min(1.0, (time.monotonic() - start) / 0.09)
            e = 1 - (1 - t) ** 3
            state["ring"] = None if t >= 1 else tuple(a + (b - a) * e for a, b in zip(old, target))
            area.queue_draw()
            if t >= 1:
                state["anim"] = None
            return t < 1
        state["anim"] = GLib.timeout_add(12, frame)

    def hide():
        state["visible"] = False
        win.hide()

    def show():
        state["visible"] = True
        board.mods.clear()
        place()
        win.show_all()

    def press(key):
        result = board.press(key)
        state["pressed"] = key
        area.queue_draw()

        def release():
            if state["pressed"] is key:
                state["pressed"] = None
                area.queue_draw()
            return False
        GLib.timeout_add(110, release)
        if result == "hide":
            hide()
            outbox.put(("/api/osk/state", {"visible": False}))
        elif result:
            outbox.put(("/api/osk/key", {"keys": result}))

    def on_event(name):
        if name == "show":
            show()
        elif name == "hide":
            hide()
        elif not state["visible"]:
            pass
        elif name == "select":
            press(board.focus)
        elif name == "repeat":
            if board.focus.code in REPEATABLE:
                press(board.focus)
        else:
            old = state["ring"] or geometry().rect(board.focus)
            board.move(name)
            slide(old)
        return False

    def on_draw(_, cr):
        draw(cr, area.get_allocated_width(), area.get_allocated_height(), board, state["ring"], state["pressed"])

    def on_click(_, ev):
        if ev.type == Gdk.EventType.BUTTON_PRESS and ev.button == 1:
            k = geometry().hit(board.rows, ev.x, ev.y)
            if k:
                board.move_to(k)
                press(k)
        return True

    def sender():
        while True:
            path, body = outbox.get()
            try:
                call("POST", path, body)
            except (urllib.error.URLError, OSError, ValueError):
                pass

    def poller():
        after = -1
        while True:
            try:
                d = call("GET", "/api/osk/wait?after=%d&visible=%d&timeout=5" % (after, state["visible"]), timeout=15)
            except (urllib.error.URLError, OSError, json.JSONDecodeError):
                after = -1
                time.sleep(0.5)
                continue
            after = d["seq"]
            for name in d["events"]:
                GLib.idle_add(on_event, name)

    area.connect("draw", on_draw)
    area.connect("button-press-event", on_click)
    win.connect("destroy", Gtk.main_quit)
    show()
    for f in (sender, poller):
        threading.Thread(target=f, daemon=True).start()
    Gtk.main()
    return 0
