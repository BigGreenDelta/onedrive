#!/usr/bin/env python3
"""Offline regression test: a refused upload is tried again and is reported until it succeeds.

Runs the real client in --monitor mode against a small Microsoft Graph stand-in. Everything
runs inside bubblewrap: no network except its own loopback, a read-only root filesystem and
a temporary HOME, so no account, token or real data can be reached.

Usage: python3 tests/offline_upload_retry.py [path to the onedrive binary] [--keep]
Needs: bwrap, openssl, curl-config (or CA_BUNDLE=<the CA file libcurl reads>). About 6 minutes:
the shortest monitor interval the client accepts is 60 seconds.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DRIVE = "0123456789abcdef"
ROOT = "0123456789ABCDEF!root"
HOSTS = ("graph.microsoft.com", "login.microsoftonline.com")
INTERVAL = 60
MALFORMED = "The provided drive id appears to be malformed, or does not represent a valid drive."


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Graph:
    """One Personal drive held in memory."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.items: dict[str, dict] = {}
        self.content: dict[str, bytes] = {}
        self.changes: list[str] = []  # item ids in the order they changed
        self.requests: list[tuple[float, str, str]] = []
        self.refused: list[tuple[str, str, int]] = []  # method, text in the path, HTTP status
        self.unhandled: list[str] = []
        self.counter = 100
        self.items[ROOT] = {
            "id": ROOT, "name": "root", "root": {}, "folder": {"childCount": 0}, "size": 0,
            "eTag": "root1", "cTag": "root1",
            "fileSystemInfo": {"createdDateTime": now(), "lastModifiedDateTime": now()},
            "parentReference": {"driveId": DRIVE, "driveType": "personal", "id": ROOT, "path": "/drive/root:"},
        }
        self.changes.append(ROOT)

    def put(self, parent: str, name: str, data: bytes | None) -> dict:
        with self.lock:
            item = self.child(parent, name)
            self.counter += 1
            if item is None:
                item = {"id": f"0123456789ABCDEF!{self.counter}", "name": name}
            item.update({
                "eTag": f"e{self.counter}", "cTag": f"c{self.counter}", "size": len(data or b""),
                "fileSystemInfo": {"createdDateTime": now(), "lastModifiedDateTime": now()},
                "parentReference": {"driveId": DRIVE, "driveType": "personal", "id": parent, "path": "/drive/root:"},
            })
            if data is None:
                item["folder"] = {"childCount": 0}
            else:
                item["file"] = {"mimeType": "application/octet-stream",
                                "hashes": {"sha256Hash": hashlib.sha256(data).hexdigest().upper()}}
                self.content[item["id"]] = data
            self.items[item["id"]] = item
            self.changes.append(item["id"])
            return item

    def child(self, parent: str, name: str) -> dict | None:
        for item in self.items.values():
            if item["id"] != ROOT and item["parentReference"]["id"] == parent and item["name"] == name:
                return item
        return None

    def by_path(self, path: str) -> dict | None:
        item = self.items[ROOT]
        for name in [part for part in path.split("/") if part not in ("", ".")]:
            item = self.child(item["id"], name)
            if item is None:
                return None
        return item

    def data(self, path: str) -> bytes | None:
        with self.lock:
            item = self.by_path(path)
            return None if item is None else self.content.get(item["id"])

    def attempts(self, method: str, text: str, since: float = 0) -> list[float]:
        with self.lock:
            return [at for at, verb, path in self.requests if verb == method and text in path and at >= since]


