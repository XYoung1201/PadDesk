"""HTTP API and static files for the configuration UI.

Listens on all IPv4 addresses (port 7381) so phones and computers on the home network can open the
UI. Who may connect:
- the Pi itself (loopback) always;
- other machines only while "局域网访问" is on (default) and only from private / link-local
  addresses, so a port forward or a public address never reaches it.
Requests must name an IP literal, a loopback name or this machine's own host name in Host (blocks DNS
rebinding), and every change must carry the X-PadDesk header (a custom header forces a CORS preflight
that we never grant, so web pages in a browser cannot drive the service).
"""

import ipaddress
import json
import mimetypes
import os
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import keys

WEB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
DEFAULT_LISTEN = ("0.0.0.0", 7381)
LOOPBACK = {"127.0.0.1", "localhost", "[::1]"}


def _ip(text):
    try:
        return ipaddress.ip_address(text.strip("[]").split("%", 1)[0])
    except ValueError:
        return None


def own_names():
    name = socket.gethostname().lower()
    short = name.split(".", 1)[0]
    return {name, short, short + ".local"}


def host_allowed(host_header, names=None):
    """Host must be an IP literal, a loopback name or this machine's name (DNS rebinding needs a domain)."""
    host = (host_header or "").strip().lower()
    if host.startswith("["):
        host = host[:host.find("]") + 1] if "]" in host else host
    elif host.count(":") == 1:
        host = host.rsplit(":", 1)[0]
    host = host.rstrip(".")
    if not host:
        return False
    if host in LOOPBACK or _ip(host) is not None:
        return True
    return host in (names if names is not None else own_names())


def is_loopback(client):
    ip = _ip(client or "")
    if ip is not None and getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    return ip is not None and ip.is_loopback


def client_allowed(client, lan_on):
    """Loopback always; other clients only with LAN access on and from a private / link-local address."""
    ip = _ip(client or "")
    if ip is None:
        return False
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    if ip.is_loopback:
        return True
    return bool(lan_on) and (ip.is_private or ip.is_link_local) and not ip.is_unspecified


HOME_NETS = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]
# Interfaces whose addresses no other machine on the home network can reach.
VIRTUAL_IF = ("lo", "docker", "veth", "br-", "virbr", "tun", "tap", "utun", "wg", "zt", "tailscale", "meta", "clash", "mihomo")


def _iface_ipv4():
    """(interface, IPv4) pairs on Linux, via SIOCGIFADDR; empty elsewhere."""
    out = []
    try:
        import fcntl
        import struct
        # /sys/class/net, not socket.if_nameindex(): that needs AF_NETLINK, which the service unit blocks.
        names = sorted(os.listdir("/sys/class/net"))
    except (ImportError, OSError):
        return out
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        for name in names:
            try:
                res = fcntl.ioctl(s.fileno(), 0x8915, struct.pack("256s", name[:15].encode()))  # SIOCGIFADDR
                out.append((name, socket.inet_ntoa(res[20:24])))
            except OSError:
                pass
    finally:
        s.close()
    return out


def pick_lan_addresses(pairs):
    """Keep home-network addresses (10/8, 172.16/12, 192.168/16) of physical-looking interfaces.

    Proxy tunnels (Clash / mihomo use 198.18.0.0/15), VPNs and containers are left out; wired and
    Wi-Fi interfaces come first."""
    keep = []
    for name, addr in pairs:
        ip = _ip(addr)
        if ip is None or ip.version != 4 or not any(ip in n for n in HOME_NETS):
            continue
        if name.lower().startswith(VIRTUAL_IF):
            continue
        if addr not in [a for _, a in keep]:
            keep.append((name, addr))
    rank = lambda p: 0 if p[0].startswith(("eth", "en", "wlan", "wl")) else 1
    return [a for _, a in sorted(keep, key=rank)]


