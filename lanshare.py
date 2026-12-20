#!/usr/bin/env python3
"""
LAN Share - local file transfer, AirDrop style. No internet, no install on
the other devices, nothing leaves your network.

Run it on a computer:

    python3 lanshare.py                 # saves to ./received
    python3 lanshare.py --dir ~/Downloads/LAN --name "Akhil's Mac" --port 8000

Then, on any phone, tablet or computer on the same Wi-Fi, open the address it
prints (or scan the QR code on the computer's page). Every open page shows up
as a device in everyone's list, and you can send files to any of them, both
ways. Files sent to the computer itself land in the --dir folder.

Other computers on the same network running lanshare.py find each other
automatically (UDP broadcast) and show up in the list too, so two computers can
send to each other directly.

Only devices on the local network can connect. Transfers between different
networks are meant to be a paid feature and are not built here; see
remote_transfers_allowed().

Python 3.8+, standard library only.
"""
import argparse
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import threading
import time
import unicodedata
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

VERSION = "2.0"
APP_ID = "lanshare"
DISCOVERY_PORT = 47820
COPY_BUF = 1024 * 1024          # streaming buffer, keeps memory flat for any file size
MAX_CHUNK = 64 * 1024 * 1024    # largest single PUT body the server accepts
DEVICE_GRACE = 15               # seconds a browser stays listed after its event stream drops
PEER_TTL = 8                    # seconds a discovered computer stays listed without a beacon

# Networks that count as "the same local network". 100.64.0.0/10 (carrier NAT,
# Tailscale and friends) is deliberately not here: reaching a device over it
# means crossing networks.
LOCAL_NETS = [ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16",
    "::1/128", "fc00::/7", "fe80::/10",
)]


def remote_transfers_allowed():
    """Hook for the paid cross-network feature. Free version: local only."""
    return False


def is_local_address(addr):
    try:
        ip = ipaddress.ip_address(addr.split("%")[0])
    except ValueError:
        return False
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    return any(ip in net for net in LOCAL_NETS)


def local_ipv4_addresses():
    """Best guess at the addresses other devices can reach us on, most likely first."""
    found = []
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("10.255.255.255", 1))   # sends nothing; just picks the LAN interface
        found.append(probe.getsockname()[0])
    except OSError:
        pass
    finally:
        probe.close()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.append(info[4][0])
    except OSError:
        pass
    out = []
    for a in found:
        if a not in out and is_local_address(a) and not a.startswith("127."):
            out.append(a)
    return out or ["127.0.0.1"]


_UNSAFE = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*]')
_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)}


def safe_component(part):
    """One path component that is safe to create on Windows, macOS and Linux."""
    part = unicodedata.normalize("NFC", part)
    part = _UNSAFE.sub("_", part).strip().strip(".")
    if part.upper().split(".")[0] in _RESERVED:
        part = "_" + part
    return part[:200] or "file"


def safe_relative_path(name):
    """Keeps a sender's folder structure (a/b/c.txt) but never lets it escape the target dir."""
    parts = [p for p in re.split(r"[\\/]+", name or "") if p not in ("", ".", "..")]
    return [safe_component(p) for p in parts] or ["file"]


def unique_path(path):
    if not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    for i in range(1, 10000):
        candidate = path.with_name(f"{stem} ({i}){suffix}")
        if not candidate.exists():
            return candidate
    raise OSError("too many files named " + path.name)


def content_disposition(filename):
    # filename= must be plain ASCII (old clients, and Python's header encoder
    # crashes on anything else); filename*= carries the real UTF-8 name.
    ascii_name = unicodedata.normalize("NFKD", filename).encode("ascii", "ignore").decode().strip() or "download"
    ascii_name = ascii_name.replace('"', "'").replace("\\", "_")
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{urllib.parse.quote(filename, safe='')}"


class EventQueue:
    def __init__(self):
        self.items = []
        self.cond = threading.Condition()

    def put(self, event, data):
        with self.cond:
            self.items.append((event, data))
            self.cond.notify()

    def get(self, timeout):
        with self.cond:
            if not self.items:
                self.cond.wait(timeout)
            items, self.items = self.items, []
            return items


