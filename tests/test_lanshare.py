"""
End-to-end tests for lanshare.py. Each test talks to a real server process
over real sockets. Requests from 127.0.0.5 stand in for a phone or another
computer on the Wi-Fi (on Linux the whole 127/8 block is loopback, and the
server treats a connection as "this computer" only when its source address is
the address it arrived on).

Run: python3 -m pytest tests/ -q
"""
import hashlib
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import lanshare  # noqa: E402

PHONE = "127.0.0.5"


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Server:
    def __init__(self, *extra, name="Test Mac"):
        self.dir = Path(tempfile.mkdtemp(prefix="lanshare-test-"))
        self.port = free_port()
        self.proc = subprocess.Popen(
            [sys.executable, str(ROOT / "lanshare.py"), "--port", str(self.port), "--dir", str(self.dir),
             "--name", name, *extra],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.05)
        self.info = self.request("GET", "/api/info")[1]

    def request(self, method, path, body=None, headers=None, source=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20,
                                          source_address=(source, 0) if source else None)
        conn.request(method, path, body=body, headers=headers or {})
        res = conn.getresponse()
        data = res.read()
        conn.close()
        ctype = res.getheader("Content-Type", "")
        return res, (json.loads(data) if "json" in ctype and data else data)

    def stop(self):
        self.proc.terminate()
        try:
            out, _ = self.proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            out = ""
        return out


class EventStream:
    """A device's open page: keeps the device online and collects its events."""

    def __init__(self, server, device_id, name, source=PHONE):
        self.events = []
        self.cond = threading.Condition()
        self.conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=30, source_address=(source, 0))
        q = urllib.parse.urlencode({"id": device_id, "name": name, "os": "ios"})
        self.conn.request("GET", "/api/events?" + q)
        self.res = self.conn.getresponse()
        assert self.res.status == 200
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        event = None
        try:
            for raw in self.res:
                line = raw.decode().rstrip("\n")
                if line.startswith("event: "):
                    event = line[7:]
                elif line.startswith("data: "):
                    with self.cond:
                        self.events.append((event, json.loads(line[6:])))
                        self.cond.notify_all()
        except (OSError, ValueError, AttributeError):
            pass

    def wait_for(self, pred, timeout=10):
        deadline = time.time() + timeout
        with self.cond:
            while True:
                for ev in self.events:
                    if pred(ev):
                        return ev
                left = deadline - time.time()
                if left <= 0:
                    raise AssertionError("event never arrived; got " + repr(self.events[-3:]))
                self.cond.wait(left)

    def close(self):
        try:
            self.res.fp.raw._sock.shutdown(socket.SHUT_RDWR)
        except (OSError, AttributeError):
            pass
        self.conn.close()


@pytest.fixture
def server():
    s = Server("--no-discovery")
    yield s
    s.stop()


def upload(server, to, name, data, chunk=3 * 1024 * 1024, source=PHONE):
    res, t = server.request("POST", "/api/transfers",
                            json.dumps({"to": to, "name": name, "size": len(data), "from_name": "Phone"}),
                            {"Content-Type": "application/json"}, source=source)
    assert res.status == 201, t
    off = 0
    while off < len(data):
        piece = data[off:off + chunk]
        res, body = server.request("PUT", f"/api/transfers/{t['id']}?offset={off}", piece, source=source)
        assert res.status == 200, body
        off = body["received"]
    return t["id"]


def pattern(n, seed=7):
    # deterministic, non-repeating-looking bytes so a misplaced chunk can't hash the same
    h = hashlib.sha256(str(seed).encode()).digest()
    out = bytearray()
    while len(out) < n:
        h = hashlib.sha256(h).digest()
        out += h
    return bytes(out[:n])


# ---- phone -> computer ----

@pytest.mark.parametrize("size", [0, 1, 1000, 3 * 1024 * 1024, 7 * 1024 * 1024 + 13, 40 * 1024 * 1024])
def test_phone_to_computer_sizes(server, size):
    data = pattern(size, seed=size)
    upload(server, server.info["host_id"], f"file-{size}.bin", data)
    saved = server.dir / f"file-{size}.bin"
    assert saved.read_bytes() == data


def test_non_latin_and_odd_names_save_and_download(server):
    name = "फ़ोटो 😀 \"quoted\" résumé.jpg"
    tid = upload(server, server.info["host_id"], name, b"hello")
    saved = list(server.dir.glob("*.jpg"))
    assert len(saved) == 1 and saved[0].read_bytes() == b"hello"
    res, body = server.request("GET", f"/api/files/{tid}", source=PHONE)
    assert res.status == 200 and body == b"hello"
    cd = res.getheader("Content-Disposition")
    assert "filename*=UTF-8''" in cd
    assert urllib.parse.unquote(cd.split("filename*=UTF-8''")[1]) == saved[0].name


