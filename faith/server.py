"""Webhook tools for the Faith voice/chat agent.

    GET  /                       the "Chat with Faith" page and its files (faith/web/)
    POST /tools/fence_estimate   JSON job in, takeoff out (see docs/faith/setup.md)
    GET  /api/guest?g=TOKEN      a personal link's guest profile and past conversations
    POST /api/guest?g=TOKEN      save one conversation for that guest
    POST /api/guest              same, for a plain-link visitor (kept as "anonymous")
    POST /api/event[?g=TOKEN]    a visit, video or chat event (anonymous without g)
    POST /api/lead[?g=TOKEN]     a call-back request Faith took (name, phone, job)
    GET  /api/report             everything above, for the private report page
                                 (send x-report-key matching FAITH_REPORT_KEY)
    POST /api/reset              wipe one guest's history and events (x-report-key)
    GET  /health

A guest can also be reset once at startup: FAITH_RESET_GUESTS="john:1" wipes
john the first time the server sees that value (change the tag to do it again).

Personal links: FAITH_GUEST_LINKS maps an unguessable token to a guest in
faith/guests.json, e.g. {"k3x9...": "john"}. Conversations are kept under
FAITH_DATA_DIR (a Railway volume at /data), so Faith remembers the guest on
any device.

Email alerts (optional): set RESEND_API_KEY and FAITH_ALERT_TO (comma-separated
addresses) and the server emails a new call-back lead, and the first visit or
chat of the day on a personal link. FAITH_ALERT_FROM sets the sender (default
Resend's test sender, which can only mail the Resend account's own address).

Every call must send `x-faith-key` matching FAITH_ASSISTANT_KEY, the same way
Claire's tools send `x-vantage-key`. Standard library only, so it deploys
anywhere (Railway: `python -m faith.server`, PORT is read from the env).
"""

from __future__ import annotations

import hmac
import json
import os
import re
import threading
import time
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

from faith.estimator import EstimateError, estimate

MAX_BODY = 64 * 1024
WEB = Path(__file__).with_name("web")
GUESTS_FILE = Path(__file__).with_name("guests.json")
MAX_SESSIONS, MAX_LINES, MAX_TEXT = 30, 80, 800
_lock = threading.Lock()


def _data_dir() -> Path:
    return Path(os.environ.get("FAITH_DATA_DIR") or ("/data" if Path("/data").is_dir() else "data"))


def _guest(token: str) -> tuple[str, dict] | None:
    """The guest a personal-link token belongs to, or None."""
    try:
        links = json.loads(os.environ.get("FAITH_GUEST_LINKS") or "{}")
    except ValueError:
        return None
    for tok, gid in links.items():
        if token and hmac.compare_digest(tok.encode(), token.encode()):
            profiles = json.loads(GUESTS_FILE.read_text())
            return (gid, profiles[gid]) if gid in profiles else None
    return None


def _history_file(gid: str) -> Path:
    return _data_dir() / "guests" / f"{gid}.json"


def _load_history(gid: str) -> list:
    try:
        return json.loads(_history_file(gid).read_text())
    except (OSError, ValueError):
        return []


def _save_session(gid: str, session: str, lines: list, who: str = "") -> None:
    clean = [{"who": "you" if l.get("who") == "you" else "her", "text": str(l.get("text", ""))[:MAX_TEXT]}
             for l in lines if isinstance(l, dict) and str(l.get("text", "")).strip()][-MAX_LINES:]
    with _lock:
        hist = [h for h in _load_history(gid) if h.get("id") != session]
        if clean:
            hist.append({"id": session, "at": int(time.time() * 1000), "lines": clean, **({"who": who[:80]} if who else {})})
        hist = hist[-(100 if gid == "anonymous" else MAX_SESSIONS):]
        f = _history_file(gid)
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(hist))
        tmp.replace(f)


EVENT_TYPES = {"visit", "video_play", "video_watch", "chat_start", "chat_end", "contact_card"}
MAX_EVENTS_BYTES = 20 * 1024 * 1024


def _clip(v, n=200):
    """Keep event data small and flat: short strings, numbers, booleans."""
    if isinstance(v, bool) or isinstance(v, (int, float)):
        return v
    return str(v)[:n]


