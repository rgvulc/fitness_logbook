#!/usr/bin/env python3
"""Local, revision-safe server for the Logbook application."""

from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
import threading
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

APP_VERSION = 3
MAX_BODY = 10 * 1024 * 1024
LOOPBACK_NAMES = {"localhost", "127.0.0.1", "[::1]", "::1"}
DATE_RE = re.compile(r"^\d{8}$")


class DataError(ValueError):
    pass


def finite_number(value, *, nullable=False):
    if value is None and nullable:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DataError("expected a number")
    if not (-1e308 < float(value) < 1e308):
        raise DataError("number must be finite")
    return value


def valid_date(value: str) -> bool:
    if not isinstance(value, str) or not DATE_RE.match(value):
        return False
    try:
        datetime.strptime(value, "%Y%m%d")
        return True
    except ValueError:
        return False


def canonicalize(raw: object, *, next_rev: int | None = None) -> dict:
    if not isinstance(raw, dict):
        raise DataError("document must be an object")
    if raw.get("app") != "logbook":
        raise DataError("not a Logbook document")
    if raw.get("version") != APP_VERSION:
        raise DataError(f"unsupported schema version; expected {APP_VERSION}")
    prefs = raw.get("prefs", {})
    if not isinstance(prefs, dict):
        raise DataError("prefs must be an object")
    theme = prefs.get("theme", "auto")
    if theme not in {"light", "dark", "auto"}:
        raise DataError("invalid theme preference")
    dash = prefs.get("dash", {})
    if not isinstance(dash, dict):
        raise DataError("dash preference must be an object")
    op = dash.get("op", "localmax")
    ax = dash.get("ax", "w")
    op2 = dash.get("op2", "localmax")
    ax2 = dash.get("ax2", "r")
    if op not in {"max", "min", "localmax", "localmin"} or op2 not in {"max", "min", "localmax", "localmin"} or ax not in {"w", "r"} or ax2 not in {"w", "r"}:
        raise DataError("invalid exercise dashboard preference")
    chart_range = dash.get("range", {"mode": "all"})
    if not isinstance(chart_range, dict) or chart_range.get("mode", "all") not in {"all", "30", "90", "365", "custom"}:
        raise DataError("invalid chart range preference")
    range_mode = chart_range.get("mode", "all")
    range_pref = {"mode": range_mode}
    if range_mode == "custom":
        range_from, range_to = chart_range.get("from"), chart_range.get("to")
        if not valid_date(range_from) or not valid_date(range_to) or range_from > range_to:
            raise DataError("invalid custom chart range")
        range_pref.update({"from": range_from, "to": range_to})

    days_in = raw.get("days", [])
    if not isinstance(days_in, list):
        raise DataError("days must be an array")
    seen = set()
    days = []
    for source_day in days_in:
        if not isinstance(source_day, dict) or not valid_date(source_day.get("date")):
            raise DataError("every day requires a valid YYYYMMDD date")
        date = source_day["date"]
        if date in seen:
            raise DataError(f"duplicate date: {date}")
        seen.add(date)
        day = {"date": date, "weight": finite_number(source_day.get("weight"), nullable=True)}

        foods = source_day.get("food", [])
        if not isinstance(foods, list):
            raise DataError("food must be an array")
        day["food"] = []
        for source_food in foods:
            if not isinstance(source_food, dict):
                raise DataError("food row must be an object")
            name = str(source_food.get("name", "")).strip()
            macro_values = {}
            for key in ("cal", "protein", "carbs", "fat", "fiber"):
                if key in source_food:
                    macro_values[key] = finite_number(source_food[key])
            scale = finite_number(source_food.get("scale", 1))
            if name or macro_values:
                day["food"].append({"name": name, "scale": scale, **macro_values})

        exercises = source_day.get("ex", [])
        if not isinstance(exercises, list):
            raise DataError("ex must be an array")
        day["ex"] = []
        for source_ex in exercises:
            if not isinstance(source_ex, dict):
                raise DataError("exercise row must be an object")
            name = str(source_ex.get("name", "")).strip()
            source_sets = source_ex.get("sets", [])
            if not isinstance(source_sets, list):
                raise DataError("exercise sets must be an array")
            sets = []
            for source_set in source_sets:
                if not isinstance(source_set, dict):
                    raise DataError("set must be an object")
                has_w, has_r = "w" in source_set, "r" in source_set
                if not has_w and not has_r:
                    continue
                item = {}
                if has_w:
                    item["w"] = finite_number(source_set["w"])
                if has_r:
                    item["r"] = finite_number(source_set["r"])
                sets.append(item)
            if name or sets:
                day["ex"].append({"name": name, "sets": sets})

        notes = source_day.get("notes", [])
        if not isinstance(notes, list):
            raise DataError("notes must be an array")
        day["notes"] = [str(note).strip() for note in notes if str(note).strip()]
        days.append(day)

    days.sort(key=lambda d: d["date"])
    rev = next_rev if next_rev is not None else raw.get("rev", 0)
    if isinstance(rev, bool) or not isinstance(rev, int) or rev < 0:
        raise DataError("rev must be a non-negative integer")
    return {
        "app": "logbook",
        "version": APP_VERSION,
        "rev": rev,
        "saved": raw.get("saved"),
        "prefs": {
            "theme": theme,
            "dash": {"ex": str(dash.get("ex", "")), "op": op, "ax": ax, "ex2": str(dash.get("ex2", "")), "op2": op2, "ax2": ax2, "range": range_pref},
        },
        "days": days,
    }


class LogbookServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, handler, root: Path, data_path: Path, allow_remote: bool):
        super().__init__(address, handler)
        self.root = root
        self.data_path = data_path
        self.allow_remote = allow_remote
        self.write_lock = threading.Lock()

    def read_document(self) -> tuple[dict, bytes]:
        payload = self.data_path.read_bytes()
        try:
            raw = json.loads(payload)
            document = canonicalize(raw)
        except (json.JSONDecodeError, UnicodeDecodeError, DataError) as exc:
            raise DataError(f"data file is corrupt or incompatible: {exc}") from exc
        return document, payload

    def maybe_backup(self, current_bytes: bytes):
        backup_dir = self.data_path.parent / "backups"
        stamp = datetime.now().astimezone().strftime("%Y%m%d")
        backup_dir.mkdir(parents=True, exist_ok=True)
        if any(backup_dir.glob(f"logbook-{stamp}-*.json")):
            return
        name = f"logbook-{stamp}-{datetime.now().astimezone():%H%M%S}-rev.json"
        target = backup_dir / name
        fd, temp_name = tempfile.mkstemp(prefix=".backup-", suffix=".tmp", dir=backup_dir)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(current_bytes)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, target)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)
        backups = sorted(backup_dir.glob("logbook-*.json"), key=lambda p: p.stat().st_mtime)
        for old in backups[:-60]:
            old.unlink()

    def write_document(self, document: dict):
        payload = (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        self.data_path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=".logbook-", suffix=".tmp", dir=self.data_path.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, self.data_path)
            if hasattr(os, "O_DIRECTORY"):
                dir_fd = os.open(self.data_path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)


class Handler(BaseHTTPRequestHandler):
    server: LogbookServer

    def log_message(self, fmt, *args):
        print(f"[{self.log_date_time_string()}] {fmt % args}")

    def host_allowed(self) -> bool:
        if self.server.allow_remote:
            return True
        host = self.headers.get("Host", "").rsplit(":", 1)[0].lower()
        if self.headers.get("Host", "").startswith("["):
            host = self.headers.get("Host", "").split("]", 1)[0] + "]"
        return host in LOOPBACK_NAMES

    def send_bytes(self, status, body: bytes, content_type: str, headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_json(self, status, value, headers=None):
        self.send_bytes(status, json.dumps(value).encode("utf-8"), "application/json; charset=utf-8", headers)

    def route(self):
        return urlsplit(self.path).path

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        if not self.host_allowed():
            self.send_json(HTTPStatus.FORBIDDEN, {"error": "invalid Host header"})
            return
        path = self.route()
        if path == "/":
            try:
                body = (self.server.root / "logbook.html").read_bytes()
            except OSError as exc:
                self.send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
                return
            self.send_bytes(HTTPStatus.OK, body, "text/html; charset=utf-8")
            return
        if path == "/logbook.json":
            if not self.server.data_path.exists():
                self.send_json(HTTPStatus.NOT_FOUND, {"error": "no logbook yet"}, {"ETag": '"0"'})
                return
            try:
                document, _ = self.server.read_document()
            except (OSError, DataError) as exc:
                self.send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
                return
            self.send_json(HTTPStatus.OK, document, {"ETag": f'"{document["rev"]}"'})
            return
        self.send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_PUT(self):
        if not self.host_allowed():
            self.send_json(HTTPStatus.FORBIDDEN, {"error": "invalid Host header"})
            return
        if self.route() != "/logbook.json":
            self.send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY:
            self.send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "invalid request size"})
            return
        try:
            raw = json.loads(self.rfile.read(length))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": f"invalid JSON: {exc}"})
            return

        with self.server.write_lock:
            if self.server.data_path.exists():
                try:
                    current, current_bytes = self.server.read_document()
                except (OSError, DataError) as exc:
                    self.send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
                    return
            else:
                current, current_bytes = None, b""
            current_rev = current["rev"] if current else 0
            if self.headers.get("If-Match") != f'"{current_rev}"':
                self.send_json(HTTPStatus.CONFLICT, {"error": "revision conflict", "document": current, "rev": current_rev}, {"ETag": f'"{current_rev}"'})
                return
            try:
                document = canonicalize(raw, next_rev=current_rev + 1)
                document["saved"] = datetime.now().astimezone().isoformat(timespec="seconds")
                if current is not None:
                    self.server.maybe_backup(current_bytes)
                self.server.write_document(document)
            except (OSError, DataError) as exc:
                status = HTTPStatus.BAD_REQUEST if isinstance(exc, DataError) else HTTPStatus.INTERNAL_SERVER_ERROR
                self.send_json(status, {"error": str(exc)})
                return
        self.send_json(HTTPStatus.OK, document, {"ETag": f'"{document["rev"]}"'})


def main():
    parser = argparse.ArgumentParser(description="Serve the local Logbook application")
    parser.add_argument("--host", default="127.0.0.1", help="bind host (use 0.0.0.0 for LAN access; there is no authentication)")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--data", type=Path, help="JSON data path (default: logbook.json beside this script)")
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    data_path = (args.data or root / "logbook.json").resolve()
    allow_remote = args.host not in {"127.0.0.1", "localhost", "::1"}
    server = LogbookServer((args.host, args.port), Handler, root, data_path, allow_remote)
    print(f"Logbook: http://{args.host}:{args.port}/")
    if allow_remote:
        print("WARNING: remote access is enabled without authentication.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