class Hub:
    """Shared state: who is online, transfers in flight, files waiting for pickup."""

    def __init__(self, root, name, port):
        self.root = root
        self.tmp = root / ".lanshare-tmp"
        self.inbox = root / ".lanshare-inbox"
        for d in (self.root, self.tmp, self.inbox):
            d.mkdir(parents=True, exist_ok=True)
        # Leftovers from a previous run are incomplete, or were waiting for a
        # browser session that no longer exists.
        for d in (self.tmp, self.inbox):
            for child in d.iterdir():
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)
        id_file = root / ".lanshare-id"
        if id_file.exists():
            self.host_id = id_file.read_text().strip()
        else:
            self.host_id = "h-" + secrets.token_hex(8)
            id_file.write_text(self.host_id)
        self.name = name
        self.port = port
        self.lock = threading.RLock()
        self.browsers = {}      # device id -> {name, os, streams, last_seen}
        self.peers = {}         # host id of another lanshare computer -> {name, url, last_seen}
        self.transfers = {}     # transfer id -> dict
        self.listeners = {}     # device id -> event queues (one per open page)

    # ---- presence ----

    def device_list(self):
        now = time.time()
        with self.lock:
            devices = [{"id": self.host_id, "name": self.name, "kind": "computer", "url": None}]
            for did, d in self.browsers.items():
                if d["streams"] > 0 or now - d["last_seen"] < DEVICE_GRACE:
                    devices.append({"id": did, "name": d["name"], "kind": d["os"] or "browser", "url": None})
            for pid, p in self.peers.items():
                if now - p["last_seen"] < PEER_TTL:
                    devices.append({"id": pid, "name": p["name"], "kind": "computer", "url": p["url"]})
            return devices

    def is_reachable_target(self, device_id):
        return any(d["id"] == device_id and d["url"] is None for d in self.device_list())

    def subscribe(self, device_id, name, os_label):
        q = EventQueue()
        with self.lock:
            if device_id != self.host_id:
                d = self.browsers.setdefault(device_id, {"name": name, "os": os_label, "streams": 0, "last_seen": 0})
                d.update(name=name, os=os_label)
                d["streams"] += 1
                d["last_seen"] = time.time()
            self.listeners.setdefault(device_id, []).append(q)
            waiting = [t for t in self.transfers.values() if t["to"] == device_id and t["status"] == "complete"]
        q.put("devices", self.device_list())
        for t in waiting:
            q.put("incoming", self.public_transfer(t))
        self.broadcast("devices", self.device_list())
        return q

    def unsubscribe(self, device_id, q):
        with self.lock:
            qs = self.listeners.get(device_id, [])
            if q in qs:
                qs.remove(q)
            d = self.browsers.get(device_id)
            if d:
                d["streams"] = max(0, d["streams"] - 1)
                d["last_seen"] = time.time()
        self.broadcast("devices", self.device_list())

    def broadcast(self, event, data):
        with self.lock:
            queues = [q for qs in self.listeners.values() for q in qs]
        for q in queues:
            q.put(event, data)

    def notify(self, device_id, event, data):
        with self.lock:
            queues = list(self.listeners.get(device_id, []))
        for q in queues:
            q.put(event, data)

    def saw_peer(self, peer_id, name, url):
        with self.lock:
            known = self.peers.get(peer_id)
            changed = (not known or known["url"] != url or known["name"] != name
                       or time.time() - known["last_seen"] >= PEER_TTL)
            self.peers[peer_id] = {"name": name, "url": url, "last_seen": time.time()}
        if changed:
            self.broadcast("devices", self.device_list())

    def expire(self):
        """Drops devices that went quiet. Runs every couple of seconds."""
        now = time.time()
        changed = False
        with self.lock:
            for did in [k for k, d in self.browsers.items()
                        if d["streams"] == 0 and now - d["last_seen"] >= DEVICE_GRACE]:
                del self.browsers[did]
                changed = True
            for pid in [k for k, p in self.peers.items() if now - p["last_seen"] >= PEER_TTL]:
                del self.peers[pid]
                changed = True
        if changed:
            self.broadcast("devices", self.device_list())

    # ---- transfers ----

    @staticmethod
    def public_transfer(t):
        return {k: t[k] for k in ("id", "name", "size", "received", "status", "from_name", "to", "saved_as")}

    def create_transfer(self, to, from_name, name, size):
        tid = "t-" + secrets.token_urlsafe(12)
        t = {"id": tid, "to": to, "from_name": from_name[:60], "name": "/".join(safe_relative_path(name)),
             "size": size, "received": 0, "status": "uploading", "saved_as": None,
             "part": self.tmp / (tid + ".part"), "final": None, "lock": threading.Lock()}
        t["part"].touch()
        with self.lock:
            self.transfers[tid] = t
        return t

    def get(self, tid):
        with self.lock:
            return self.transfers.get(tid)

    def finalize(self, t):
        parts = t["name"].split("/")
        if t["to"] == self.host_id:
            with self.lock:   # two uploads of the same name must not pick the same unique path
                dest = unique_path(self.root.joinpath(*parts))
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.replace(t["part"], dest)
            t["saved_as"] = str(dest.relative_to(self.root))
        else:
            folder = self.inbox / t["id"]
            folder.mkdir()
            dest = folder / parts[-1]
            os.replace(t["part"], dest)
        t["final"] = dest
        t["status"] = "complete"
        where = f" -> {dest}" if t["to"] == self.host_id else " (waiting for the other device to save it)"
        print(f"received {t['name']} ({t['size']} bytes) from {t['from_name']}{where}", flush=True)
        self.notify(t["to"], "incoming", self.public_transfer(t))

    def dismiss(self, t):
        with self.lock:
            self.transfers.pop(t["id"], None)
        if t["status"] == "complete":
            if t["to"] != self.host_id and t["final"]:
                shutil.rmtree(t["final"].parent, ignore_errors=True)
        else:
            t["part"].unlink(missing_ok=True)