def _log_event(gid: str, body: dict) -> None:
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    row = {"at": int(time.time() * 1000), "guest": gid, "type": body["type"],
           "visitor": _clip(body.get("visitor", ""), 64), "page": _clip(body.get("page", ""), 40),
           "device": _clip(body.get("device", ""), 20),
           "data": {_clip(k, 40): _clip(v) for k, v in list(data.items())[:12]}}
    f = _data_dir() / "events.jsonl"
    with _lock:
        f.parent.mkdir(parents=True, exist_ok=True)
        if f.exists() and f.stat().st_size > MAX_EVENTS_BYTES:
            return
        with f.open("a") as out:
            out.write(json.dumps(row) + "\n")


LEAD_FIELDS = {"name": 60, "phone": 30, "company": 80, "email": 100, "customer_type": 30,
               "job": 600, "best_time": 80, "list": 2000, "language": 10, "visitor": 64}
MAX_LEADS_BYTES = 5 * 1024 * 1024


def _save_lead(gid: str, body: dict) -> dict:
    lead = {k: str(body.get(k) or "").strip()[:n] for k, n in LEAD_FIELDS.items()}
    if not lead["name"] or len(re.sub(r"\D", "", lead["phone"])) < 7:
        raise ValueError("a name and a phone number are needed")
    lead.update(at=int(time.time() * 1000), guest=gid)
    f = _data_dir() / "leads.jsonl"
    with _lock:
        f.parent.mkdir(parents=True, exist_ok=True)
        if f.exists() and f.stat().st_size > MAX_LEADS_BYTES:
            raise ValueError("lead list is full")
        with f.open("a") as out:
            out.write(json.dumps(lead) + "\n")
    return lead


def _read_jsonl(name: str) -> list:
    rows = []
    try:
        for line in (_data_dir() / name).read_text().splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
    except OSError:
        pass
    return rows


def _reset_guest(gid: str) -> None:
    """Forget a guest's conversations and activity, so their next visit is a first visit."""
    with _lock:
        try:
            _history_file(gid).unlink()
        except FileNotFoundError:
            pass
        f = _data_dir() / "events.jsonl"
        if f.exists():
            keep = [l for l in f.read_text().splitlines() if l.strip() and json.loads(l).get("guest") != gid]
            tmp = f.with_suffix(".tmp")
            tmp.write_text("".join(l + "\n" for l in keep))
            tmp.replace(f)


def _startup_resets() -> None:
    marker = _data_dir() / "resets-applied.json"
    try:
        done = set(json.loads(marker.read_text()))
    except (OSError, ValueError):
        done = set()
    profiles = json.loads(GUESTS_FILE.read_text())
    for spec in filter(None, (x.strip() for x in os.environ.get("FAITH_RESET_GUESTS", "").split(","))):
        if spec in done or spec.split(":")[0] not in profiles:
            continue
        _reset_guest(spec.split(":")[0])
        done.add(spec)
        print(f"reset guest {spec.split(':')[0]}")
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps(sorted(done)))


_alerted: dict = {}


def _send_alert(subject: str, text: str) -> None:
    """Email an alert in the background; never slows down or breaks a request."""
    key, to = os.environ.get("RESEND_API_KEY", ""), os.environ.get("FAITH_ALERT_TO", "")
    rcpt = [a.strip() for a in to.split(",") if a.strip()]
    if not key or not rcpt:
        return
    body = json.dumps({"from": os.environ.get("FAITH_ALERT_FROM") or "Faith <onboarding@resend.dev>",
                       "to": rcpt, "subject": subject[:150], "text": text}).encode()
    url = os.environ.get("FAITH_ALERT_URL") or "https://api.resend.com/emails"

    def go():
        try:
            urlopen(Request(url, data=body, method="POST", headers={
                "authorization": f"Bearer {key}", "content-type": "application/json",
                "user-agent": "faith-alerts/1"}), timeout=10).read()
        except Exception as e:  # noqa: BLE001 - an alert must never take the server down
            print(f"alert not sent: {type(e).__name__}: {e}")
    threading.Thread(target=go, daemon=True).start()


def _report_link() -> str:
    base = os.environ.get("FAITH_PUBLIC_URL", "https://faith-tools-production.up.railway.app")
    return f"{base}/report"


def _alert_lead(lead: dict) -> None:
    who = lead["name"] + (f" ({lead['company']})" if lead["company"] else "")
    lines = [f"{who} asked for a call-back.", "", f"Phone: {lead['phone']}"]
    for label, k in (("Email", "email"), ("Type", "customer_type"), ("Best time", "best_time"), ("Job", "job")):
        if lead[k]:
            lines.append(f"{label}: {lead[k]}")
    if lead["guest"] != "anonymous":
        lines.append(f"Came in on: {_label(lead['guest'])}'s personal link")
    if lead["list"]:
        lines += ["", "Parts list:", lead["list"]]
    lines += ["", f"All leads: {_report_link()}"]
    _send_alert(f"New call-back: {who}, {lead['phone']}", "\n".join(lines))