def handler(graph: Graph) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args) -> None:
            pass

        def reply(self, status: int, body: dict | bytes = b"") -> None:
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def error(self, status: int, code: str, message: str) -> None:
            self.reply(status, {"error": {"code": code, "message": message}})

        def body(self) -> bytes:
            if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
                data = b""
                while size := int(self.rfile.readline().split(b";")[0], 16):
                    data += self.rfile.read(size)
                    self.rfile.readline()
                self.rfile.readline()
                return data
            return self.rfile.read(int(self.headers.get("Content-Length") or 0))

        def handle_request(self) -> None:
            url = urllib.parse.urlsplit(self.path)
            path = urllib.parse.unquote(url.path)
            data = self.body()
            with graph.lock:
                graph.requests.append((time.time(), self.command, path))
                self.dispatch(path, url.query, data)

        do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = handle_request

        def dispatch(self, path: str, query: str, data: bytes) -> None:
            for method, text, status in graph.refused:
                if self.command == method and text in path:
                    return self.error(status, "invalidRequest", MALFORMED)
            if self.command == "HEAD":
                return self.reply(200)
            if path.endswith("/oauth2/v2.0/token"):
                return self.reply(200, {"token_type": "bearer", "expires_in": 86400, "access_token": "offline",
                                        "refresh_token": "offline", "scope": "Files.ReadWrite.All"})
            drive = {"id": DRIVE, "driveType": "personal",
                     "quota": {"total": 2**40, "used": 0, "remaining": 2**40, "deleted": 0, "state": "normal"}}
            path = path.removeprefix("/v1.0")
            path = re.sub(r"^/me/drive(?=/|$)", f"/drives/{DRIVE}", path).rstrip("/")
            base = f"/drives/{DRIVE}"
            if path == base:
                return self.reply(200, drive)
            if path == f"{base}/root":
                return self.reply(200, graph.items[ROOT])
            if match := re.fullmatch(rf"{base}/root:/(.*?):?", path):
                item = graph.by_path(match[1])
                return self.reply(200, item) if item else self.error(404, "itemNotFound", "Item not found")
            if match := re.fullmatch(rf"{base}/items/([^/:]+)(.*)", path):
                item, rest = graph.items.get(match[1]), match[2]
                if item is None:
                    return self.error(404, "itemNotFound", "Item not found")
                if rest == "" and self.command == "GET":
                    return self.reply(200, item)
                if rest == "" and self.command == "PATCH":
                    item.update({key: value for key, value in json.loads(data).items() if key != "parentReference"})
                    graph.changes.append(item["id"])
                    return self.reply(200, item)
                if rest == "" and self.command == "DELETE":
                    del graph.items[item["id"]]
                    return self.reply(204)
                if rest == "/delta":
                    start = int(urllib.parse.parse_qs(query).get("token", ["0"])[0])
                    changed = [graph.items[key] for key in dict.fromkeys(graph.changes[start:]) if key in graph.items]
                    link = f"https://graph.microsoft.com/v1.0{base}/items/{ROOT}/delta?token={len(graph.changes)}"
                    return self.reply(200, {"value": changed, "@odata.deltaLink": link})
                if rest == "/children" and self.command == "POST":
                    return self.reply(201, graph.put(item["id"], json.loads(data)["name"], None))
                if rest == "/content" and self.command == "GET":
                    return self.reply(200, graph.content[item["id"]])
                if rest == "/content" and self.command == "PUT":
                    return self.reply(200, graph.put(item["parentReference"]["id"], item["name"], data))
                if (match := re.fullmatch(r":/(.+):/content", rest)) and self.command == "PUT":
                    return self.reply(201, graph.put(item["id"], match[1], data))
            graph.unhandled.append(f"{self.command} {self.path}")
            self.error(404, "itemNotFound", "Item not found")

    return Handler


class Client:
    def __init__(self, binary: str, work: Path) -> None:
        self.binary, self.work = binary, work
        self.confdir, self.sync, self.log = work / "conf", work / "sync", work / "client.log"
        self.confdir.mkdir()
        self.sync.mkdir()
        (self.confdir / "refresh_token").write_text("offline")
        # 'monitor_max_loop' unlocks a monitor interval below 300 seconds. The full scan is
        # off, as only the retry itself may find the file again.
        (self.confdir / "config").write_text("\n".join([
            f'sync_dir = "{self.sync}"', 'monitor_max_loop = "1000"', f'monitor_interval = "{INTERVAL}"',
            'monitor_fullscan_frequency = "0"', 'disable_websocket_support = "true"',
            'disable_version_check = "true"', 'monitor_status = "true"', 'inotify_delay = "5"', ""]))
        self.process: subprocess.Popen | None = None

    def start(self) -> None:
        with self.log.open("ab") as log:
            self.process = subprocess.Popen([self.binary, "--monitor", "--confdir", str(self.confdir)],
                                            stdout=log, stderr=subprocess.STDOUT)

    def stop(self) -> None:
        if self.process is not None:
            self.process.send_signal(signal.SIGTERM)
            self.process.wait(60)
            self.process = None

    def status(self) -> dict:
        try:
            return json.loads((self.confdir / "monitor-status.json").read_text())
        except (OSError, ValueError):
            return {}

    def unresolved(self) -> int:
        return self.status().get("transfers", {}).get("upload_failures_unresolved", -1)

    def cycle(self) -> dict:
        return self.status().get("sync", {}).get("last_cycle", {})

    def cycles(self) -> int:
        """Completed cycles of this client process"""
        process = self.status().get("process", {})
        done = process.get("monitor_loop", 0)
        return done if not process.get("current_cycle_started_at") else done - 1


