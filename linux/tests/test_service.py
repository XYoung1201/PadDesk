import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from collections import namedtuple

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from paddesk import server  # noqa: E402
from paddesk.model import Snapshot, Store  # noqa: E402
from paddesk.output import RecordingOutput  # noqa: E402
from paddesk.service import Service  # noqa: E402

Ev = namedtuple("Ev", "type code value")
A, B, ZL, ZR = 0x130, 0x131, 0x138, 0x139


class FakeTracked:
    def __init__(self, kind, id_, name, key_codes=(), axes=None, path=None):
        self.kind, self.id, self.name, self.path = kind, id_, name, path or "/dev/input/" + id_
        self.key_codes = list(key_codes)
        self.axes = dict(axes or {})
        self.ranges = {c: (-32768, 32767) for c in self.axes}
        self.keys = set()
        self.grabbed = False

    def snapshot(self):
        return Snapshot(True, self.id, self.name, self.keys, self.axes)

    def resync(self):
        pass

    def set_grab(self, on):
        self.grabbed = on
        return True


class FakeManager:
    def __init__(self, *devs):
        self.devices = {d.path: d for d in devs}

    def gamepads(self):
        return [d for d in self.devices.values() if d.kind == "gamepad"]

    def key_devices(self):
        return [d for d in self.devices.values() if d.kind == "keys"]

    def drop(self, path):
        self.devices.pop(path, None)

    def close(self):
        pass


class Clock:
    t = 100.0

    def __call__(self):
        return self.t