class Handler(BaseHTTPRequestHandler):
    server_version = "LANShare/" + VERSION
    protocol_version = "HTTP/1.1"
    hub = None  # set in main()

    def log_message(self, fmt, *args):
        pass

    # ---- plumbing ----

    def cors_headers(self):
        # A page served by one lanshare computer sends straight to another one.
        # Only pages from local addresses may do that, so a random website
        # someone visits can't push files at this machine.
        origin = self.headers.get("Origin")
        if origin:
            host = urllib.parse.urlsplit(origin).hostname or ""
            if is_local_address(host) or host.endswith(".local") or host == "localhost":
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
                if self.headers.get("Access-Control-Request-Private-Network"):
                    self.send_header("Access-Control-Allow-Private-Network", "true")

    def send_json(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.cors_headers()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 64 * 1024:
            raise ValueError("bad body")
        return json.loads(self.rfile.read(length))

    def route(self):
        parts = urllib.parse.urlsplit(self.path)
        return parts.path, urllib.parse.parse_qs(parts.query)

    def from_this_machine(self):
        # A connection whose source address is the address it arrived on comes
        # from this computer itself (localhost, or its own LAN address).
        return self.client_address[0] == self.connection.getsockname()[0]

    def guard(self):
        if is_local_address(self.client_address[0]) or remote_transfers_allowed():
            return True
        self.send_json(403, {"error": "different_network",
                             "message": "This device is not on the same network. "
                                        "Sending across networks is a Pro feature."})
        return False

    def discard_body(self, length):
        while length > 0:
            data = self.rfile.read(min(COPY_BUF, length))
            if not data:
                break
            length -= len(data)

    # ---- methods ----

    def do_OPTIONS(self):
        self.send_response(204)
        self.cors_headers()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        if not self.guard():
            return
        path, q = self.route()
        hub = self.hub
        if path == "/":
            body = PAGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; script-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com; "
                             "style-src 'unsafe-inline'; img-src 'self' data: blob:; connect-src *")
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/info":
            port = self.server.server_address[1]
            self.send_json(200, {
                "version": VERSION, "host_id": hub.host_id, "host_name": hub.name,
                "you_are_host": self.from_this_machine(),
                "urls": [f"http://{ip}:{port}/" for ip in local_ipv4_addresses()],
            })
        elif path == "/api/events":
            self.stream_events(q)
        elif path.startswith("/api/transfers/"):
            t = hub.get(path.rsplit("/", 1)[1])
            if not t:
                return self.send_json(404, {"error": "unknown transfer"})
            self.send_json(200, hub.public_transfer(t))
        elif path.startswith("/api/files/"):
            self.send_file(path.rsplit("/", 1)[1])
        else:
            self.send_json(404, {"error": "not found"})

    def do_POST(self):
        if not self.guard():
            return
        path, _ = self.route()
        if path != "/api/transfers":
            return self.send_json(404, {"error": "not found"})
        try:
            req = self.read_json()
            to, name, size = str(req["to"]), str(req["name"]), int(req["size"])
            from_name = str(req.get("from_name") or "a device")
        except (ValueError, KeyError, TypeError):
            return self.send_json(400, {"error": "need to, name and size"})
        if size < 0:
            return self.send_json(400, {"error": "bad size"})
        if not self.hub.is_reachable_target(to):
            return self.send_json(404, {"error": "that device is no longer connected"})
        if size > shutil.disk_usage(self.hub.root).free:
            return self.send_json(507, {"error": "not enough free space on the receiving computer"})
        t = self.hub.create_transfer(to, from_name, name, size)
        if size == 0:
            self.hub.finalize(t)
        self.send_json(201, self.hub.public_transfer(t))

    def do_PUT(self):
        if not self.guard():
            return
        path, q = self.route()
        if not path.startswith("/api/transfers/"):
            return self.send_json(404, {"error": "not found"})
        t = self.hub.get(path.rsplit("/", 1)[1])
        if not t:
            return self.send_json(404, {"error": "unknown transfer"})
        try:
            offset = int(q.get("offset", ["-1"])[0])
            length = int(self.headers["Content-Length"])
        except (TypeError, ValueError):
            return self.send_json(411, {"error": "need offset and Content-Length"})
        if length <= 0 or length > MAX_CHUNK:
            self.close_connection = True
            return self.send_json(413, {"error": "bad chunk size"})
        if not t["lock"].acquire(blocking=False):
            self.discard_body(length)
            return self.send_json(409, {"error": "busy", "received": t["received"]})
        try:
            if t["status"] != "uploading" or offset != t["received"] or offset + length > t["size"]:
                # Out of step, e.g. a retry of a chunk that did land before the
                # connection dropped. Tell the sender where we really are.
                self.discard_body(length)
                return self.send_json(409, {"error": "offset mismatch", "received": t["received"]})
            got = 0
            with open(t["part"], "r+b") as f:
                f.seek(offset)
                while got < length:
                    data = self.rfile.read(min(COPY_BUF, length - got))
                    if not data:
                        break
                    f.write(data)
                    got += len(data)
                f.truncate(offset + got)
            t["received"] = offset + got
            if got < length:
                # Connection died mid-chunk. Keep what arrived; the sender asks
                # for the offset and resumes. Never marked complete.
                self.close_connection = True
                return
            if t["received"] == t["size"]:
                self.hub.finalize(t)
            self.send_json(200, self.hub.public_transfer(t))
        except OSError as e:
            self.close_connection = True
            self.send_json(507 if e.errno == 28 else 500, {"error": "could not save the file: " + str(e.strerror)})
        finally:
            t["lock"].release()

    def do_DELETE(self):
        if not self.guard():
            return
        path, _ = self.route()
        if not (path.startswith("/api/files/") or path.startswith("/api/transfers/")):
            return self.send_json(404, {"error": "not found"})
        t = self.hub.get(path.rsplit("/", 1)[1])
        if t:
            self.hub.dismiss(t)
        self.send_json(200, {"ok": True})

    # ---- helpers ----

    def stream_events(self, q):
        device_id = (q.get("id") or [""])[0][:64]
        name = (q.get("name") or [""])[0][:60] or "a device"
        os_label = (q.get("os") or [""])[0][:12]
        if not device_id:
            return self.send_json(400, {"error": "need id"})
        if device_id == self.hub.host_id and not self.from_this_machine():
            return self.send_json(403, {"error": "only this computer can listen as itself"})
        self.send_response(200)
        self.cors_headers()
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.close_connection = True
        queue = self.hub.subscribe(device_id, name, os_label)
        try:
            self.wfile.write(b"retry: 2000\n\n")
            self.wfile.flush()
            while True:
                items = queue.get(timeout=15)
                if not items:
                    self.wfile.write(b": ping\n\n")   # keeps phones and proxies from dropping an idle stream
                for event, data in items:
                    self.wfile.write(f"event: {event}\ndata: {json.dumps(data)}\n\n".encode())
                self.wfile.flush()
        except OSError:
            pass
        finally:
            self.hub.unsubscribe(device_id, queue)

    def send_file(self, tid):
        t = self.hub.get(tid)
        if not t or t["status"] != "complete" or not t["final"] or not t["final"].exists():
            return self.send_json(404, {"error": "file not available"})
        path = t["final"]
        size = path.stat().st_size
        start, end, status = 0, size - 1, 200
        rng = self.headers.get("Range")
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip()) if rng else None
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = 206
        length = max(0, end - start + 1)
        self.send_response(status)
        self.cors_headers()
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Disposition", content_disposition(path.name))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with path.open("rb") as f:
            f.seek(start)
            while length > 0:
                data = f.read(min(COPY_BUF, length))
                if not data:
                    break
                self.wfile.write(data)
                length -= len(data)