class Failure(Exception):
    pass


def check(condition: bool, message: str) -> None:
    print(("ok      " if condition else "FAILED  ") + message, flush=True)
    if not condition:
        raise Failure(message)


def wait_for(condition, message: str, timeout: float) -> None:
    end = time.time() + timeout
    while time.time() < end:
        if condition():
            return check(True, message)
        time.sleep(0.2)
    check(False, f"{message} (waited {timeout:.0f} s)")


def next_cycle(client: Client) -> None:
    done = client.cycles()
    end = time.time() + 2 * INTERVAL
    while client.cycles() <= done:
        if time.time() > end:
            raise Failure("the monitor cycle did not complete")
        time.sleep(0.1)


def scenario(client: Client, graph: Graph) -> None:
    docs = graph.put(ROOT, "docs", None)["id"]
    changed = graph.put(docs, "changed.txt", b"online version")["id"]

    client.start()
    wait_for(lambda: client.cycle().get("result") == "success", "first cycle succeeds", 60)
    check((client.sync / "docs/changed.txt").read_bytes() == b"online version", "online file was downloaded")

    print("-- new and changed files are refused")
    graph.refused = [("GET", "/root:/./docs/", 400), ("GET", "/root:/docs/", 400), ("PUT", changed, 403)]
    before = time.time()
    (client.sync / "docs/new.txt").write_bytes(b"new file")
    (client.sync / "docs/removed.txt").write_bytes(b"removed before it could be uploaded")
    (client.sync / "docs/changed.txt").write_bytes(b"local version")
    wait_for(lambda: graph.attempts("GET", "/docs/new.txt", before) and graph.attempts("GET", "/docs/removed.txt", before)
             and graph.attempts("PUT", changed, before), "all three uploads were tried and refused", 40)
    wait_for(lambda: client.unresolved() == 3, "the status counts three failed uploads", 5)

    print("-- every cycle tries once more and keeps reporting the failure")
    lowest = [3]
    watching = True

    def watch() -> None:
        while watching:
            count = client.unresolved()
            lowest[0] = min(lowest[0], count if count >= 0 else lowest[0])
            time.sleep(0.02)

    watcher = threading.Thread(target=watch)
    watcher.start()
    try:
        for _ in range(2):
            before = time.time()
            next_cycle(client)
            for method, text in (("GET", "/docs/new.txt"), ("GET", "/docs/removed.txt"), ("PUT", changed)):
                tries = len(graph.attempts(method, text, before))
                check(tries == 1, f"one try in this cycle for {method} {text.rpartition('/')[2]} ({tries})")
            check(client.cycle().get("result") == "partial_failure", f"cycle result: {client.cycle().get('result')}")
            check(client.cycle().get("upload_failures") == 3, f"cycle upload_failures: {client.cycle().get('upload_failures')}")
    finally:
        watching = False
        watcher.join()
    check(lowest[0] == 3, f"the count never dropped while the files were waiting (lowest {lowest[0]})")

    print("-- a file that is gone no longer counts")
    (client.sync / "docs/removed.txt").unlink()
    next_cycle(client)
    check(client.unresolved() == 2, f"two failed uploads left ({client.unresolved()})")

    print("-- the refusal ends")
    graph.refused = []
    next_cycle(client)
    check(graph.data("docs/new.txt") == b"new file", "the new file was uploaded")
    check(graph.data("docs/changed.txt") == b"local version", "the changed file was uploaded")
    check(client.unresolved() == 0, "no failed uploads left")
    check(client.cycle().get("result") == "success", f"cycle result: {client.cycle().get('result')}")

    print("-- a save that uploads clears an earlier failure at once")
    graph.refused = [("GET", "/docs/again.txt", 400)]
    (client.sync / "docs/again.txt").write_bytes(b"first")
    wait_for(lambda: client.unresolved() == 1, "the refused file is counted", 40)
    graph.refused = []
    (client.sync / "docs/again.txt").write_bytes(b"second")
    wait_for(lambda: graph.data("docs/again.txt") == b"second", "the next save uploads it", 40)
    wait_for(lambda: client.unresolved() == 0, "no failed uploads left", 5)

    print("-- a refused folder does not lose the file in it")
    graph.refused = [("GET", "/root:/./folder", 400), ("GET", "/root:/folder", 400)]
    (client.sync / "folder").mkdir()
    (client.sync / "folder/inside.txt").write_bytes(b"inside")
    wait_for(lambda: client.unresolved() > 0, "the file in the refused folder is counted", 40)
    graph.refused = []
    next_cycle(client)
    check(graph.data("folder/inside.txt") == b"inside", "folder and file were uploaded")
    check(client.unresolved() == 0, "no failed uploads left")

    print("-- renaming the folder does not lose the file that waits in it")
    graph.refused = [("GET", "/folder/waiting.txt", 400), ("GET", "/renamed/waiting.txt", 400)]
    (client.sync / "folder/waiting.txt").write_bytes(b"waiting")
    wait_for(lambda: client.unresolved() == 1, "the refused file is counted", 40)
    (client.sync / "folder").rename(client.sync / "renamed")
    wait_for(lambda: graph.data("renamed/inside.txt") == b"inside", "the folder was renamed online", 40)
    check(client.unresolved() == 1, "the refused file still counts")
    graph.refused = []
    next_cycle(client)
    check(graph.data("renamed/waiting.txt") == b"waiting", "the file was uploaded under its new path")
    check(client.unresolved() == 0, "no failed uploads left")

    print("-- a failed upload survives a restart of the client")
    graph.refused = [("GET", "/docs/restart.txt", 400)]
    (client.sync / "docs/restart.txt").write_bytes(b"restart")
    wait_for(lambda: client.unresolved() == 1, "the refused file is counted", 40)
    client.stop()
    client.start()
    wait_for(lambda: client.cycle().get("result") == "partial_failure", "the first cycle reports the failure", 60)
    check(client.unresolved() == 1, "the refused file is counted again")
    client.stop()
    graph.refused = []
    client.start()
    wait_for(lambda: graph.data("docs/restart.txt") == b"restart", "the first cycle uploads the file", 60)
    wait_for(lambda: client.cycle().get("result") == "success", "the first cycle succeeds", 30)
    check(client.unresolved() == 0, "no failed uploads left")