def press(svc, dev, code, down=True):
    svc.handle(dev, [Ev(1, code, 1 if down else 0), Ev(0, 0, 0)])


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.pad = FakeTracked("gamepad", "pad1", "Test Pad", [A, B, 0x220, 0x221], {0: 0.0, 1: 0.0, 2: -1.0})
        self.remote = FakeTracked("keys", "ir1", "IR Receiver", [28, 115])
        self.kbd = FakeTracked("keys", "kbd", "Keyboard", [29, 56, 88])
        self.out = RecordingOutput()
        self.clock = Clock()
        self.svc = Service(Store(self.dir.name), FakeManager(self.pad, self.remote, self.kbd), self.out, self.clock)

    def tearDown(self):
        self.dir.cleanup()

    def tick(self, n=1):
        for _ in range(n):
            self.clock.t += 0.01
            self.svc.frame()

    def set_pad_output(self, code, target, keys_=()):
        d = self.svc.get_profile("pad")
        for m in d["profile"]["mappings"]:
            if m["input"] == {"kind": "key", "code": code}:
                m["target"], m["keys"] = target, list(keys_)
        return self.svc.save_profile("pad", d["profile"], d["rev"])

    def test_default_profile_dpad_and_mapping(self):
        d = self.svc.get_profile("pad")["profile"]
        dpad_up = [m for m in d["mappings"] if m["input"]["code"] == 0x220][0]
        self.assertEqual((dpad_up["target"], dpad_up["locked"]), ("up", True))
        self.set_pad_output(A, "keyboard", [30])
        self.tick()
        press(self.svc, self.pad, A)
        press(self.svc, self.pad, A, False)
        self.assertEqual(self.out.log[-2:], [("K:30", True), ("K:30", False)])
        self.assertTrue(os.path.exists(self.svc.store.profile_path("pad1")))

    def test_dpad_direction_mode(self):
        def switch(mode):
            d = self.svc.get_profile("pad")
            d["profile"]["dpad_mode"] = mode
            return self.svc.save_profile("pad", d["profile"], d["rev"])["profile"]

        def dpad(prof, code):
            return [m for m in prof["mappings"] if m["input"]["code"] == code][0]

        self.assertEqual(self.svc.get_profile("pad")["profile"]["dpad_mode"], "mouse")
        prof = switch("direction")
        self.assertEqual((dpad(prof, 0x220)["target"], dpad(prof, 0x220)["keys"], dpad(prof, 0x220)["locked"]), ("keyboard", [103], False))
        self.assertEqual(dpad(prof, 0x221)["keys"], [108])
        self.assertEqual(dpad(prof, A)["target"], "none")
        self.tick()
        press(self.svc, self.pad, 0x220)
        self.tick()
        press(self.svc, self.pad, 0x220, False)
        self.tick()
        self.assertIn(("K:103", True), self.out.log)
        self.assertEqual(self.out.log[-1], ("K:103", False))
        # remap "down" in direction mode, go back to mouse, then return: the custom key is restored
        self.set_pad_output(0x221, "keyboard", [17])
        prof = switch("mouse")
        self.assertEqual((dpad(prof, 0x220)["target"], dpad(prof, 0x220)["locked"]), ("up", True))
        self.assertEqual(dpad(prof, 0x221)["target"], "down")
        prof = switch("direction")
        self.assertEqual(dpad(prof, 0x221)["keys"], [17])
        self.assertEqual(dpad(prof, 0x220)["keys"], [103])
        # survives a restart (profile reloaded from disk)
        svc2 = Service(Store(self.dir.name), FakeManager(self.pad), RecordingOutput(), self.clock)
        prof = svc2.get_profile("pad")["profile"]
        self.assertEqual((prof["dpad_mode"], dpad(prof, 0x221)["keys"]), ("direction", [17]))
        with self.assertRaises(ValueError):
            d = self.svc.get_profile("pad")
            d["profile"]["dpad_mode"] = "bogus"
            self.svc.save_profile("pad", d["profile"], d["rev"])

    def test_pause_hotkey_and_release(self):
        self.set_pad_output(A, "mouse_left")
        self.tick()
        press(self.svc, self.pad, A)
        self.assertEqual(self.out.log[-1], ("M:L", True))
        press(self.svc, self.kbd, 29)
        press(self.svc, self.kbd, 56)
        press(self.svc, self.kbd, 88)
        self.assertTrue(self.svc.paused)
        self.assertNotIn("M:L", self.out.owned)
        self.assertEqual(self.svc.status_text(), "已暂停")

    def test_learn_pad_and_remote(self):
        self.svc.start_learn("pad")
        self.assertEqual(self.svc.status_text(), "校准 / 编辑中")
        self.tick()
        press(self.svc, self.pad, B)
        self.assertEqual(self.svc.learn_result, {"scope": "pad", "id": "key:%d" % B})
        self.assertTrue(self.svc.profile_for(self.pad).find("key:%d" % B).confirmed)
        self.svc.start_learn("remote")
        press(self.svc, self.remote, 115)
        rid = "remote:ir1:115"
        self.assertEqual(self.svc.learn_result["id"], rid)
        d = self.svc.get_profile("remote")
        d["profile"]["mappings"][0].update(target="sequence", sequence_mode="hog", sequence_text="*JF")
        saved = self.svc.save_profile("remote", d["profile"], d["rev"])
        self.assertEqual(saved["profile"]["mappings"][0]["steps"], [[29], [36], [33]])
        press(self.svc, self.remote, 115, False)
        self.tick()
        press(self.svc, self.remote, 115)
        self.tick(8)
        downs = [t for t, d_ in self.out.log if d_]
        self.assertEqual(downs, ["K:29", "K:36", "K:33"])

    def test_nintendo_layout_names_and_locate(self):
        d = self.svc.get_profile("pad")
        d["profile"]["visual_layout"] = "nintendo"
        d = self.svc.save_profile("pad", d["profile"], d["rev"])
        names = {m["id"]: m["display"] for m in d["profile"]["mappings"]}
        self.assertEqual((names["key:%d" % A], names["key:%d" % B]), ("B", "A"))
        self.svc.start_learn("pad")
        self.tick()
        press(self.svc, self.pad, B)  # the east button, printed "A" on Nintendo pads
        self.assertEqual(self.svc.message, "已识别：A")

    def test_play_pause_goes_to_session_agent(self):
        self.set_pad_output(A, "media", [164])
        self.tick()
        press(self.svc, self.pad, A)
        press(self.svc, self.pad, A, False)
        self.assertEqual(self.out.log[-2:], [("K:164", True), ("K:164", False)])  # no agent: plain key
        first = self.svc.media_wait(-1, timeout=0)
        self.assertEqual(first["events"], [])
        self.assertTrue(self.svc.agent_connected())
        n = len(self.out.log)
        press(self.svc, self.pad, A)
        press(self.svc, self.pad, A, False)
        self.assertEqual(self.out.log[n:], [])  # handed to the agent instead of the desktop
        got = self.svc.media_wait(first["seq"], timeout=0)
        self.assertEqual([(e["code"], e["action"]) for e in got["events"]], [(164, "play-pause")])
        self.svc.media_fallback(164)  # agent found no player
        self.assertEqual(self.out.log[n:], [("K:164", True), ("K:164", False)])
        self.clock.t += 60
        self.assertFalse(self.svc.agent_connected())

    def osk_events(self, after=0):
        return [e["action"] for e in self.svc.media_wait(after, timeout=0)["events"]]

    def use_pad(self, codes, axes):
        self.pad.key_codes, self.pad.axes = codes, axes
        self.svc.media_wait(-1, timeout=0)  # the session agent is connected
        self.tick()

    def test_zl_zr_toggles_keyboard(self):
        self.use_pad([A, B, ZL, ZR], {0: 0.0, 1: 0.0})
        for n in (1, 2):
            press(self.svc, self.pad, ZL)
            self.tick(30)   # nothing mapped on them: any overlap counts
            press(self.svc, self.pad, ZR)
            self.tick(30)   # held: fires once
            self.assertEqual(self.osk_events(), ["osk-start"] * n)
            press(self.svc, self.pad, ZL, False)
            press(self.svc, self.pad, ZL)   # needs both released first
            self.assertEqual(self.osk_events(), ["osk-start"] * n)
            press(self.svc, self.pad, ZL, False)
            press(self.svc, self.pad, ZR, False)
        self.assertEqual(self.out.log, [])

    def test_zl_zr_with_outputs(self):
        self.use_pad([A, B, ZL, ZR], {0: 0.0, 1: 0.0})
        self.set_pad_output(ZL, "mouse_left")
        self.set_pad_output(ZR, "mouse_right")
        self.set_pad_output(A, "keyboard", [30])
        self.tick()
        # together: toggles and sends neither click
        press(self.svc, self.pad, ZL)
        self.tick(3)
        press(self.svc, self.pad, ZR)
        self.tick(20)
        press(self.svc, self.pad, ZL, False)
        self.tick(20)
        press(self.svc, self.pad, ZR, False)
        self.tick(3)
        self.assertEqual((self.osk_events(), self.out.log), (["osk-start"], []))
        # a quick tap still clicks once
        press(self.svc, self.pad, ZL)
        self.tick()
        press(self.svc, self.pad, ZL, False)
        self.tick(3)
        self.assertEqual(self.out.log, [("M:L", True), ("M:L", False)])
        # held alone, then the other much later: two ordinary outputs, no toggle
        self.out.log.clear()
        press(self.svc, self.pad, ZL)
        self.tick(10)
        self.assertEqual(self.out.log, [("M:L", True)])
        press(self.svc, self.pad, ZR)
        self.assertEqual(self.out.log, [("M:L", True), ("M:R", True)])
        press(self.svc, self.pad, ZR, False)
        press(self.svc, self.pad, ZL, False)
        # another key right after ZL: ZL goes first
        self.tick()
        self.out.log.clear()
        press(self.svc, self.pad, ZL)
        press(self.svc, self.pad, A)
        self.assertEqual({t for t, _ in self.out.log}, {"M:L", "K:30"})
        self.assertEqual(self.osk_events(), ["osk-start"])

    def test_analog_triggers_toggle_keyboard(self):
        self.use_pad([A, B], {0: 0.0, 1: 0.0, 2: -1.0, 5: -1.0})
        self.pad.axes.update({2: 0.9, 5: 0.9})
        self.tick(3)
        self.assertEqual(self.osk_events(), ["osk-start"])

    def test_right_stick_on_z_rz_is_not_a_trigger(self):
        self.use_pad([A, B], {0: 0.0, 1: 0.0, 2: 0.0, 5: 0.0})
        self.pad.axes.update({2: 1.0, 5: 1.0})
        self.tick(3)
        self.assertEqual(self.osk_events(), [])

    def test_keyboard_chord_off_paused_or_without_agent(self):
        self.pad.key_codes = [A, B, ZL, ZR]
        self.tick()

        def chord():
            for down in (True, False):
                press(self.svc, self.pad, ZL, down)
                press(self.svc, self.pad, ZR, down)
            self.tick(2)
        chord()
        self.assertIn("桌面助手", self.svc.message)
        self.svc.media_wait(-1, timeout=0)
        self.svc.set_paused(True)
        chord()
        self.svc.set_paused(False)
        self.assertFalse(self.svc.update_settings({"osk_chord": False})["osk_chord"])
        chord()
        self.assertEqual(self.osk_events(), [])
        self.svc.update_settings({"osk_chord": True})
        self.tick()
        chord()
        self.assertEqual(self.osk_events(), ["osk-start"])

    def show_osk(self):
        self.svc.osk.wait(-1, True, 0, lambda: False)   # the keyboard process connects, visible
        self.osk_seq = self.svc.osk.seq
        self.tick()

    def nav(self):
        d = self.svc.osk.wait(self.osk_seq, True, 0, lambda: False)
        self.osk_seq = d["seq"]
        return d["events"]

    def tap(self, dev, code):
        press(self.svc, dev, code)
        press(self.svc, dev, code, False)
        self.tick()

    def test_osk_steered_by_pad(self):
        self.set_pad_output(A, "keyboard", [57])
        self.set_pad_output(B, "mouse_left")
        self.tick()
        self.show_osk()
        self.tap(self.pad, 0x220)   # d-pad in mouse mode
        self.tap(self.pad, A)
        self.assertEqual((self.nav(), self.out.log), (["up", "select"], []))
        self.tap(self.pad, B)       # other outputs keep working
        self.assertEqual((self.nav(), self.out.log), ([], [("M:L", True), ("M:L", False)]))
        press(self.svc, self.pad, 0x221)   # held: repeats
        self.tick(60)
        press(self.svc, self.pad, 0x221, False)
        got = self.nav()
        self.assertEqual(set(got), {"down"})
        self.assertIn(len(got), (3, 4))
        # closing it with Space: the held button types nothing until pressed again
        self.out.log.clear()
        press(self.svc, self.pad, A)
        self.svc.osk_state(False)
        self.tick(3)
        press(self.svc, self.pad, A, False)
        self.tick()
        self.assertEqual(self.out.log, [])
        self.tap(self.pad, A)
        self.assertEqual(self.out.log, [("K:57", True), ("K:57", False)])

    def test_osk_confirm_button_without_space_mapping(self):
        self.tick()
        self.show_osk()
        self.tap(self.pad, B)
        self.tap(self.pad, A)
        self.assertEqual(self.nav(), ["select"])

    def test_osk_steered_by_keyboard(self):
        self.kbd.key_codes = [29, 30, 57, 103]
        self.tick()
        press(self.svc, self.kbd, 30)
        self.show_osk()
        self.assertFalse(self.kbd.grabbed)   # waits until nothing is held
        press(self.svc, self.kbd, 30, False)
        self.tick()
        self.assertEqual((self.kbd.grabbed, self.remote.grabbed), (True, False))
        self.assertFalse(any(d["grabbed"] for d in self.svc.state()["key_devices"]))
        self.tap(self.kbd, 103)
        self.tap(self.kbd, 30)
        press(self.svc, self.kbd, 57)
        self.svc.osk_state(False)
        self.tick()
        self.assertTrue(self.kbd.grabbed)
        press(self.svc, self.kbd, 57, False)
        self.tick()
        self.assertFalse(self.kbd.grabbed)
        self.assertEqual((self.nav(), self.out.log), (["up", "select"], [("K:30", True), ("K:30", False)]))

    def test_osk_gone_gives_keys_back(self):
        self.kbd.key_codes = [57, 103]
        self.show_osk()
        self.assertTrue(self.kbd.grabbed)
        self.clock.t += 10
        self.tick()
        self.assertFalse(self.kbd.grabbed)
        self.assertFalse(self.svc.osk.showing())

    def test_chord_toggles_running_osk_and_typing(self):
        self.use_pad([A, B, ZL, ZR], {0: 0.0, 1: 0.0})
        self.show_osk()
        for want in ("hide", "show"):
            press(self.svc, self.pad, ZL)
            press(self.svc, self.pad, ZR)
            self.assertEqual(self.nav(), [want])
            press(self.svc, self.pad, ZL, False)
            press(self.svc, self.pad, ZR, False)
        self.assertEqual(self.osk_events(), [])
        self.svc.osk_type([42, 30])
        self.assertEqual(self.out.log, [("K:42", True), ("K:30", True), ("K:30", False), ("K:42", False)])
        for bad in ([], [9999], "a", [True], None):
            with self.assertRaises(ValueError):
                self.svc.osk_type(bad)

    def test_stale_revision_rejected(self):
        d = self.svc.get_profile("pad")
        self.svc.save_profile("pad", d["profile"], d["rev"])
        with self.assertRaises(ValueError):
            self.svc.save_profile("pad", d["profile"], d["rev"])

    def test_bad_sequence_rejected(self):
        d = self.svc.get_profile("pad")
        d["profile"]["mappings"][0].update(target="sequence", sequence_mode="hog", sequence_text="J1")
        with self.assertRaises(ValueError):
            self.svc.save_profile("pad", d["profile"], d["rev"])

    def test_disconnect_releases(self):
        self.set_pad_output(A, "keyboard", [42])
        self.tick()
        press(self.svc, self.pad, A)
        self.svc.devices.drop(self.pad.path)
        self.tick()
        self.assertEqual(self.out.log[-1], ("K:42", False))
        self.assertEqual(self.svc.status_text(), "等待手柄")

    def test_grab_setting(self):
        self.svc.update_settings({"grab": {"ir1": True}})
        self.assertTrue(self.remote.grabbed)
        self.assertFalse(self.kbd.grabbed)


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        pad = FakeTracked("gamepad", "pad1", "Test Pad", [A, B], {0: 0.0, 1: 0.0})
        cls.svc = Service(Store(cls.dir.name), FakeManager(pad), RecordingOutput())
        cls.httpd = server.start(cls.svc, ("127.0.0.1", 0))
        cls.base = "http://127.0.0.1:%d" % cls.httpd.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.dir.cleanup()

    def req(self, method, path, body=None, headers=None):
        h = {"X-PadDesk": "1", "Content-Type": "application/json"}
        h.update(headers or {})
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(r, timeout=3) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as ex:
            return ex.code, ex.read()

    def test_state_and_static(self):
        code, body = self.req("GET", "/api/state")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["pad"]["name"], "Test Pad")
        code, body = self.req("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn(b"PadDesk", body)
        self.assertEqual(self.req("GET", "/../server.py")[0], 404)

    def test_csrf_and_rebinding_blocked(self):
        self.assertEqual(self.req("POST", "/api/pause", {}, {"X-PadDesk": ""})[0], 403)
        self.assertEqual(self.req("GET", "/api/state", None, {"Host": "evil.example:7381"})[0], 403)

    def test_profile_roundtrip_and_errors(self):
        code, body = self.req("GET", "/api/profile?scope=pad")
        d = json.loads(body)
        d["profile"]["mappings"][0].update(target="keyboard", keys=[29, 30])
        code, body = self.req("PUT", "/api/profile", {"scope": "pad", "rev": d["rev"], "profile": d["profile"]})
        self.assertEqual(code, 200, body)
        self.assertEqual(json.loads(body)["profile"]["mappings"][0]["output_label"], "Ctrl + A")
        code, body = self.req("PUT", "/api/profile", {"scope": "pad", "rev": d["rev"], "profile": d["profile"]})
        self.assertEqual(code, 400)
        self.assertEqual(self.req("POST", "/api/pause", {"paused": True})[0], 200)
        self.assertTrue(self.svc.paused)
        self.assertEqual(self.req("POST", "/api/learn", {"scope": "remote"})[0], 200)
        self.assertEqual(self.req("POST", "/api/learn/cancel", {})[0], 200)
        self.assertEqual(self.req("GET", "/api/keys")[0], 200)


class LanAccessTests(unittest.TestCase):
    def test_host_allowed(self):
        names = {"raspberrypi", "raspberrypi.local"}
        for h in ("127.0.0.1:7381", "localhost:7381", "[::1]:7381", "10.0.0.16:7381", "10.0.0.16",
                  "[fe80::1]:7381", "RaspberryPi.local:7381", "raspberrypi:7381"):
            self.assertTrue(server.host_allowed(h, names), h)
        for h in ("", "evil.example:7381", "10.0.0.16.evil.example", "raspberrypi.evil.example"):
            self.assertFalse(server.host_allowed(h, names), h)

    def test_client_allowed(self):
        for ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
            self.assertTrue(server.client_allowed(ip, False), ip)
        for ip in ("10.0.0.23", "192.168.1.5", "172.20.0.2", "169.254.3.4", "fe80::2", "fd00::5", "::ffff:192.168.1.9"):
            self.assertTrue(server.client_allowed(ip, True), ip)
            self.assertFalse(server.client_allowed(ip, False), ip)
        for ip in ("8.8.8.8", "2001:4860::8888", "", "nonsense"):
            self.assertFalse(server.client_allowed(ip, True), ip)

    def test_lan_address_picking(self):
        pairs = [("lo", "127.0.0.1"), ("Meta", "198.18.0.1"), ("docker0", "172.17.0.1"), ("tailscale0", "100.64.0.3"),
                 ("eth0", "8.8.4.4"), ("wlan0", "10.0.0.16"), ("usb0", "192.168.7.2"), ("eth1", "192.168.1.20")]
        self.assertEqual(server.pick_lan_addresses(pairs), ["10.0.0.16", "192.168.1.20", "192.168.7.2"])
        self.assertEqual(server.pick_lan_addresses([("utun3", "10.8.0.2")]), [])

    def test_listen_parsing(self):
        self.assertEqual(server.parse_listen(""), ("0.0.0.0", 7381))
        self.assertEqual(server.parse_listen("127.0.0.1:7381"), ("127.0.0.1", 7381))
        self.assertEqual(server.parse_listen(":8080"), ("0.0.0.0", 8080))
        self.assertEqual(server.parse_listen("[::]:7381"), ("::", 7381))
        with self.assertRaises(SystemExit):
            server.parse_listen("evil.example:7381")
        self.assertEqual(server.connect_address(("0.0.0.0", 7381)), ("127.0.0.1", 7381))
        self.assertEqual(server.connect_address(("127.0.0.1", 9)), ("127.0.0.1", 9))
        self.assertEqual(server.lan_urls(("127.0.0.1", 7381)), [])
        self.assertTrue(all(u.endswith(":7381/") for u in server.lan_urls(("0.0.0.0", 7381))))

    def test_toggle_and_lan_client(self):
        with tempfile.TemporaryDirectory() as d:
            pad = FakeTracked("gamepad", "pad1", "Test Pad", [A, B], {0: 0.0, 1: 0.0})
            svc = Service(Store(d), FakeManager(pad), RecordingOutput())
            httpd = server.start(svc, ("0.0.0.0", 0))
            port = httpd.server_address[1]
            try:
                def req(host, method="GET", path="/api/settings", body=None):
                    data = json.dumps(body).encode() if body is not None else None
                    r = urllib.request.Request("http://%s:%d%s" % (host, port, path), data=data, method=method,
                                               headers={"X-PadDesk": "1", "Content-Type": "application/json"})
                    try:
                        with urllib.request.urlopen(r, timeout=3) as resp:
                            raw = resp.read()
                            return resp.status, json.loads(raw) if path.startswith("/api/") else raw
                    except urllib.error.HTTPError as ex:
                        return ex.code, ex.read()
                code, st = req("127.0.0.1")
                self.assertEqual(code, 200)
                self.assertTrue(st["lan_access"] and st["local_client"])
                lan = [a for _, a in server._iface_ipv4() if server.client_allowed(a, True) and not server.is_loopback(a)]
                if lan:
                    code, st = req(lan[0])
                    self.assertEqual(code, 200)
                    self.assertFalse(st["local_client"])
                    self.assertEqual(req(lan[0], "POST", body={"lan_access": False})[0], 400)
                code, st = req("127.0.0.1", "POST", body={"lan_access": False})
                self.assertFalse(st["lan_access"])
                self.assertFalse(Store(d).load_settings()["lan_access"])
                if lan:
                    self.assertEqual(req(lan[0])[0], 403)
                    self.assertEqual(req(lan[0], path="/")[0], 403)
                self.assertEqual(req("127.0.0.1", path="/")[0], 200)
            finally:
                httpd.shutdown()
                httpd.server_close()


if __name__ == "__main__":
    unittest.main()
