"""Local dashboard server for token-usage (stdlib only, loopback-bound)."""
from __future__ import annotations

import json
import mimetypes
import secrets
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from usage_report import build_payload

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
STATIC_FILES = {"index.html", "app.js", "style.css"}
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
PRESET_SINCE = {"today", "yesterday", "week", "month", "year", "last-year", "7d", "30d", "14d", "90d"}


def _int_or_none(value):
    if value in (None, ""):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _time_bound(raw: str, is_until: bool = False):
    """Parse preset / YYYY-MM-DD / ISO / epoch-ms query values without raising."""
    if not raw:
        return None
    text = raw.strip()
    try:
        if text.isdigit():
            return int(text)
        from token_usage import parse_bound
        return parse_bound(text, is_until=is_until)
    except (Exception, SystemExit):
        return None


def filters_from_query(qs: dict, include_q: bool = True) -> dict:
    get = lambda k: (qs.get(k) or [""])[0].strip()
    filters = {"bridge_policy": get("bridge_policy") or "dedupe"}
    if filters["bridge_policy"] not in ("dedupe", "count", "exclude"):
        filters["bridge_policy"] = "dedupe"
    since = _time_bound(get("since"))
    until = _time_bound(get("until"), is_until=True)
    if since is not None:
        filters["since"] = since
    if until is not None:
        filters["until"] = until
    for key, param in (("clients", "client"), ("models", "model"), ("projects", "project_path")):
        raw = qs.get(param) or qs.get(key) or []
        values = []
        for item in raw:
            if key == "projects":
                values.append(item)
            else:
                values.extend(v.strip() for v in item.split(",") if v.strip())
        if values:
            filters[key] = values
    if get("missing_model") == "1":
        filters["models"] = [""]
    if get("missing_project") == "1":
        filters["projects"] = [""]
    project_like = get("project_like")
    if project_like:
        filters["project_like"] = project_like
    return filters


class UpdateBus:
    """Fan-out turn-boundary updates to open dashboard pages over SSE."""

    def __init__(self):
        self._cond = threading.Condition()
        self._version = 0
        self._last = None

    @property
    def version(self) -> int:
        with self._cond:
            return self._version

    def publish(self, stats: dict) -> int:
        with self._cond:
            self._version += 1
            self._last = dict(stats or {})
            self._cond.notify_all()
            return self._version

    def wait(self, since: int, timeout: float):
        with self._cond:
            if self._version == since:
                self._cond.wait(timeout)
            return self._version, self._last


class WebContext:
    def __init__(self, store, token: str, interval: float = 3.0):
        self.store = store
        self.token = token
        self.lock = threading.Lock()
        self.bus = UpdateBus()
        self.watch_enabled = False
        self.watch_interval = float(interval)
        self.meta_cache = None


