import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from paddesk import keys  # noqa: E402
from paddesk.osk import ALT, CTRL, SHIFT, UNITS, Board, Geometry, Motion  # noqa: E402


class BoardTests(unittest.TestCase):
    def setUp(self):
        self.b = Board()

    def key(self, label):
        return next(k for r in self.b.rows for k in r if k.label == label)

    def test_layout(self):
        for row in self.b.rows:
            self.assertAlmostEqual(sum(k.w for k in row), UNITS)
            for k in row:
                if k.code in keys.NAMES_BY_CODE and len(k.label) == 1 and k.label.isalnum():
                    self.assertEqual(keys.name(k.code).lower(), k.label)

    def test_every_key_reachable_and_up_down_returns(self):
        seen, todo = set(), [self.b.focus]
        while todo:
            k = todo.pop()
            if k in seen:
                continue
            seen.add(k)
            for d in ("up", "down", "left", "right"):
                self.b.move_to(k)
                self.b.move(d)
                todo.append(self.b.focus)
        self.assertEqual(len(seen), sum(len(r) for r in self.b.rows))
        for start in seen:
            self.b.move_to(start)
            self.b.move("down")
            self.b.move("up")
            self.assertIs(self.b.focus, start)

    def test_modifiers(self):
        b, a = self.b, self.key("a")
        self.assertIsNone(b.press(self.key("Shift")))
        self.assertEqual(b.text(a), "A")
        self.assertEqual(b.press(a), [SHIFT, 30])
        self.assertEqual(b.press(a), [30])
        for _ in range(2):
            b.press(self.key("Ctrl"))
        b.press(self.key("Alt"))
        self.assertEqual(b.press(a), [CTRL, ALT, 30])
        self.assertEqual(b.press(a), [CTRL, 30])
        b.press(self.key("Ctrl"))
        self.assertEqual(b.press(a), [30])
        self.assertEqual(b.press(self.key("收起")), "hide")

    def test_hit(self):
        for w, h in ((1920, 453), (800, 200)):
            g = Geometry(w, h)
            for k in (k for r in self.b.rows for k in r):
                x, y, kw, kh = g.rect(k)
                self.assertTrue(0 <= x and x + kw <= w and 0 <= y and y + kh <= h)
                self.assertIs(g.hit(self.b.rows, x + kw / 2, y + kh / 2), k)
            self.assertIsNone(g.hit(self.b.rows, 0, 0))

    def test_held_motion_is_continuous(self):
        m, x, seen = Motion(), 0.0, []
        for step in range(8):                       # one key of 100 px every 75 ms
            m.go((x, 0, 90, 70), (100.0 * (step + 1), 0, 90, 70), step * 0.075)
            for i in range(1, 6):                   # five 15 ms frames until the next step
                r = m.at(step * 0.075 + i * 0.015)
                x = r[0] if r else 100.0 * (step + 1)
                seen.append(x)
        moves = [b - a for a, b in zip(seen[10:], seen[11:])]
        self.assertGreater(min(moves), 10)          # never stands still between steps
        self.assertLess(max(moves), 30)
        self.assertIsNone(m.at(5))


if __name__ == "__main__":
    unittest.main()