def test_path_traversal_stays_inside_folder(server):
    upload(server, server.info["host_id"], "../../../../tmp/evil.txt", b"x")
    upload(server, server.info["host_id"], "..\\..\\win.txt", b"y")
    assert (server.dir / "tmp" / "evil.txt").read_bytes() == b"x"
    assert (server.dir / "win.txt").read_bytes() == b"y"
    assert not Path("/tmp/evil.txt").exists() or Path("/tmp/evil.txt").read_bytes() != b"x"


def test_folder_structure_kept(server):
    upload(server, server.info["host_id"], "Holiday/day1/a.jpg", b"a")
    upload(server, server.info["host_id"], "Holiday/day2/b.jpg", b"b")
    assert (server.dir / "Holiday" / "day1" / "a.jpg").read_bytes() == b"a"
    assert (server.dir / "Holiday" / "day2" / "b.jpg").read_bytes() == b"b"


def test_same_name_twice_does_not_overwrite(server):
    upload(server, server.info["host_id"], "image.jpg", b"one")
    upload(server, server.info["host_id"], "image.jpg", b"two")
    assert (server.dir / "image.jpg").read_bytes() == b"one"
    assert (server.dir / "image (1).jpg").read_bytes() == b"two"


def test_cut_off_upload_is_never_saved_as_complete_and_resumes(server):
    data = pattern(5 * 1024 * 1024, seed=99)
    res, t = server.request("POST", "/api/transfers",
                            json.dumps({"to": server.info["host_id"], "name": "video.mp4", "size": len(data)}),
                            {"Content-Type": "application/json"}, source=PHONE)
    # Claim the whole file in one request, send only 1.5 MB, then drop the connection
    sock = socket.create_connection(("127.0.0.1", server.port), source_address=(PHONE, 0))
    sock.sendall(f"PUT /api/transfers/{t['id']}?offset=0 HTTP/1.1\r\nHost: x\r\n"
                 f"Content-Length: {len(data)}\r\n\r\n".encode() + data[:1536 * 1024])
    time.sleep(0.3)
    sock.close()
    time.sleep(0.3)
    assert not (server.dir / "video.mp4").exists()
    res, status = server.request("GET", f"/api/transfers/{t['id']}", source=PHONE)
    assert status["status"] == "uploading"
    got = status["received"]
    assert 0 < got <= 1536 * 1024
    # A stale retry from offset 0 is refused with the real offset...
    res, body = server.request("PUT", f"/api/transfers/{t['id']}?offset=0", data[:1024], source=PHONE)
    assert res.status == 409 and body["received"] == got
    # ...and resuming from there completes it byte for byte.
    res, body = server.request("PUT", f"/api/transfers/{t['id']}?offset={got}", data[got:], source=PHONE)
    assert res.status == 200 and body["status"] == "complete"
    assert (server.dir / "video.mp4").read_bytes() == data


def test_overflowing_chunk_rejected(server):
    res, t = server.request("POST", "/api/transfers",
                            json.dumps({"to": server.info["host_id"], "name": "a", "size": 10}),
                            {"Content-Type": "application/json"}, source=PHONE)
    res, body = server.request("PUT", f"/api/transfers/{t['id']}?offset=0", b"x" * 11, source=PHONE)
    assert res.status == 409
    assert not (server.dir / "a").exists()


# ---- computer -> phone, phone -> phone ----

def test_send_to_a_phone_page_and_download_with_resume(server):
    phone = EventStream(server, "b-phone1", "Akhil's iPhone")
    try:
        # computer (localhost) sees the phone in its device list
        comp = EventStream(server, server.info["host_id"], "host", source="127.0.0.1")
        comp.wait_for(lambda e: e[0] == "devices" and any(d["id"] == "b-phone1" for d in e[1]))
        data = pattern(9 * 1024 * 1024 + 5, seed=3)
        tid = upload(server, "b-phone1", "Report 2026.pdf", data, source="127.0.0.1")
        ev = phone.wait_for(lambda e: e[0] == "incoming")
        assert ev[1]["id"] == tid and ev[1]["name"] == "Report 2026.pdf" and ev[1]["size"] == len(data)
        res, body = server.request("GET", f"/api/files/{tid}", source=PHONE)
        assert res.status == 200 and body == data
        # a phone that lost the download half way picks it up with a Range request
        res, body = server.request("GET", f"/api/files/{tid}", headers={"Range": "bytes=4000000-"}, source=PHONE)
        assert res.status == 206 and body == data[4000000:]
        assert res.getheader("Content-Range") == f"bytes 4000000-{len(data) - 1}/{len(data)}"
        # the file waits in the inbox, not in the computer's received folder
        assert not (server.dir / "Report 2026.pdf").exists()
        server.request("DELETE", f"/api/files/{tid}", source=PHONE)
        res, _ = server.request("GET", f"/api/files/{tid}", source=PHONE)
        assert res.status == 404
        comp.close()
    finally:
        phone.close()


def test_file_sent_while_page_closed_is_offered_when_it_reopens(server):
    phone = EventStream(server, "b-phone2", "Pixel")
    tid = upload(server, "b-phone2", "late.txt", b"later", source="127.0.0.1")
    phone.close()
    time.sleep(0.3)
    again = EventStream(server, "b-phone2", "Pixel")
    try:
        ev = again.wait_for(lambda e: e[0] == "incoming")
        assert ev[1]["id"] == tid
    finally:
        again.close()


