#!/usr/bin/env python3
"""Offline regression test: a refused upload is tried again and is reported until it succeeds.

Runs the real client in --monitor mode against a small Microsoft Graph stand-in. Everything
runs inside bubblewrap: no network except its own loopback, a read-only root filesystem and
a temporary HOME, so no account, token or real data can be reached.

Usage: python3 tests/offline_upload_retry.py [path to the onedrive binary] [case ...] [--keep]
Needs: bwrap, openssl, curl-config (or CA_BUNDLE=<the CA file libcurl reads>). About 6 minutes:
the shortest monitor interval the client accepts is 60 seconds. The cases run at the same time,
each one with its own client and its own Microsoft Graph stand-in.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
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
        # method, text in the path (or in "path Content-Range" for a fragment), HTTP status.
        # Status 0 drops the connection without an answer.
        self.refused: list[tuple[str, str, int]] = []
        self.deleted: dict[str, dict] = {}
        self.sessions: dict[str, dict] = {}
        self.expire_once = 0
        self.change_etag = False
        self.short_drive_id = False
        self.placeholder = False
        self.keep_placeholder = False
        self.preconditions: list[tuple[str | None, str | None]] = []
        self.on_delta = None
        self.on_expiry = None
        self.unhandled: list[str] = []
        self.counter = 100
        self.items[ROOT] = {
            "id": ROOT, "name": "root", "root": {}, "folder": {"childCount": 0}, "size": 0,
            "eTag": "root1", "cTag": "root1",
            "fileSystemInfo": {"createdDateTime": now(), "lastModifiedDateTime": now()},
            "parentReference": {"driveId": DRIVE, "driveType": "personal", "id": ROOT, "path": "/drive/root:"},
        }
        self.changes.append(ROOT)

    def put(self, parent: str, name: str, data: bytes | None, modified: str | None = None) -> dict:
        with self.lock:
            item = self.child(parent, name)
            self.counter += 1
            if item is None:
                item = {"id": f"0123456789ABCDEF!{self.counter}", "name": name}
            item.update({
                "eTag": f"e{self.counter}", "cTag": f"c{self.counter}", "size": len(data or b""),
                "fileSystemInfo": {"createdDateTime": now(), "lastModifiedDateTime": modified or now()},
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

    def rename(self, key: str, name: str) -> None:
        with self.lock:
            self.counter += 1
            self.items[key].update({"name": name, "eTag": f"e{self.counter}"})
            self.changes.append(key)

    def delete(self, key: str, report_children: bool = True) -> None:
        """Delete an item and all below it. The change feed names the children too, or only the item."""
        with self.lock:
            item = self.items.pop(key)
            self.deleted[key] = {"id": key, "name": item["name"], "parentReference": item["parentReference"],
                                 "deleted": {"state": "deleted"}, **({"file": {}} if "file" in item else {"folder": {}})}
            if report_children or item["parentReference"]["id"] not in self.deleted:
                self.changes.append(key)
            for child in [child for child, value in self.items.items() if value["parentReference"]["id"] == key]:
                self.delete(child, report_children)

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
            # Personal item responses can omit the leading zero of the drive ID (#3072).
            if graph.short_drive_id and isinstance(body, dict) and "parentReference" in body:
                body = {**body, "parentReference": {**body["parentReference"], "driveId": DRIVE[1:]}}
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
                if self.command == method and text in f"{path} {self.headers.get('Content-Range', '')}":
                    if status == 0:
                        self.close_connection = True
                        return self.connection.shutdown(socket.SHUT_RDWR)
                    if status == 403 and path.startswith("/upload/"):
                        return self.error(status, "accessDenied", "Access denied")
                    return self.error(status, "invalidRequest", MALFORMED)
            if self.command == "HEAD":
                return self.reply(200)
            if path.endswith("/oauth2/v2.0/token"):
                return self.reply(200, {"token_type": "bearer", "expires_in": 86400, "access_token": "offline",
                                        "refresh_token": "offline", "scope": "Files.ReadWrite.All"})
            if match := re.fullmatch(r"/upload/(\w+)", path):
                return self.session(match[1], data)
            drive = {"id": DRIVE, "driveType": "personal",
                     "quota": {"total": 2**40, "used": 0, "remaining": 2**40, "deleted": 0, "state": "normal"}}
            path = path.removeprefix("/v1.0")
            path = re.sub(r"^/me/drive(?=/|$)", f"/drives/{DRIVE}", path).rstrip("/")
            base = f"/drives/{DRIVE}"
            if path == base:
                return self.reply(200, drive)
            if path == f"{base}/root" or (graph.short_drive_id and path == f"/drives/{DRIVE[1:]}/root"):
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
                    graph.delete(item["id"])
                    return self.reply(204)
                if rest == "/delta":
                    if graph.on_delta:
                        graph.on_delta()
                        graph.on_delta = None
                    start = int(urllib.parse.parse_qs(query).get("token", ["0"])[0])
                    changed = [graph.items.get(key) or graph.deleted[key] for key in dict.fromkeys(graph.changes[start:])]
                    link = f"https://graph.microsoft.com/v1.0{base}/items/{ROOT}/delta?token={len(graph.changes)}"
                    return self.reply(200, {"value": changed, "@odata.deltaLink": link})
                if rest == "/children" and self.command == "POST":
                    return self.reply(201, graph.put(item["id"], json.loads(data)["name"], None))
                if rest == "/content" and self.command == "GET":
                    return self.reply(200, graph.content[item["id"]])
                if rest == "/content" and self.command == "PUT":
                    return self.reply(200, graph.put(item["parentReference"]["id"], item["name"], data))
                if (match := re.fullmatch(r":/(.+)", rest)) and self.command == "GET":
                    child = graph.child(item["id"], match[1])
                    return self.reply(200, child) if child else self.error(404, "itemNotFound", "Item not found")
                if (match := re.fullmatch(r":/(.+):/createUploadSession", rest)) and self.command == "POST":
                    child = graph.child(item["id"], match[1])
                    supplied = self.headers.get("If-Match")
                    expected = child["eTag"] if child else None
                    graph.preconditions.append((supplied, expected))
                    if supplied is not None and supplied != expected:
                        return self.error(412, "preconditionFailed", "ETag does not match current item's value")
                    if child and json.loads(data)["item"]["@microsoft.graph.conflictBehavior"] == "fail":
                        return self.error(409, "nameAlreadyExists", "Name already exists")
                    if child and graph.change_etag:
                        graph.rename(child["id"], child["name"])
                    if not child and graph.placeholder:
                        child = graph.put(item["id"], match[1], b"")
                    graph.counter += 1
                    key = f"s{graph.counter}"
                    graph.sessions[key] = {"parent": item["id"], "name": match[1], "data": b"",
                                           "modified": json.loads(data)["item"]["fileSystemInfo"]["lastModifiedDateTime"]}
                    if graph.placeholder and child and child["size"] == 0:
                        graph.sessions[key]["placeholder"] = child["id"]
                    return self.reply(200, {"uploadUrl": f"https://graph.microsoft.com/upload/{key}", **self.progress(key)})
                if (match := re.fullmatch(r":/(.+):/content", rest)) and self.command == "PUT":
                    return self.reply(201, graph.put(item["id"], match[1], data))
            graph.unhandled.append(f"{self.command} {self.path}")
            self.error(404, "itemNotFound", "Item not found")

        def progress(self, key: str) -> dict:
            return {"expirationDateTime": "2099-01-01T00:00:00Z",
                    "nextExpectedRanges": [f"{len(graph.sessions[key]['data'])}-"]}

        def session(self, key: str, data: bytes) -> None:
            if key not in graph.sessions:
                return self.error(404, "itemNotFound", "The upload session was not found")
            session = graph.sessions[key]
            if self.command == "GET":
                return self.reply(200, self.progress(key))
            if self.command == "DELETE":
                placeholder = graph.items.get(session.get("placeholder"))
                if placeholder and not graph.keep_placeholder and placeholder["size"] == 0:
                    graph.delete(placeholder["id"])
                del graph.sessions[key]
                return self.reply(204)
            if graph.expire_once:
                status, graph.expire_once = graph.expire_once, 0
                if graph.on_expiry:
                    graph.on_expiry()
                if status == 403:
                    return self.error(403, "accessDenied", "Access denied")
                del graph.sessions[key]
                return self.error(404, "itemNotFound", "The upload session was not found")
            start, total = re.fullmatch(r"bytes (\d+)-\d+/(\d+)", self.headers["Content-Range"]).groups()
            if int(start) != len(session["data"]):
                return self.error(416, "invalidRange", "The fragment does not follow the last one")
            session["data"] += data
            if len(session["data"]) < int(total):
                return self.reply(202, self.progress(key))
            del graph.sessions[key]
            self.reply(201, graph.put(session["parent"], session["name"], session["data"], session["modified"]))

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
        # Otherwise the status of the previous process could be taken for the new one
        (self.confdir / "monitor-status.json").unlink(missing_ok=True)
        with self.log.open("ab") as log:
            self.process = subprocess.Popen([self.binary, "--monitor", "--confdir", str(self.confdir)],
                                            stdout=log, stderr=subprocess.STDOUT)

    def stop(self) -> None:
        if self.process is not None:
            self.process.send_signal(signal.SIGTERM)
            self.process.wait(60)
            self.process = None

    def kill(self) -> None:
        self.process.kill()
        self.process.wait()
        self.process = None

    def session_files(self) -> int:
        return len(list(self.confdir.glob("session_upload.*")))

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


def first_cycle(client: Client) -> None:
    client.start()
    wait_for(lambda: client.cycle().get("result") == "success", "first cycle succeeds", 60)


def case_retry(client: Client, graph: Graph) -> None:
    docs = graph.put(ROOT, "docs", None)["id"]
    changed = graph.put(docs, "changed.txt", b"online version")["id"]

    first_cycle(client)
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


def case_online_rename(client: Client, graph: Graph) -> None:
    """A waiting file keeps waiting when the client moves it to follow an online rename."""
    docs = graph.put(ROOT, "docs", None)["id"]
    changed = graph.put(docs, "changed.txt", b"online version")["id"]
    single = graph.put(ROOT, "single.txt", b"online version")["id"]
    first_cycle(client)

    graph.refused = [("GET", "/new.txt", 400), ("PUT", changed, 403), ("PUT", single, 403)]
    (client.sync / "docs/new.txt").write_bytes(b"new file")
    (client.sync / "docs/changed.txt").write_bytes(b"local version")
    (client.sync / "single.txt").write_bytes(b"local version")
    wait_for(lambda: client.unresolved() == 3, "three refused files are counted", 90)

    print("-- the folder of two files and the third file itself are renamed online")
    graph.rename(docs, "renamed")
    graph.rename(single, "single-renamed.txt")
    wait_for(lambda: (client.sync / "renamed/new.txt").exists() and (client.sync / "single-renamed.txt").exists(),
             "the client applied both renames", 2 * INTERVAL)
    next_cycle(client)
    check(client.unresolved() == 3, f"all three still count ({client.unresolved()})")
    check(client.cycle().get("result") == "partial_failure", f"cycle result: {client.cycle().get('result')}")

    print("-- the refusal ends for the files in the folder")
    graph.refused = [("PUT", single, 403)]
    next_cycle(client)
    check(graph.data("renamed/new.txt") == b"new file", "the new file was uploaded under its new path")
    check(graph.data("renamed/changed.txt") == b"local version", "the changed file was uploaded under its new path")
    check(client.unresolved() == 1, f"the renamed file still counts ({client.unresolved()})")

    print("-- the client restarts and the last refusal ends")
    client.stop()
    graph.refused = []
    client.start()
    wait_for(lambda: graph.data("single-renamed.txt") == b"local version", "the renamed file was uploaded", 60)


def case_backup(client: Client, graph: Graph) -> None:
    """A waiting edit that the client keeps as a safeBackup copy waits under that name."""
    docs = graph.put(ROOT, "docs", None)["id"]
    newer = graph.put(docs, "newer.txt", b"online version")["id"]
    deleted = graph.put(docs, "deleted.txt", b"online version")["id"]
    first_cycle(client)

    def backup(name: str) -> list[str]:
        return [path.name for path in (client.sync / "docs").glob(f"{name}-*-safeBackup-0001.txt")]

    graph.refused = [("PUT", newer, 403), ("PUT", deleted, 403), ("GET", "safeBackup", 400)]
    (client.sync / "docs/newer.txt").write_bytes(b"local edit 1")
    (client.sync / "docs/deleted.txt").write_bytes(b"local edit 2")
    wait_for(lambda: client.unresolved() == 2, "two refused files are counted", 90)

    print("-- one file gets a newer version online, the other one is deleted online")
    graph.put(docs, "newer.txt", b"newer online version", "2099-01-01T00:00:00Z")
    graph.delete(deleted)
    wait_for(lambda: backup("newer") and backup("deleted"), "the client kept both edits as backup copies", 2 * INTERVAL)
    next_cycle(client)
    check(client.unresolved() == 2, f"both edits still count ({client.unresolved()})")
    check(client.cycle().get("result") == "partial_failure", f"cycle result: {client.cycle().get('result')}")

    print("-- the refusal ends")
    graph.refused = []
    next_cycle(client)
    check(graph.data(f"docs/{backup('newer')[0]}") == b"local edit 1", "the first backup copy was uploaded")
    check(graph.data(f"docs/{backup('deleted')[0]}") == b"local edit 2", "the second backup copy was uploaded")
    check(graph.data("docs/newer.txt") == b"newer online version", "the newer online version is still online")
    check((client.sync / "docs/newer.txt").read_bytes() == b"newer online version", "the newer online version is local as well")
    check(graph.data("docs/deleted.txt") is None, "the deleted file stays deleted")
    check(client.unresolved() == 0, "no failed uploads left")


def case_session(client: Client, graph: Graph) -> None:
    """A refused upload session is not resumed later, an interrupted one is."""
    docs = graph.put(ROOT, "docs", None)["id"]
    first_cycle(client)
    old, newer, other = (os.urandom(11_000_000) for _ in range(3))

    print("-- the second fragment of a large file is refused")
    graph.refused = [("PUT", " bytes 10485760-", 400)]
    (client.sync / "docs/large.bin").write_bytes(old)
    wait_for(lambda: client.unresolved() == 1, "the refused file is counted", 90)
    next_cycle(client)
    check(client.unresolved() == 1, "the refused file still counts after another try")
    left_online, left_local = len(graph.sessions), client.session_files()
    graph.refused = []
    next_cycle(client)
    check(graph.data("docs/large.bin") == old, "the file was uploaded once the refusal ended")
    check(client.unresolved() == 0, "no failed uploads left")

    print("-- the file gets a newer version online while the client is stopped")
    client.stop()
    graph.put(docs, "large.bin", newer, "2099-01-01T00:00:00Z")
    first_cycle(client)
    check(graph.data("docs/large.bin") == newer, "the newer version is still online")
    check((client.sync / "docs/large.bin").read_bytes() == newer, "the newer version was downloaded")
    check((left_online, left_local) == (0, 0), f"no refused session was left (online {left_online}, local {left_local})")

    print("-- the connection drops in the middle of an upload, then the client is killed")
    graph.refused = [("PUT", " bytes 10485760-", 0)]
    (client.sync / "docs/other.bin").write_bytes(other)
    wait_for(lambda: len(graph.attempts("PUT", "/upload/")) and any(len(session["data"]) for session in graph.sessions.values()),
             "the first fragment was accepted", 90)
    time.sleep(5)
    check(client.session_files() == 1 and len(graph.sessions) == 1, "the interrupted session is kept")
    client.kill()
    graph.refused = []
    restarted = time.time()
    client.start()
    wait_for(lambda: graph.data("docs/other.bin") == other, "the file was uploaded after the restart", 60)
    check(not graph.attempts("POST", "createUploadSession", restarted), "in the session that was interrupted")


def interrupt_upload(client: Client, graph: Graph, path: Path, local: bytes, replacement: int = 0) -> str:
    graph.refused = [("PUT", " bytes 10485760-", 0)]
    if replacement:
        graph.expire_once = replacement
    path.write_bytes(local)
    wait_for(lambda: len(graph.attempts("PUT", "/upload/")) >= (3 if replacement else 2) or
             any(sent != expected for sent, expected in graph.preconditions), "fragment or precondition response", 60)
    client.kill()
    if replacement:
        check(all(sent == expected for sent, expected in graph.preconditions),
              f"replacement uses the current eTag {graph.preconditions}")
        check(len(graph.attempts("POST", "createUploadSession")) == 2 and len(graph.sessions) == 1,
              "one replacement session superseded the expired URL")
    key, = graph.sessions
    check(graph.sessions[key]["data"] == local[:10485760] and client.session_files() == 1,
          "one fragment and one saved session")
    graph.refused = []
    return key


def case_invalid_directory(client: Client, graph: Graph) -> None:
    siblings = [f"dir{n}" for n in range(8)]
    for name in siblings:
        graph.put(ROOT, name, None)
    first_cycle(client)
    client.stop()
    bad = client.sync / os.fsdecode(b"\xee\xf2\xf7")
    bad.mkdir()
    first_cycle(client)
    for name in siblings:
        (client.sync / name / "file.txt").write_bytes(name.encode())
    wait_for(lambda: all(graph.data(f"{name}/file.txt") == name.encode() for name in siblings),
             "all eight sibling folders uploaded without another restart", 45)
    check(bad.is_dir(), "invalid directory preserved")
    check(client.log.read_bytes().count(b"filename bytes in hex: EEF2F7)") == 1,
          "invalid directory logged once during watch setup")


def case_invalid_name(client: Client, graph: Graph) -> None:
    docs = graph.put(ROOT, "docs", None)["id"]
    first_cycle(client)
    bad = client.sync / "docs" / os.fsdecode(b"\xee\xf2.txt")
    bad.write_bytes(b"local only")
    wait_for(lambda: client.process.poll() is not None or b"invalid UTF-8" in client.log.read_bytes(),
             "monitor handled a non-UTF-8 name", 30)
    check(client.process.poll() is None, "monitor survived the invalid name")
    check(b"EEF22E747874" in client.log.read_bytes(), "log identifies the skipped name by its bytes")
    good = client.sync / "docs/caf\u00e9.txt"
    good.write_bytes(b"valid name")
    wait_for(lambda: graph.data(f"docs/{good.name}") == b"valid name", "later UTF-8 file uploaded", 45)
    check(bad.read_bytes() == b"local only", "invalid name left untouched")
    check([v["name"] for v in graph.items.values() if v["parentReference"]["id"] == docs] == [good.name],
          "only the valid file reached the drive")


def case_damaged(client: Client, graph: Graph, damage: str) -> None:
    docs = graph.put(ROOT, "docs", None)["id"]
    graph.put(docs, "large.bin", b"baseline", "2020-01-01T00:00:00Z")
    first_cycle(client)
    path = client.sync / "docs/large.bin"
    local = os.urandom(11_000_000)
    key = interrupt_upload(client, graph, path, local)
    state, = client.confdir.glob("session_upload.*")
    saved = json.loads(state.read_text())
    damaged = {"list": [], "null": None, "path-int": {**saved, "localPath": 5},
               "path-null": {**saved, "localPath": None}}
    state.write_text(json.dumps(damaged[damage]))
    graph.put(docs, path.name, b"online edit", "2099-01-01T00:00:00Z")
    restart = time.time()
    for attempt in (1, 2):
        client.start()
        wait_for(lambda: client.process.poll() is not None or client.cycle().get("result") == "success",
                 f"startup {attempt} returned a result", 60)
        check(client.process.poll() is None and client.session_files() == 0, "running without damaged session state")
        client.stop()
        check(not graph.attempts("PUT", f"/upload/{key}", restart), "no resumed fragment")
        check(graph.data("docs/large.bin") == path.read_bytes() == b"online edit", "online edit retained")
        backups = list(path.parent.glob("large-*-safeBackup-*.bin"))
        check(len(backups) == 1 and backups[0].read_bytes() == local, "interrupted edit preserved")


def case_expiry_edit(client: Client, graph: Graph, placeholder: bool) -> None:
    """A replacement cannot adopt an edit made while the old URL was in use."""
    docs = graph.put(ROOT, "docs", None)["id"]
    graph.placeholder = placeholder
    if not placeholder:
        graph.put(docs, "large.bin", b"baseline", "2020-01-01T00:00:00Z")
    first_cycle(client)
    # Same size as the baseline. A size-only fallback would overwrite it.
    graph.on_expiry = lambda: graph.put(docs, "large.bin", b"new data", "2099-01-01T00:00:00Z")
    graph.expire_once = 403
    path = client.sync / "docs/large.bin"
    local = os.urandom(11_000_000)
    path.write_bytes(local)
    wait_for(lambda: client.unresolved() == 1 or len(graph.preconditions) > 1, "expiry handled", 45)
    check(len(graph.preconditions) == 1, "no replacement requested over a concurrent edit")
    check(not graph.sessions and not client.session_files(), "expired URL retired")
    check(graph.data("docs/large.bin") == b"new data" and path.read_bytes() == local, "both edits retained")


def case_relocation(client: Client, graph: Graph, interrupted: bool, move: bool) -> None:
    docs = graph.put(ROOT, "docs", None)["id"]
    other = graph.put(ROOT, "other", None)["id"]
    item = graph.put(docs, "large.bin", b"baseline", "2020-01-01T00:00:00Z")
    first_cycle(client)
    path = client.sync / "docs/large.bin"
    if interrupted:
        local = os.urandom(11_000_000)
        key = interrupt_upload(client, graph, path, local)
    else:
        client.stop()
        local = b"offline edit"
        path.write_bytes(local)

    if move:
        item["parentReference"]["id"] = other
    graph.rename(item["id"], "large.bin" if move else "renamed.bin")
    target = "other/large.bin" if move else "docs/renamed.bin"
    restart = time.time()
    first_cycle(client)
    client.stop()
    if interrupted:
        check(not graph.attempts("PUT", f"/upload/{key}", restart) and not graph.sessions and not client.session_files(),
              "interrupted upload retired without writing to the old path")
    check(not path.exists() and graph.data("docs/large.bin") is None, "old path remains absent")
    check(graph.by_path(target)["id"] == item["id"] and (client.sync / target).read_bytes() == local,
          "same online item and local edit at the new path")
    uploaded = graph.data(target) == local
    graph.delete(item["id"])
    first_cycle(client)
    check(uploaded, "edit reached the new path online before the later deletion")
    check(not (client.sync / target).exists() and graph.data(target) is None, "later online deletion applied")
    check(not any(p.is_file() for p in client.sync.rglob("*")), "no spurious local backup or resurrected file")


def case_short_drive(client: Client, graph: Graph, kind: str) -> None:
    docs = graph.put(ROOT, "docs", None)["id"]
    path = client.sync / "docs/large.bin"
    if kind == "existing":
        graph.put(docs, path.name, b"baseline", "2020-01-01T00:00:00Z")
    first_cycle(client)
    graph.placeholder = kind == "placeholder"
    graph.short_drive_id = True
    local = os.urandom(6_000_000)
    path.write_bytes(local)
    wait_for(lambda: graph.data("docs/large.bin") == local or client.unresolved() > 0,
             "monitor attempted the large upload", 45)
    check(graph.data("docs/large.bin") == local, "large file uploaded with a short Personal drive ID")
    check(len(graph.attempts("POST", "createUploadSession")) == 1, "one upload session created")


def case_resume(client: Client, graph: Graph, change: str) -> None:
    """Crash after one accepted fragment, then change the destination while Linux is off."""
    docs = graph.put(ROOT, "docs", None)["id"]
    path = client.sync / "docs/large.bin"
    local = os.urandom(11_000_000)
    online = b"newer online version"
    graph.placeholder = change.startswith("placeholder")
    graph.keep_placeholder = change.startswith("placeholder-stays")
    graph.change_etag = change.startswith("etag")
    if not graph.placeholder and change not in ("created", "new", "bad-404"):
        graph.put(docs, path.name, b"baseline", "2020-01-01T00:00:00Z")
    first_cycle(client)
    replacement = int(change[-3:]) if change.endswith(("-403", "-404")) and change != "bad-404" else 0
    should_resume = replacement or change in ("unchanged", "new", "drive15") or graph.change_etag or graph.placeholder
    key = interrupt_upload(client, graph, path, local, replacement)
    if change == "drive15":
        graph.short_drive_id = True
    elif change == "legacy":
        state, = client.confdir.glob("session_upload.*")
        saved = json.loads(state.read_text())
        saved.pop("targetItemId", None)
        saved.pop("targetETag", None)
        state.write_text(json.dumps(saved))
    elif change in ("error", "bad-404"):
        graph.refused = [("GET", f"/items/{docs}:/large.bin", 400 if change == "error" else 404)]
        graph.put(docs, path.name, online, "2099-01-01T00:00:00Z")
    elif change == "deleted":
        graph.delete(graph.child(docs, path.name)["id"])
    elif not should_resume:
        graph.put(docs, path.name, online, "2099-01-01T00:00:00Z")
    expected = graph.child(docs, path.name)
    identity = (expected["id"], expected["eTag"]) if expected else None
    restart = time.time()
    first_cycle(client)
    resumed = graph.attempts("PUT", f"/upload/{key}", restart)
    check(not graph.sessions and not client.session_files(), "no stale session remains")
    if change in ("changed", "created", "deleted", "error", "bad-404"):
        current = graph.child(docs, path.name)
        check(graph.data("docs/large.bin") == (online if expected else None),
              f"online change survives (extra fragments in old session: {len(resumed)})")
        check(((current["id"], current["eTag"]) if current else None) == identity, "online identity and version preserved")
        check((path.read_bytes() == online) if expected else not path.exists(), "online change applied locally")
        backups = list(path.parent.glob("large-*-safeBackup-*.bin"))
        check(len(backups) == 1 and backups[0].read_bytes() == local, "local edit preserved separately")
    else:
        check(graph.data("docs/large.bin") == local, "local edit uploaded")
    if should_resume:
        check(len(resumed) == 1 and not graph.attempts("POST", "createUploadSession", restart),
              "same session finished with one remaining fragment")
    else:
        check(not resumed and graph.attempts("DELETE", f"/upload/{key}", restart), "old session cancelled without a PUT")


def case_denied(client: Client, graph: Graph) -> None:
    graph.put(ROOT, "docs", None)
    first_cycle(client)
    graph.refused = [("PUT", "/upload/", 403)]
    local = os.urandom(6_000_000)
    (client.sync / "docs/denied.bin").write_bytes(local)
    wait_for(lambda: client.unresolved() == 1 or len(graph.attempts("POST", "createUploadSession")) >= 4,
             "fragment refusals received", 60)
    attempts = len(graph.attempts("POST", "createUploadSession"))
    if attempts > 2:
        client.kill()
    check(attempts <= 2 and client.unresolved() == 1, f"one failure after at most one replacement ({attempts} sessions)")
    next_cycle(client)
    check(client.cycle().get("result") == "partial_failure" and client.cycle().get("upload_failures") == 1,
          "next cycle ends with one failed file")
    check(not graph.sessions and not client.session_files(), "no refused sessions left")
    graph.refused = []
    next_cycle(client)
    check(graph.data("docs/denied.bin") == local and client.unresolved() == 0, "next retry succeeds")


def case_fresh_backup(client: Client, graph: Graph) -> None:
    docs = graph.put(ROOT, "docs", None)["id"]
    names = ("edit", "deleted", "excluded")
    for name in names:
        graph.put(docs, f"{name}.txt", b"baseline", "2020-01-01T00:00:00Z")
    with (client.confdir / "config").open("a") as config:
        config.write('skip_file = "~*|.~*|*.tmp|*.swp|*.partial|excluded-*-safeBackup-*"\n')
    first_cycle(client)

    # Save during the delta request, before the watcher can try the edit under its old name.
    def edit():
        for name in names:
            (client.sync / f"docs/{name}.txt").write_bytes(name.encode())

    graph.on_delta = edit
    graph.delete(graph.child(docs, "deleted.txt")["id"])
    for name in ("edit", "excluded"):
        graph.put(docs, f"{name}.txt", b"online edit", "2099-01-01T00:00:00Z")
    graph.refused = [("GET", "safeBackup", 400)]
    next_cycle(client)
    backups = {}
    for name in names:
        paths = list((client.sync / "docs").glob(f"{name}-*-safeBackup-*.txt"))
        check(len(paths) == 1 and paths[0].read_bytes() == name.encode(), f"{name} preserved")
        backups[name] = f"docs/{paths[0].name}"
    check(client.unresolved() == 2, "only the two included backups count without a previous failure")
    graph.refused = []
    next_cycle(client)
    for name in ("edit", "deleted"):
        check(graph.data(backups[name]) == name.encode(), f"{name} backup uploaded on the next cycle")
    check(client.unresolved() == 0 and graph.data(backups["excluded"]) is None, "excluded backup stays local")
    check(graph.data("docs/edit.txt") == b"online edit", "online change survives")
    check(graph.data("docs/deleted.txt") is None, "online deletion survives")


def case_folder_deleted(client: Client, graph: Graph) -> None:
    """Files that exist only locally survive the online deletion of their folder."""
    folders = {name: graph.put(ROOT, name, None)["id"] for name in ("first", "second")}
    changed = []
    third = graph.put(ROOT, "third", None)["id"]
    graph.put(third, "online.txt", b"online version")
    for folder in folders.values():
        graph.put(folder, "online.txt", b"online version")
        changed.append(graph.put(folder, "changed.txt", b"online version")["id"])
        graph.put(graph.put(folder, "sub", None)["id"], "online.txt", b"online version")
    first_cycle(client)

    # The kept edits are new files once their folder is gone, so refuse them in both forms
    graph.refused = [("GET", "/new.txt", 400), ("GET", "/changed", 400), *(("PUT", key, 403) for key in changed)]
    for name in folders:
        (client.sync / name / "new.txt").write_bytes(b"new file")
        (client.sync / name / "sub/new.txt").write_bytes(b"new file")
        (client.sync / name / "changed.txt").write_bytes(b"local version")
        (client.sync / name / "excluded.tmp").write_bytes(b"never uploaded")
    wait_for(lambda: client.unresolved() == 6, "six refused files are counted", 90)

    print("-- both folders are deleted online, one is reported with its children and one without")
    graph.delete(folders["first"])
    graph.delete(folders["second"], report_children=False)
    wait_for(lambda: not any((client.sync / name / "online.txt").exists() for name in folders),
             "the client applied the deletion", 2 * INTERVAL)
    next_cycle(client)

    def local(name: str) -> dict[str, bytes]:
        return {str(path.relative_to(client.sync / name)): path.read_bytes()
                for path in (client.sync / name).rglob("*") if path.is_file()}

    for name in folders:
        files = local(name)
        print("        local files:", sorted(files))
        check(files.get("new.txt") == b"new file" and files.get("sub/new.txt") == b"new file", f"the new files in '{name}' were kept")
        check(b"local version" in files.values(), f"the local edit in '{name}' was kept")
        check(len(files) == 3, f"everything else in '{name}' was removed")
    check(client.unresolved() == 6, f"all six still count ({client.unresolved()})")

    print("-- the refusal ends")
    graph.refused = []
    next_cycle(client)
    for name in folders:
        for path, data in local(name).items():
            check(graph.data(f"{name}/{path}") == data, f"{name}/{path} was uploaded")
        check(graph.data(f"{name}/online.txt") is None, f"the deleted file in '{name}' stays deleted")
    check(client.unresolved() == 0, "no failed uploads left")

    print("-- a folder with a file name that is not valid UTF-8 is deleted online while the client is stopped")
    client.stop()
    badly_named = os.fsencode(client.sync / "third") + b"/\xee\xf2\xf7\xe5\xf2.txt"
    Path(os.fsdecode(badly_named)).write_bytes(b"local data")
    first_cycle(client)
    client.stop()
    graph.delete(third)
    for start in (1, 2):
        (client.sync / f"start-{start}.txt").write_bytes(b"new file")
        first_cycle(client)
        check(client.process.poll() is None, f"the client still runs after start {start}")
        check(graph.data(f"start-{start}.txt") == b"new file", f"start {start} uploaded a new file")
        check(client.unresolved() == 0, "no failed uploads left")
        client.stop()
    check(os.path.exists(badly_named), "the badly named file was kept")
    check(not (client.sync / "third/online.txt").exists(), "the other file in its folder was removed")


CASES = {
    **{f"drive15-{kind}": lambda client, graph, kind=kind: case_short_drive(client, graph, kind)
       for kind in ("existing", "new", "placeholder")},
    "resume-drive15": lambda client, graph: case_resume(client, graph, "drive15"),
    "retry": case_retry,
    "invalid-directory": case_invalid_directory,
    "invalid-name": case_invalid_name,
    "online-rename": case_online_rename,
    "backup": case_backup,
    "session": case_session,
    **{f"resume-{change}": lambda client, graph, change=change: case_resume(client, graph, change)
       for change in ("changed", "created", "deleted", "unchanged", "new", "error", "bad-404", "legacy",
                      "replace-403", "replace-404", "etag", "etag-403", "etag-404", "placeholder",
                      "placeholder-stays", "placeholder-403", "placeholder-stays-403")},
    **{f"{mode}-{action}": lambda client, graph, mode=mode, action=action:
       case_relocation(client, graph, mode == "resume", action == "move")
       for mode in ("resume", "offline") for action in ("rename", "move")},
    "expiry-edit": lambda client, graph: case_expiry_edit(client, graph, False),
    "expiry-placeholder-edit": lambda client, graph: case_expiry_edit(client, graph, True),
    **{f"damaged-{damage}": lambda client, graph, damage=damage: case_damaged(client, graph, damage)
       for damage in ("list", "null", "path-int", "path-null")},
    "denied": case_denied,
    "fresh-backup": case_fresh_backup,
    "folder-deleted": case_folder_deleted,
}


def inside(binary: str, work: Path, case: str) -> int:
    graph = Graph()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(work / "cert.pem", "/proc/self/fd/0")
    server = ThreadingHTTPServer(("127.0.0.1", 443), handler(graph))
    server.daemon_threads = True
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    client = Client(binary, work)
    try:
        CASES[case](client, graph)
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


def run(binary: str, case: str) -> int:
    bundle = os.environ.get("CA_BUNDLE") or subprocess.check_output(["curl-config", "--ca"], text=True).strip()
    work = Path(tempfile.mkdtemp(prefix="onedrive-offline-"))
    try:
        # Only the public certificate goes in the sandbox. Pipe the temporary key to the server.
        cert = subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=offline",
                        "-addext", "subjectAltName=" + ",".join(f"DNS:{host}" for host in HOSTS),
                        "-keyout", "/dev/stdout", "-out", str(work / "cert.pem")],
                       check=True, capture_output=True)
        (work / "hosts").write_text("127.0.0.1 localhost " + " ".join(HOSTS) + "\n")
        result = subprocess.run([
            "bwrap", "--unshare-all", "--unshare-user", "--uid", "0", "--gid", "0", "--cap-add", "CAP_NET_BIND_SERVICE", "--die-with-parent",
            "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/run", "--bind", str(work), str(work),
            "--ro-bind", str(work / "hosts"), "/etc/hosts",
            "--ro-bind", str(work / "cert.pem"), os.path.realpath(bundle),
            "--clearenv", "--setenv", "HOME", str(work), "--setenv", "PATH", "/usr/bin:/bin", "--chdir", str(work),
            sys.executable, "-u", str(Path(__file__).resolve()), "--inside", binary, str(work), case],
            input=cert.stdout.decode("ascii"), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        print(f"\n=== {case} ===\n{result.stdout}", end="", flush=True)
        return result.returncode
    finally:
        if "--keep" in sys.argv:
            print(f"Kept: {work} ({case})")
        else:
            shutil.rmtree(work)


def main() -> int:
    arguments = [argument for argument in sys.argv[1:] if argument != "--keep"]
    if arguments and arguments[0] == "--inside":
        return inside(arguments[1], Path(arguments[2]), arguments[3])

    cases = [argument for argument in arguments if argument in CASES] or list(CASES)
    paths = [argument for argument in arguments if argument not in CASES]
    binary = str(Path(paths[0] if paths else Path(__file__).parent.parent / "onedrive").resolve())
    with ThreadPoolExecutor(len(cases)) as pool:
        results = dict(zip(cases, pool.map(lambda case: run(binary, case), cases)))
    print("\n" + "\n".join(f"{'PASS' if code == 0 else 'FAILED'}  {case}" for case, code in results.items()))
    return max(results.values())


if __name__ == "__main__":
    sys.exit(main())