def _label(gid: str) -> str:
    try:
        return json.loads(GUESTS_FILE.read_text()).get(gid, {}).get("label", gid)
    except (OSError, ValueError):
        return gid


def _alert_guest(gid: str, etype: str, data: dict, page: str = "") -> None:
    """First visit and first chat of the day on a personal link."""
    if gid == "anonymous" or etype not in ("visit", "chat_start"):
        return
    day = time.strftime("%Y-%m-%d")
    with _lock:
        if _alerted.get((gid, etype, page)) == day:
            return
        _alerted[(gid, etype, page)] = day
    who = _label(gid)
    what = ("opened the video page" if page == "watch" else "opened Faith's page") if etype == "visit" else f"started a {data.get('mode') or 'voice'} chat with Faith"
    _send_alert(f"{who} {what}", f"{who} {what} just now.\n\nSee what they watched and said: {_report_link()}")


def _report() -> dict:
    events = _read_jsonl("events.jsonl")
    profiles = json.loads(GUESTS_FILE.read_text())
    guests = {gid: {"label": p.get("label", gid), "sessions": _load_history(gid)} for gid, p in profiles.items()}
    guests["anonymous"] = {"label": "Plain link (everyone else)", "sessions": _load_history("anonymous")}
    return {"events": events, "guests": guests, "leads": _read_jsonl("leads.jsonl")}


TYPES = {".vcf": "text/vcard; charset=utf-8", ".html": "text/html; charset=utf-8", ".jpg": "image/jpeg", ".png": "image/png", ".webp": "image/webp",
         ".mp4": "video/mp4", ".webm": "video/webm", ".js": "text/javascript; charset=utf-8", ".woff2": "font/woff2"}