def test_cannot_send_to_device_that_is_not_there(server):
    res, body = server.request("POST", "/api/transfers",
                               json.dumps({"to": "b-nobody", "name": "x", "size": 1}),
                               {"Content-Type": "application/json"}, source=PHONE)
    assert res.status == 404


def test_only_this_computer_can_listen_as_the_computer(server):
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5, source_address=(PHONE, 0))
    conn.request("GET", "/api/events?id=" + server.info["host_id"])
    assert conn.getresponse().status == 403


def test_info_tells_pages_who_they_are(server):
    assert server.info["you_are_host"] is True
    res, info = server.request("GET", "/api/info", source=PHONE)
    assert info["you_are_host"] is False


# ---- local only ----

def test_address_classification():
    for ip in ["192.168.1.20", "10.0.0.5", "172.16.4.4", "169.254.3.3", "127.0.0.1", "fe80::1", "::1",
               "::ffff:192.168.0.9", "fd12::1"]:
        assert lanshare.is_local_address(ip), ip
    for ip in ["8.8.8.8", "100.64.0.1", "192.0.2.2", "2001:4860::8888", "not-an-ip"]:
        assert not lanshare.is_local_address(ip), ip


def test_devices_from_other_networks_are_refused(server):
    # This container's own non-loopback address is in 192.0.2.0/24, a range
    # that is not a local network, so it stands in for an outside device.
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("8.8.8.8", 80))   # sends nothing, just picks the outward interface
        outside = probe.getsockname()[0]
    except OSError:
        outside = None
    finally:
        probe.close()
    if not outside or lanshare.is_local_address(outside):
        pytest.skip("this machine has no non-local address to test from")
    res, body = server.request("GET", "/api/info", source=outside)
    assert res.status == 403 and body["error"] == "different_network"


def test_cors_only_for_pages_on_the_local_network(server):
    res, _ = server.request("OPTIONS", "/api/transfers", headers={
        "Origin": "http://192.168.1.7:8000", "Access-Control-Request-Method": "PUT",
        "Access-Control-Request-Private-Network": "true"})
    assert res.getheader("Access-Control-Allow-Origin") == "http://192.168.1.7:8000"
    assert res.getheader("Access-Control-Allow-Private-Network") == "true"
    res, _ = server.request("OPTIONS", "/api/transfers", headers={"Origin": "https://some-website.com"})
    assert res.getheader("Access-Control-Allow-Origin") is None


# ---- computers find each other ----

def test_two_computers_find_each_other():
    dport = free_port()
    args = ("--discovery-port", str(dport), "--discovery-target", "127.255.255.255")
    a = Server(*args, name="Studio Mac")
    b = Server(*args, name="Office PC")
    try:
        watch = EventStream(a, "b-watch", "watcher")
        ev = watch.wait_for(lambda e: e[0] == "devices" and any(d["name"] == "Office PC" for d in e[1]), timeout=10)
        office = next(d for d in ev[1] if d["name"] == "Office PC")
        assert office["url"] == f"http://127.0.0.1:{b.port}" and office["id"] == b.info["host_id"]
        # a browser on A's page sends straight to B
        data = pattern(2 * 1024 * 1024, seed=11)
        upload(b, office["id"], "from-studio.bin", data)
        assert (b.dir / "from-studio.bin").read_bytes() == data
        # B disappears from A's list soon after it stops
        b.stop()
        watch.wait_for(lambda e: e[0] == "devices" and not any(d["name"] == "Office PC" for d in e[1])
                       and any(d["name"] == "Studio Mac" for d in e[1]), timeout=15)
        watch.close()
    finally:
        a.stop()
        b.stop()


def test_leftover_partial_files_cleared_on_start():
    d = Path(tempfile.mkdtemp())
    (d / ".lanshare-tmp").mkdir()
    (d / ".lanshare-tmp" / "old.part").write_bytes(b"junk")
    s = Server("--no-discovery")
    s.stop()
    s2 = subprocess.run([sys.executable, "-c",
                         f"import sys; sys.path.insert(0, {str(ROOT)!r}); import lanshare; "
                         f"from pathlib import Path; lanshare.Hub(Path({str(d)!r}), 'x', 1)"])
    assert s2.returncode == 0
    assert not (d / ".lanshare-tmp" / "old.part").exists()
    assert (d / ".lanshare-id").exists()


def test_safe_names():
    assert lanshare.safe_relative_path("a/../b/./c.txt") == ["a", "b", "c.txt"]
    assert lanshare.safe_relative_path("CON.txt") == ["_CON.txt"]
    assert lanshare.safe_relative_path('we<i>rd:"name"?.txt') == ["we_i_rd__name__.txt"]
    assert lanshare.safe_relative_path("") == ["file"]
    assert lanshare.safe_relative_path("...") == ["file"]