def discovery_loop(hub, port, target, stop):
    """Announces this computer and listens for other lanshare computers."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    try:
        sock.bind(("", port))
    except OSError as e:
        print(f"note: finding other computers automatically is off ({e})", flush=True)
        while not stop.wait(2):
            hub.expire()
        return
    sock.settimeout(1.0)
    beacon = json.dumps({"app": APP_ID, "v": 1, "id": hub.host_id, "name": hub.name, "port": hub.port}).encode()
    next_beacon = 0
    while not stop.is_set():
        now = time.time()
        if now >= next_beacon:
            try:
                sock.sendto(beacon, (target, port))
            except OSError:
                pass   # no network right now; try again next round
            next_beacon = now + 2
            hub.expire()
        try:
            data, (addr, _) = sock.recvfrom(2048)
        except OSError:
            continue
        if not is_local_address(addr):
            continue
        try:
            msg = json.loads(data)
            if msg.get("app") != APP_ID or msg.get("id") == hub.host_id:
                continue
            hub.saw_peer(str(msg["id"])[:40], str(msg.get("name") or "computer")[:60],
                         f"http://{addr}:{int(msg['port'])}")
        except (ValueError, KeyError, TypeError):
            continue


def default_name():
    return (socket.gethostname().split(".")[0] or "This computer").replace("-", " ")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Local network file transfer (AirDrop style).")
    ap.add_argument("port", nargs="?", type=int, help="same as --port (kept for the old usage)")
    ap.add_argument("--port", dest="port_opt", type=int, default=8000)
    ap.add_argument("--dir", default=str(Path(__file__).resolve().parent / "received"),
                    help="where files sent to this computer are saved")
    ap.add_argument("--name", default=default_name(), help="how this computer appears to others")
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--discovery-port", type=int, default=DISCOVERY_PORT)
    ap.add_argument("--discovery-target", default="255.255.255.255",
                    help="broadcast address used to find other computers")
    ap.add_argument("--no-discovery", action="store_true")
    args = ap.parse_args(argv)

    port = args.port or args.port_opt
    server = None
    for candidate in range(port, port + 20):
        try:
            server = ThreadingHTTPServer((args.bind, candidate), Handler)
            break
        except OSError:
            continue
    if not server:
        raise SystemExit(f"no free port between {port} and {port + 19}")
    server.daemon_threads = True
    port = server.server_address[1]

    hub = Hub(Path(args.dir).expanduser().resolve(), args.name[:60], port)
    Handler.hub = hub
    stop = threading.Event()
    if args.no_discovery:
        def expire_loop():
            while not stop.wait(2):
                hub.expire()
        threading.Thread(target=expire_loop, daemon=True).start()
    else:
        threading.Thread(target=discovery_loop, args=(hub, args.discovery_port, args.discovery_target, stop),
                         daemon=True).start()

    print(f"LAN Share {VERSION} is running as \"{hub.name}\".", flush=True)
    print("On your phone or another computer on the same Wi-Fi, open:", flush=True)
    for ip in local_ipv4_addresses():
        print(f"    http://{ip}:{port}/", flush=True)
    print(f"On this computer: http://localhost:{port}/", flush=True)
    print(f"Files sent to this computer are saved in: {hub.root}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()


PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>LAN Share</title>
<style>
:root{--bg:#0d1117;--panel:#161b22;--text:#e6edf3;--sub:#8b949e;--blue:#1f6feb;--green:#3fb950;--red:#f85149;--border:#30363d}
@media (prefers-color-scheme: light){:root{--bg:#fff;--panel:#f6f8fa;--text:#1f2328;--sub:#59636e;--blue:#0969da;--green:#1a7f37;--red:#cf222e;--border:#d0d7de}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:15px/1.45 -apple-system,BlinkMacSystemFont,Inter,sans-serif}
main{max-width:760px;margin:0 auto;padding:20px 16px 60px}
h1{font-size:20px;margin:0 0 2px}
h2{font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:var(--sub);margin:24px 0 8px}
.sub{color:var(--sub);font-size:13px}
.card{background:var(--panel);border:1px solid var(--border);border-radius:12px;padding:12px}
.me{display:flex;gap:12px;align-items:center;justify-content:space-between;flex-wrap:wrap}
.me input{background:var(--bg);color:var(--text);border:1px solid var(--border);border-radius:8px;padding:7px 10px;font-size:14px;width:200px}
.join{display:flex;gap:14px;align-items:center}
#qr img,#qr canvas{background:#fff;padding:6px;border-radius:8px}
.url{font-family:ui-monospace,monospace;font-size:13px;word-break:break-all}
.devices{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px}
.device{background:var(--panel);border:2px solid var(--border);border-radius:12px;padding:14px 10px;text-align:center;cursor:pointer;user-select:none}
.device.selected{border-color:var(--blue)}
.device .icon{font-size:26px}
.device .name{font-weight:600;margin-top:4px;word-break:break-word}
.device.drop{background:rgba(31,111,235,.15)}
.empty{color:var(--sub);font-size:14px;padding:10px 0}
.actions{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}
button,.btn{background:var(--blue);color:#fff;border:0;border-radius:8px;padding:10px 14px;font-size:14px;font-weight:600;cursor:pointer;text-decoration:none;display:inline-block}
button.secondary{background:transparent;color:var(--text);border:1px solid var(--border)}
button:disabled{opacity:.45;cursor:not-allowed}
.row{display:flex;gap:10px;align-items:center;padding:10px 0;border-bottom:1px solid var(--border)}
.row:last-child{border-bottom:0}
.row .meta{flex:1;min-width:0}
.row .fname{font-weight:500;overflow-wrap:anywhere}
.row .info{color:var(--sub);font-size:12px}
.bar{height:4px;background:var(--border);border-radius:3px;margin-top:6px;overflow:hidden}
.bar>div{height:100%;width:0;background:var(--blue);transition:width .2s}
.info.ok{color:var(--green)}.info.bad{color:var(--red)}
#dropHint{display:none;position:fixed;inset:0;background:rgba(31,111,235,.18);border:3px dashed var(--blue);z-index:10;pointer-events:none}
body.dragging #dropHint{display:block}
</style></head>
<body>
<div id="dropHint"></div>
<main>
  <h1>LAN Share</h1>
  <div class="sub">Send files between devices on this Wi-Fi. Nothing leaves your network.</div>

  <h2>This device</h2>
  <div class="card me">
    <div><span class="sub">Shown to others as</span><br><input id="myName" maxlength="40"></div>
    <div class="join" id="joinBox">
      <div id="qr"></div>
      <div><div class="sub">Open on another device</div><div class="url" id="urls"></div></div>
    </div>
  </div>

  <h2>Send to</h2>
  <div class="devices" id="devices"><div class="empty">Looking for devices...</div></div>
  <div class="actions">
    <button id="pickFiles" disabled>Send files</button>
    <button id="pickFolder" class="secondary" disabled>Send a folder</button>
  </div>
  <div class="sub" style="margin-top:6px">On a computer you can also drag files onto a device.</div>
  <input type="file" id="fileInput" multiple hidden>
  <input type="file" id="folderInput" webkitdirectory hidden>

  <h2>Sending</h2>
  <div class="card" id="outgoing"><div class="empty">Nothing sent yet.</div></div>

  <h2>Received</h2>
  <div class="card" id="incoming"><div class="empty">Nothing received yet.</div></div>
</main>
<script src="https://cdnjs.cloudflare.com/ajax/libs/qrcodejs/1.0.0/qrcode.min.js" async onload="drawQR()"></script>
<script>
'use strict';
const CHUNK = 8 * 1024 * 1024;     // bytes per request; a dropped request only costs this much
const RETRY_FOR_MS = 120000;       // keep retrying a stalled transfer this long (Wi-Fi blip, phone locked)
let info = null, myId = null, devices = [], selectedId = null, events = null;
const $ = id => document.getElementById(id);

function el(tag, cls, text) { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
function fmtSize(n) {
  const u = ['B', 'KB', 'MB', 'GB', 'TB']; let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return (i ? n.toFixed(1) : n) + ' ' + u[i];
}
function osLabel() {
  const ua = navigator.userAgent;
  if (/iPhone|iPad|iPod/.test(ua) || (/Mac/.test(ua) && navigator.maxTouchPoints > 1)) return 'ios';
  if (/Android/.test(ua)) return 'android';
  if (/Windows|Mac|Linux|CrOS/.test(ua)) return 'computer';
  return 'browser';
}
const ICONS = { computer: '\u{1F4BB}', ios: '\u{1F4F1}', android: '\u{1F4F1}', browser: '\u{1F310}' };

function drawQR() {
  if (!info || !window.QRCode || !info.urls.length || info.urls[0].includes('127.0.0.1')) return;
  $('qr').textContent = '';
  new QRCode($('qr'), { text: info.urls[0], width: 96, height: 96 });
}

function defaultName() {
  return ({ ios: 'iPhone', android: 'Android phone', computer: 'Computer', browser: 'Device' })[osLabel()] + ' ' + Math.floor(100 + Math.random() * 900);
}

async function init() {
  info = await (await fetch('/api/info')).json();
  if (info.you_are_host) {
    myId = info.host_id;
    $('myName').value = info.host_name;
    $('myName').disabled = true;
    $('myName').title = 'Change this with --name when you start lanshare.py';
  } else {
    myId = localStorage.getItem('lanshareId') || ('b-' + crypto.getRandomValues(new Uint32Array(2)).join(''));
    localStorage.setItem('lanshareId', myId);
    $('myName').value = localStorage.getItem('lanshareName') || defaultName();
    localStorage.setItem('lanshareName', $('myName').value);
    $('joinBox').style.display = 'none';
  }
  $('urls').textContent = info.urls.join('  ');
  drawQR();
  connect();
}
$('myName').addEventListener('change', () => {
  localStorage.setItem('lanshareName', $('myName').value.trim());
  connect();
});

function connect() {
  if (events) events.close();
  const q = new URLSearchParams({ id: myId, name: $('myName').value.trim() || 'a device', os: osLabel() });
  events = new EventSource('/api/events?' + q);
  events.addEventListener('devices', e => { devices = JSON.parse(e.data).filter(d => d.id !== myId); renderDevices(); });
  events.addEventListener('incoming', e => addIncoming(JSON.parse(e.data)));
  events.onerror = () => renderDevices(true);
}

function renderDevices(offline) {
  const box = $('devices');
  box.textContent = '';
  if (selectedId && !devices.some(d => d.id === selectedId)) selectedId = null;
  if (!selectedId && devices.length === 1) selectedId = devices[0].id;
  if (offline === true && events && events.readyState !== EventSource.OPEN) {
    box.appendChild(el('div', 'empty', 'Lost the connection to the computer running LAN Share. Reconnecting...'));
  } else if (!devices.length) {
    box.appendChild(el('div', 'empty', 'No other devices yet. Open the address above on another device on this Wi-Fi.'));
  }
  for (const d of devices) {
    const card = el('div', 'device' + (d.id === selectedId ? ' selected' : ''));
    card.dataset.id = d.id;
    card.appendChild(el('div', 'icon', ICONS[d.kind] || ICONS.browser));
    card.appendChild(el('div', 'name', d.name));
    card.appendChild(el('div', 'sub', d.url ? 'another computer' : d.kind === 'computer' ? 'computer' : 'browser'));
    card.onclick = () => { selectedId = d.id; renderDevices(); };
    card.addEventListener('dragover', e => { e.preventDefault(); card.classList.add('drop'); });
    card.addEventListener('dragleave', () => card.classList.remove('drop'));
    card.addEventListener('drop', async e => {
      e.preventDefault(); e.stopPropagation(); card.classList.remove('drop');
      document.body.classList.remove('dragging');
      selectedId = d.id; renderDevices();
      sendFiles(d, await filesFromDrop(e.dataTransfer));
    });
    box.appendChild(card);
  }
  $('pickFiles').disabled = $('pickFolder').disabled = !selectedId;
}

$('pickFiles').onclick = () => $('fileInput').click();
$('pickFolder').onclick = () => $('folderInput').click();
$('fileInput').onchange = e => { const f = [...e.target.files]; e.target.value = ''; sendToSelected(f); };
$('folderInput').onchange = e => { const f = [...e.target.files]; e.target.value = ''; sendToSelected(f); };
function sendToSelected(files) { const d = devices.find(x => x.id === selectedId); if (d) sendFiles(d, files); }

// Dropping anywhere on the page sends to the selected device.
document.addEventListener('dragover', e => { e.preventDefault(); document.body.classList.add('dragging'); });
document.addEventListener('dragleave', e => { if (!e.relatedTarget) document.body.classList.remove('dragging'); });
document.addEventListener('drop', async e => {
  e.preventDefault(); document.body.classList.remove('dragging');
  const d = devices.find(x => x.id === selectedId);
  if (!d) { alert('Pick a device to send to first.'); return; }
  sendFiles(d, await filesFromDrop(e.dataTransfer));
});

function readEntry(entry, prefix) {
  return new Promise(resolve => {
    if (entry.isFile) {
      entry.file(f => resolve([{ file: f, path: prefix + f.name }]), () => resolve([]));
    } else if (entry.isDirectory) {
      const reader = entry.createReader(), all = [];
      const next = () => reader.readEntries(async batch => {
        if (!batch.length) resolve((await Promise.all(all.map(c => readEntry(c, prefix + entry.name + '/')))).flat());
        else { all.push(...batch); next(); }
      }, () => resolve([]));
      next();
    } else resolve([]);
  });
}
async function filesFromDrop(dt) {
  const entries = dt.items ? [...dt.items].map(i => i.webkitGetAsEntry && i.webkitGetAsEntry()).filter(Boolean) : [];
  if (!entries.length) return [...dt.files];
  return (await Promise.all(entries.map(en => readEntry(en, '')))).flat();
}

// ---- sending: one file at a time per device, in chunks, resumable ----
const sendQueues = new Map();
function sendFiles(device, files) {
  if (!files.length) return;
  const rows = files.map(item => {
    const file = item.file || item, path = item.path || file.webkitRelativePath || file.name;
    return { file, path, row: addOutgoingRow(path, file.size, device.name) };
  });
  const prev = sendQueues.get(device.id) || Promise.resolve();
  const run = prev.then(async () => { for (const r of rows) await sendOne(device, r); });
  sendQueues.set(device.id, run.catch(() => {}));
}

function addOutgoingRow(path, size, toName) {
  const box = $('outgoing');
  box.querySelector('.empty')?.remove();
  const row = el('div', 'row'), meta = el('div', 'meta');
  meta.appendChild(el('div', 'fname', path));
  const status = el('div', 'info', 'waiting \u00b7 ' + fmtSize(size) + ' \u2192 ' + toName);
  const bar = el('div', 'bar'), fill = el('div');
  bar.appendChild(fill); meta.appendChild(status); meta.appendChild(bar); row.appendChild(meta);
  box.prepend(row);
  return { status, fill, toName };
}

const sleep = ms => new Promise(r => setTimeout(r, ms));
async function api(base, method, path, body, headers) {
  const res = await fetch(base + path, { method, body, headers });
  let data = {};
  try { data = await res.json(); } catch (e) { /* no JSON body */ }
  return { ok: res.ok, status: res.status, data };
}

async function sendOne(device, { file, path, row }) {
  const base = device.url ? device.url.replace(/\/$/, '') : '';
  const label = s => { row.status.textContent = s; };
  try {
    const created = await api(base, 'POST', '/api/transfers',
      JSON.stringify({ to: device.id, name: path, size: file.size, from_name: $('myName').value.trim() || 'a device' }),
      { 'Content-Type': 'application/json' });
    if (!created.ok) throw new Error(created.data.message || created.data.error || ('HTTP ' + created.status));
    const id = created.data.id;
    let offset = created.data.received, lastProgress = Date.now();
    const t0 = Date.now();
    while (offset < file.size) {
      try {
        const res = await api(base, 'PUT', '/api/transfers/' + id + '?offset=' + offset,
          file.slice(offset, Math.min(offset + CHUNK, file.size)));
        if (res.status === 409 && typeof res.data.received === 'number') { offset = res.data.received; continue; }
        if (!res.ok) {
          const err = new Error(res.data.error || ('HTTP ' + res.status));
          err.fatal = res.status === 404 || res.status === 507 || res.status === 403;
          throw err;
        }
        offset = res.data.received;
        lastProgress = Date.now();
      } catch (err) {
        if (err.fatal) throw err;
        // Network hiccup (Wi-Fi blip, phone screen locked, computer busy).
        // Ask the receiver how much really arrived and carry on from there.
        if (Date.now() - lastProgress > RETRY_FOR_MS) throw new Error('connection lost (' + err.message + ')');
        label('connection hiccup, retrying... ' + fmtSize(offset) + ' of ' + fmtSize(file.size));
        await sleep(1500);
        const s = await api(base, 'GET', '/api/transfers/' + id).catch(() => null);
        if (s && s.ok) offset = s.data.received;
        else if (s && s.status === 404) throw new Error('the receiving computer restarted or cancelled');
        continue;
      }
      const secs = (Date.now() - t0) / 1000;
      row.fill.style.width = (100 * offset / file.size) + '%';
      label(fmtSize(offset) + ' of ' + fmtSize(file.size) + ' \u2192 ' + row.toName + (secs > 1 ? ' \u00b7 ' + fmtSize(offset / secs) + '/s' : ''));
    }
    row.fill.style.width = '100%';
    row.status.className = 'info ok';
    label('sent to ' + row.toName + ' \u00b7 ' + fmtSize(file.size));
  } catch (err) {
    row.status.className = 'info bad';
    label('failed: ' + err.message);
  }
}

// ---- receiving ----
const shown = new Set();
function addIncoming(t) {
  if (shown.has(t.id)) return;
  shown.add(t.id);
  const box = $('incoming');
  box.querySelector('.empty')?.remove();
  const row = el('div', 'row'), meta = el('div', 'meta');
  meta.appendChild(el('div', 'fname', t.name));
  meta.appendChild(el('div', 'info', fmtSize(t.size) + ' from ' + t.from_name + (t.saved_as ? ' \u00b7 saved as ' + t.saved_as : '')));
  row.appendChild(meta);
  const save = el('a', 'btn', info.you_are_host ? 'Open' : 'Save');
  save.href = '/api/files/' + encodeURIComponent(t.id);
  save.download = t.name.split('/').pop();
  row.appendChild(save);
  if (!info.you_are_host) {
    const remove = el('button', 'secondary', 'Remove');
    remove.onclick = async () => { await fetch('/api/files/' + encodeURIComponent(t.id), { method: 'DELETE' }); row.remove(); };
    row.appendChild(remove);
  }
  box.prepend(row);
  // Files sent to a phone or another browser wait on the computer until saved;
  // start the download right away so nobody has to remember to tap Save.
  if (!info.you_are_host) save.click();
}

init().catch(err => { $('devices').textContent = 'Could not reach LAN Share: ' + err.message; });
</script>
</body></html>
"""

if __name__ == "__main__":
    main()