def lan_addresses():
    """This machine's IPv4 addresses that other devices on the home network can open."""
    pairs = _iface_ipv4()
    if not pairs:  # non-Linux fallback: the outgoing address, if it is a home-network one
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.connect(("10.255.255.255", 1))  # no packet is sent
                pairs = [("?", s.getsockname()[0])]
            finally:
                s.close()
        except OSError:
            pass
    return pick_lan_addresses(pairs)


def lan_urls(listen):
    host, port = listen[0], listen[1]
    if host in ("0.0.0.0", "::", ""):
        hosts = lan_addresses() + [socket.gethostname().split(".", 1)[0].lower() + ".local"]
    elif is_loopback(host) or host == "localhost":
        hosts = []
    else:
        hosts = [host]
    return ["http://%s:%d/" % (h, port) for h in hosts]


def make_handler(service):
    class Handler(BaseHTTPRequestHandler):
        server_version = "PadDesk"

        def log_message(self, fmt, *args):
            pass

        def _host_ok(self):
            return host_allowed(self.headers.get("Host"))

        def _client_ok(self):
            return client_allowed(self.client_address[0], service.lan_access())

        def _send(self, code, body, ctype="application/json; charset=utf-8"):
            data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(data)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n > 1 << 20:
                raise ValueError("请求过大。")
            raw = self.rfile.read(n) if n else b"{}"
            data = json.loads(raw.decode("utf-8") or "{}")
            if not isinstance(data, dict):
                raise ValueError("请求格式错误。")
            return data

        def _dispatch(self, method):
            if not self._client_ok():
                return self._send(403, {"error": "局域网访问已关闭，请在树莓派本机的“设置”中开启。"}) if self.path.startswith("/api/") \
                    else self._send(403, "局域网访问已关闭，请在树莓派本机的 PadDesk 设置中开启。".encode("utf-8"), "text/plain; charset=utf-8")
            if not self._host_ok():
                return self._send(403, {"error": "forbidden"})
            url = urlparse(self.path)
            q = {k: v[-1] for k, v in parse_qs(url.query).items()}
            path = url.path
            if method == "GET" and not path.startswith("/api/"):
                return self._static(path)
            if method != "GET" and self.headers.get("X-PadDesk") != "1":
                return self._send(403, {"error": "missing X-PadDesk header"})
            try:
                body = self._body() if method != "GET" else {}
                scope = q.get("scope", body.get("scope", "pad"))
                if scope not in ("pad", "remote"):
                    raise ValueError("scope 无效。")
                route = (method, path)
                if route == ("GET", "/api/state"):
                    return self._send(200, service.state())
                if route == ("GET", "/api/profile"):
                    return self._send(200, service.get_profile(scope))
                if route == ("PUT", "/api/profile"):
                    return self._send(200, service.save_profile(scope, body.get("profile") or {}, body.get("rev")))
                if route == ("GET", "/api/keys"):
                    return self._send(200, {"keys": keys.key_list(), "media": [{"code": c, "name": keys.name(c)} for c in keys.MEDIA],
                                            "modifiers": [{"code": c, "name": keys.name(c)} for c in (29, 56, 42, 125)]})
                if route == ("GET", "/api/media/wait"):
                    return self._send(200, service.media_wait(int(q.get("after", -1)), min(25.0, float(q.get("timeout", 20)))))
                if route == ("POST", "/api/media/fallback"):
                    service.media_fallback(int(body.get("code", 0)))
                    return self._send(200, {"ok": True})
                if path.startswith("/api/osk/") and not is_loopback(self.client_address[0]):
                    return self._send(403, {"error": "虚拟键盘只能在树莓派本机使用。"})
                if route == ("GET", "/api/osk/wait"):
                    return self._send(200, service.osk.wait(int(q.get("after", -1)), q.get("visible") == "1",
                                                            min(25.0, float(q.get("timeout", 20))), lambda: service.stopping))
                if route == ("POST", "/api/osk/state"):
                    service.osk_state(body.get("visible") is True)
                    return self._send(200, {"ok": True})
                if route == ("POST", "/api/osk/key"):
                    service.osk_type(body.get("keys"))
                    return self._send(200, {"ok": True})
                if route == ("POST", "/api/osk/failed"):
                    service.osk_failed()
                    return self._send(200, {"ok": True})
                if route == ("GET", "/api/hog"):
                    return self._send(200, service.hog())
                if route == ("GET", "/api/settings"):
                    return self._send(200, self._settings(service.get_settings()))
                if route == ("POST", "/api/settings"):
                    if "lan_access" in body and not is_loopback(self.client_address[0]) and body["lan_access"] is not True:
                        raise ValueError("只能在树莓派本机关闭局域网访问（否则会把自己锁在外面）。")
                    return self._send(200, self._settings(service.update_settings(body)))
                if route == ("GET", "/api/cec"):
                    return self._send(200, service.cec_status())
                if route == ("POST", "/api/cec"):
                    return self._send(200, service.cec_action(str(body.get("action") or "")))
                if route == ("POST", "/api/pause"):
                    service.set_paused(body.get("paused", not service.paused))
                elif route == ("POST", "/api/select"):
                    service.select_device(str(body.get("device_id") or ""))
                elif route == ("POST", "/api/learn"):
                    service.start_learn(scope)
                elif route == ("POST", "/api/learn/cancel"):
                    service.cancel_learn()
                elif route == ("POST", "/api/center"):
                    service.record_center()
                elif route == ("POST", "/api/suspend"):
                    service.suspend(bool(body.get("on")))
                elif route == ("POST", "/api/reset"):
                    service.reset_profile()
                else:
                    return self._send(404, {"error": "not found"})
                return self._send(200, service.state())
            except LookupError as ex:
                return self._send(409, {"error": str(ex)})
            except ValueError as ex:
                return self._send(400, {"error": str(ex)})

        def _settings(self, d):
            d = dict(d)
            d["lan_urls"] = lan_urls(self.server.server_address)
            d["local_client"] = is_loopback(self.client_address[0])
            return d

        def _static(self, path):
            name = "index.html" if path in ("/", "") else path.lstrip("/")
            full = os.path.realpath(os.path.join(WEB, name))
            if not full.startswith(os.path.realpath(WEB) + os.sep) or not os.path.isfile(full):
                return self._send(404, b"not found", "text/plain")
            ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype.endswith("javascript"):
                ctype += "; charset=utf-8"
            with open(full, "rb") as f:
                self._send(200, f.read(), ctype)

        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

        def do_PUT(self):
            self._dispatch("PUT")

    return Handler


def parse_listen(text):
    """PADDESK_LISTEN: "port", ":port" or "host:port"; 127.0.0.1:7381 keeps the UI local only."""
    if not text:
        return DEFAULT_LISTEN
    host, _, port = text.strip().rpartition(":")
    host = host.strip("[]") or DEFAULT_LISTEN[0]
    if host != "localhost" and _ip(host) is None:
        raise SystemExit("PADDESK_LISTEN 的地址必须是 IP，例如 0.0.0.0:7381 或 127.0.0.1:7381。")
    return host, int(port)


def connect_address(listen):
    """Where local tools (paddesk CLI / UI window) should connect for a given listen address."""
    host = listen[0]
    return ("127.0.0.1" if host in ("0.0.0.0", "", "localhost") else "::1" if host == "::" else host), listen[1]


class _Server6(ThreadingHTTPServer):
    address_family = socket.AF_INET6


def start(service, listen=DEFAULT_LISTEN):
    cls = _Server6 if ":" in listen[0] else ThreadingHTTPServer
    httpd = cls(listen, make_handler(service))
    httpd.daemon_threads = True
    thread = threading.Thread(target=httpd.serve_forever, name="paddesk-http", daemon=True)
    thread.start()
    return httpd