class Handler(BaseHTTPRequestHandler):
    server_version = "Faith/1"

    def _send(self, status: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self) -> bool:
        key = os.environ.get("FAITH_ASSISTANT_KEY", "")
        sent = self.headers.get("x-faith-key", "")
        return bool(key) and hmac.compare_digest(key.encode(), sent.encode())

    def do_GET(self, head_only: bool = False):
        path = self.path.split("?")[0]
        if path == "/health":
            return self._send(200, {"ok": True})
        if path == "/api/report":
            key = os.environ.get("FAITH_REPORT_KEY", "")
            sent = self.headers.get("x-report-key", "")
            if not key or not hmac.compare_digest(key.encode(), sent.encode()):
                return self._send(401, {"error": "unauthorized"})
            return self._send(200, _report())
        if path == "/api/guest":
            found = _guest(self._query("g"))
            if not found:
                return self._send(404, {"error": "not found"})
            gid, profile = found
            return self._send(200, {**profile, "sessions": _load_history(gid)})
        name = "index.html" if path == "/" else path.lstrip("/")
        if "." not in name.rsplit("/", 1)[-1]:
            name += ".html"  # /watch, /report
        file = (WEB / name).resolve()
        if file.is_relative_to(WEB.resolve()) and file.suffix in TYPES and file.is_file():
            return self._file(file, head_only)
        self._send(404, {"error": "not found"})

    def do_HEAD(self):
        self.do_GET(head_only=True)

    def _file(self, file: Path, head_only: bool) -> None:
        # Byte ranges so phones (Safari especially) can stream the video.
        size = file.stat().st_size
        start, end = 0, size - 1
        rng = self.headers.get("range", "")
        if rng.startswith("bytes="):
            a, _, b = rng[6:].split(",")[0].partition("-")
            try:
                start, end = (int(a), int(b) if b else size - 1) if a else (max(size - int(b), 0), size - 1)
            except ValueError:
                start, end = 0, size - 1
            end = min(end, size - 1)
            if start > end:
                self.send_response(416)
                self.send_header("content-range", f"bytes */{size}")
                self.end_headers()
                return
        partial = rng.startswith("bytes=")
        self.send_response(206 if partial else 200)
        self.send_header("content-type", TYPES[file.suffix])
        self.send_header("content-length", str(end - start + 1))
        self.send_header("accept-ranges", "bytes")
        if partial:
            self.send_header("content-range", f"bytes {start}-{end}/{size}")
        self.send_header("cache-control", "no-cache" if file.suffix == ".html" else "public, max-age=300")
        self.end_headers()
        if head_only:
            return
        with file.open("rb") as f:
            f.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = f.read(min(left, 256 * 1024))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    def _query(self, key: str) -> str:
        return (parse_qs(urlsplit(self.path).query).get(key) or [""])[0]

    def _guest_post(self):
        token = self._query("g")
        found = _guest(token) if token else ("anonymous", {})
        if not found:
            return self._send(404, {"error": "not found"})
        length = int(self.headers.get("content-length") or 0)
        if length > MAX_BODY:
            return self._send(413, {"error": "request too large"})
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
            session = str(body.get("session", ""))
            if not re.fullmatch(r"[A-Za-z0-9-]{8,64}", session) or not isinstance(body.get("lines"), list):
                raise ValueError
        except (ValueError, AttributeError):
            return self._send(400, {"error": "bad request"})
        _save_session(found[0], session, body["lines"], str(body.get("who") or "") if found[0] == "anonymous" else "")
        self._send(200, {"ok": True})

    def _event_post(self):
        token = self._query("g")
        found = _guest(token) if token else None
        if token and not found:
            return self._send(404, {"error": "not found"})
        length = int(self.headers.get("content-length") or 0)
        if length > 8 * 1024:
            return self._send(413, {"error": "request too large"})
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict) or body.get("type") not in EVENT_TYPES:
                raise ValueError
        except ValueError:
            return self._send(400, {"error": "bad request"})
        _log_event(found[0] if found else "anonymous", body)
        _alert_guest(found[0] if found else "anonymous", body["type"], body.get("data") if isinstance(body.get("data"), dict) else {}, str(body.get("page", "")))
        self._send(200, {"ok": True})

    def _lead_post(self):
        token = self._query("g")
        found = _guest(token) if token else None
        if token and not found:
            return self._send(404, {"error": "not found"})
        length = int(self.headers.get("content-length") or 0)
        if length > 16 * 1024:
            return self._send(413, {"error": "request too large"})
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError("bad request")
            _alert_lead(_save_lead(found[0] if found else "anonymous", body))
        except ValueError as e:
            return self._send(400, {"error": str(e) or "bad request"})
        self._send(200, {"ok": True})

    def _reset_post(self):
        key = os.environ.get("FAITH_REPORT_KEY", "")
        if not key or not hmac.compare_digest(key.encode(), self.headers.get("x-report-key", "").encode()):
            return self._send(401, {"error": "unauthorized"})
        length = int(self.headers.get("content-length") or 0)
        try:
            gid = str(json.loads(self.rfile.read(min(length, 1024)) or b"{}").get("guest", ""))
        except (ValueError, AttributeError):
            gid = ""
        if gid not in json.loads(GUESTS_FILE.read_text()):
            return self._send(400, {"error": "unknown guest"})
        _reset_guest(gid)
        self._send(200, {"ok": True})

    def do_POST(self):
        if self.path.split("?")[0] == "/api/reset":
            return self._reset_post()
        if self.path.split("?")[0] == "/api/lead":
            return self._lead_post()
        if self.path.split("?")[0] == "/api/event":
            return self._event_post()
        if self.path.split("?")[0] == "/api/guest":
            return self._guest_post()
        if self.path.split("?")[0] != "/tools/fence_estimate":
            return self._send(404, {"error": "not found"})
        if not self._authorized():
            return self._send(401, {"error": "unauthorized"})
        length = int(self.headers.get("content-length") or 0)
        if length > MAX_BODY:
            return self._send(413, {"error": "request too large"})
        try:
            job = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(job, dict):
                raise ValueError
        except ValueError:
            return self._send(400, {"error": "body must be a JSON object"})
        try:
            self._send(200, estimate(job))
        except EstimateError as e:
            # 200 so the agent reads the question back instead of an error.
            self._send(200, {"needs": str(e), "spoken": str(e)})

    def log_message(self, fmt, *args):  # keep job details out of logs
        pass


def main() -> None:
    if not os.environ.get("FAITH_ASSISTANT_KEY"):
        print("FAITH_ASSISTANT_KEY is not set: the page works, but the takeoff tool refuses every call.")
    _startup_resets()
    port = int(os.environ.get("PORT", "8080"))
    print(f"Faith tools listening on :{port}")
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