def inside(binary: str, work: Path) -> int:
    graph = Graph()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(work / "cert.pem", work / "key.pem")
    server = ThreadingHTTPServer(("127.0.0.1", 443), handler(graph))
    server.daemon_threads = True
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    client = Client(binary, work)
    try:
        scenario(client, graph)
    except Failure:
        print("\n--- last status ---\n" + json.dumps(client.status(), indent=2))
        print("--- end of the client log ---\n" + "\n".join(client.log.read_text(errors="replace").splitlines()[-60:]))
        return 1
    finally:
        client.stop()
        if graph.unhandled:
            print("Requests the stand-in does not know:", *sorted(set(graph.unhandled)), sep="\n  ")
    print("PASS")
    return 0


def main() -> int:
    arguments = [argument for argument in sys.argv[1:] if argument != "--keep"]
    if arguments and arguments[0] == "--inside":
        return inside(arguments[1], Path(arguments[2]))

    binary = str(Path(arguments[0] if arguments else Path(__file__).parent.parent / "onedrive").resolve())
    bundle = os.environ.get("CA_BUNDLE") or subprocess.check_output(["curl-config", "--ca"], text=True).strip()
    work = Path(tempfile.mkdtemp(prefix="onedrive-offline-"))
    try:
        # A throwaway certificate for the stand-in; it replaces the CA file inside the sandbox only
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=offline",
                        "-addext", "subjectAltName=" + ",".join(f"DNS:{host}" for host in HOSTS),
                        "-keyout", str(work / "key.pem"), "-out", str(work / "cert.pem")],
                       check=True, capture_output=True)
        (work / "hosts").write_text("127.0.0.1 localhost " + " ".join(HOSTS) + "\n")
        return subprocess.run([
            "bwrap", "--unshare-all", "--unshare-user", "--uid", "0", "--gid", "0", "--cap-add", "CAP_NET_BIND_SERVICE", "--die-with-parent",
            "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/run", "--bind", str(work), str(work),
            "--ro-bind", str(work / "hosts"), "/etc/hosts",
            "--ro-bind", str(work / "cert.pem"), os.path.realpath(bundle),
            "--clearenv", "--setenv", "HOME", str(work), "--setenv", "PATH", "/usr/bin:/bin", "--chdir", str(work),
            sys.executable, "-u", str(Path(__file__).resolve()), "--inside", binary, str(work)]).returncode
    finally:
        if "--keep" in sys.argv:
            print("Kept:", work)
        else:
            shutil.rmtree(work)


if __name__ == "__main__":
    sys.exit(main())