def _handler(ctx: WebContext):
    class Handler(BaseHTTPRequestHandler):
        server_version = "TechneTokenUsage/1.0"
        protocol_version = "HTTP/1.1"
        disable_nagle_algorithm = True

        def log_message(self, fmt, *args):  # keep the console quiet
            pass

        def _host_ok(self) -> bool:
            host = (self.headers.get("Host") or "").strip().lower()
            if host.startswith("["):
                name, _, rest = host.partition("]")
                hostname, port = name.strip("[]"), rest.lstrip(":")
            elif ":" in host:
                hostname, _, port = host.rpartition(":")
            else:
                hostname, port = host, ""
            server_port = self.server.server_address[1]
            return hostname in LOOPBACK_HOSTS and port == str(server_port)

        def _send(self, code: int, body: bytes, content_type: str, extra_headers=None):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; "
                "frame-ancestors 'none'",
            )
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, data, code: int = 200):
            self._send(code, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def _events(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            version = ctx.bus.version
            try:
                self.wfile.write(b"retry: 2000\n\n")
                self.wfile.flush()
                while True:
                    current, stats = ctx.bus.wait(version, timeout=15.0)
                    if current != version:
                        version = current
                        summary = {k: (stats or {}).get(k, 0) for k in
                                   ("files_updated", "calls_written", "files_removed")}
                        payload = json.dumps({"version": version, "stats": summary}, ensure_ascii=False)
                        chunk = "event: update\ndata: %s\n\n" % payload
                    else:
                        chunk = ": ping\n\n"
                    self.wfile.write(chunk.encode("utf-8"))
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                return

        def do_GET(self):
            if not self._host_ok():
                return self._json({"error": "forbidden host"}, 403)
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            try:
                if path in ("/", "/index.html"):
                    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
                    return self._send(200, html.replace("__TECHNE_TOKEN__", ctx.token).encode("utf-8"),
                                      "text/html; charset=utf-8")
                if path in ("/app.js", "/style.css"):
                    ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
                    return self._send(200, (WEB_DIR / path.lstrip("/")).read_bytes(), ctype + "; charset=utf-8")
                if path == "/api/meta":
                    with ctx.lock:
                        if ctx.meta_cache is None:
                            ctx.meta_cache = ctx.store.facets()
                        meta = dict(ctx.meta_cache)
                    meta["watch"] = {"enabled": ctx.watch_enabled, "interval": ctx.watch_interval}
                    return self._json(meta)
                if path == "/api/events":
                    return self._events()
                if path == "/api/skills":
                    from usage_skills import analyze
                    with ctx.lock:
                        rows = analyze(ctx.store, filters_from_query(qs), (qs.get("skill") or [""])[0])
                    return self._json({"skills": rows})
                if path == "/api/report":
                    filters = filters_from_query(qs)
                    get = lambda k: (qs.get(k) or [""])[0].strip()
                    q = get("q")
                    limit = _int_or_none(get("limit")) or 50
                    offset = _int_or_none(get("offset")) or 0
                    sort = get("sort") or "total"
                    with ctx.lock:
                        payload = build_payload(
                            ctx.store, filters, conv_limit=limit, conv_offset=offset,
                            conv_sort=sort, conv_query=q, include_agent=False,
                        )
                    return self._json(payload)
                if path == "/api/conversation":
                    get = lambda k: (qs.get(k) or [""])[0].strip()
                    client, conv = get("client"), get("id")
                    if not client or not conv:
                        return self._json({"error": "missing client or id"}, 400)
                    filters = filters_from_query(qs)
                    with ctx.lock:
                        detail = ctx.store.conversation_detail(client, conv, filters)
                    return self._json(detail)
                if path == "/api/export.csv":
                    filters = filters_from_query(qs)
                    q = (qs.get("q") or [""])[0].strip()
                    sort = (qs.get("sort") or ["total"])[0].strip()
                    with ctx.lock:
                        rows = ctx.store.conversations(filters, limit=100000, query=q, sort=sort)
                    return self._send(
                        200, _to_csv(rows).encode("utf-8-sig"), "text/csv; charset=utf-8",
                        {"Content-Disposition": 'attachment; filename="token-usage-conversations.csv"'},
                    )
                return self._json({"error": "not found"}, 404)
            except Exception as exc:
                return self._json({"error": type(exc).__name__}, 500)

        def do_POST(self):
            if not self._host_ok():
                return self._json({"error": "forbidden host"}, 403)
            origin = self.headers.get("Origin")
            if origin:
                o = urlparse(origin)
                try:
                    o_port = o.port
                except ValueError:
                    o_port = None
                if (o.hostname or "").lower() not in LOOPBACK_HOSTS or o_port != self.server.server_address[1]:
                    return self._json({"error": "forbidden origin"}, 403)
            parsed = urlparse(self.path)
            if parsed.path != "/api/sync":
                return self._json({"error": "not found"}, 404)
            if self.headers.get("X-Techne-Token") != ctx.token:
                return self._json({"error": "invalid token"}, 403)
            try:
                from usage_sync import run_sync
                stats = run_sync(ctx.store, lock=ctx.lock)
                if stats.get("changed"):
                    ctx.meta_cache = None
                with ctx.lock:
                    facets = ctx.store.facets()
                if stats.get("changed"):
                    ctx.bus.publish(stats)
                return self._json({"stats": stats, "meta": facets})
            except Exception as exc:
                return self._json({"error": type(exc).__name__}, 500)

    return Handler


def _csv_cell(value):
    if isinstance(value, str) and value.lstrip()[:1] in ("=", "+", "-", "@"):
        return "'" + value
    return value


def _to_csv(rows) -> str:
    import csv
    import io
    buf = io.StringIO()
    cols = ["client", "conversation_id", "title", "project_path", "models", "calls", "input_uncached",
            "cache_read", "cache_write", "output", "reasoning", "total", "cost_reported", "cost_est",
            "first_ts", "last_ts"]
    writer = csv.writer(buf)
    writer.writerow(cols)
    for row in rows:
        item = dict(row)
        item["models"] = " ".join(row.get("models") or [])
        writer.writerow([_csv_cell(item.get(c, "")) for c in cols])
    return buf.getvalue()


def serve(store, host: str = "127.0.0.1", port: int = 8787, open_browser: bool = True,
          sync_on_start: bool = True, watch: bool = True, interval: float = 3.0) -> None:
    if host not in LOOPBACK_HOSTS:
        raise SystemExit("token-usage serve 仅允许绑定本机回环地址（127.0.0.1 / localhost / ::1）")
    from usage_watch import MIN_INTERVAL
    interval = float(interval)
    if interval < MIN_INTERVAL:
        raise SystemExit("token-usage serve 自动汇总间隔不能小于 %.1f 秒" % MIN_INTERVAL)
    ctx = WebContext(store, secrets.token_urlsafe(24), interval=interval)
    if sync_on_start:
        from usage_sync import run_sync
        run_sync(store, lock=ctx.lock)
    server = ThreadingHTTPServer((host, port), _handler(ctx))
    watcher = None
    ctx.watch_enabled = bool(watch)
    if watch:
        from usage_watch import Watcher

        def _on_change(stats):
            ctx.meta_cache = None
            ctx.bus.publish(stats)

        watcher = Watcher(store, interval=interval, lock=ctx.lock, on_change=_on_change).start()
    url = "http://127.0.0.1:%d/" % server.server_address[1]
    tail = "每轮对话结束后自动汇总" if watch else "自动汇总已关闭"
    print("Token Usage 看板已启动：%s（仅本机可访问；%s；Ctrl+C 停止）" % (url, tail), flush=True)
    if open_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    finally:
        if watcher:
            watcher.stop()
        server.server_close()
