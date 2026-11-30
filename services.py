"""services.py - token-protected /status and /checkin endpoints plus Windows popup reminders."""
from __future__ import annotations

import json
import os
import secrets
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import core

HOST = os.environ.get("TRACKER_HOST", "0.0.0.0")  # 0.0.0.0 so the phone on your Wi-Fi can reach it
PORT = int(os.environ.get("TRACKER_PORT", "8765"))
_lock = threading.Lock()
_server = None


def lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))  # no packet is sent
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


def _truthy(v, default=True) -> bool:
    return default if v is None else str(v).strip().lower() in ("1", "true", "yes", "y", "on")


def status_payload() -> dict:
    d, m = core.get_daily(), core.monday_state()
    pending = int((core.orders_df().status == "PENDING").sum())
    daily_done = bool(d["sweep"] and d["supper"])
    alerts = []
    if not daily_done:
        alerts.append("Daily check-in (KES sweep + supper rule) not done")
    if m["state"] in ("DUE", "MISSED"):
        alerts.append("Monday 10:00 investment check-in " + ("is due" if m["state"] == "DUE" else "was missed"))
    if pending:
        alerts.append(f"{pending} pending order(s) awaiting confirmation")
    return {"ok": True, "time": core.now().isoformat(timespec="seconds"), "streak": core.streak(),
            "daily_done": daily_done, "sweep": bool(d["sweep"]), "supper": bool(d["supper"]),
            "monday": m["state"], "pending_orders": pending, "alert": bool(alerts), "message": "; ".join(alerts)}


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def _send(self, code: int, obj: dict) -> None:
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _params(self) -> dict:
        q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            raw = self.rfile.read(n).decode(errors="ignore")
            try:
                q.update(json.loads(raw))
            except ValueError:
                q.update({k: v[0] for k, v in parse_qs(raw).items()})
        return q

    def _handle(self) -> None:
        q = self._params()
        auth = self.headers.get("Authorization", "")
        tok = q.get("token") or self.headers.get("X-Token") or (auth[7:] if auth.startswith("Bearer ") else "")
        if not secrets.compare_digest(str(tok), core.get_token()):
            return self._send(401, {"ok": False, "error": "invalid token"})
        path = urlparse(self.path).path.rstrip("/")
        try:
            if path == "/status":
                return self._send(200, status_payload())
            if path == "/checkin":
                kind = str(q.get("kind", "daily")).lower()
                kes = float(q["kes"]) if q.get("kes") not in (None, "") else None
                if kind == "monday":
                    core.record_monday(kes, str(q.get("note", "")))
                else:  # a bare /checkin tap from the phone means "I did both"
                    core.record_daily(_truthy(q.get("sweep")), _truthy(q.get("supper")), kes, str(q.get("note", "")))
                return self._send(200, status_payload())
            return self._send(404, {"ok": False, "error": "use /status or /checkin"})
        except Exception as e:  # noqa: BLE001
            return self._send(500, {"ok": False, "error": str(e)})

    do_GET = do_POST = _handle


def popup(title: str, msg: str) -> None:
    def run():
        if sys.platform == "win32":
            try:
                import ctypes
                ctypes.windll.user32.MessageBoxW(0, msg, title, 0x40 | 0x1000)  # info icon, system-modal
                return
            except Exception:  # noqa: BLE001
                pass
        print(f"[{title}] {msg}", flush=True)
    threading.Thread(target=run, daemon=True).start()


def _reminder_loop() -> None:
    fired: set = set()
    while True:
        try:
            n = core.now()
            d = core.get_daily()
            if n.hour == 20 and n.minute < 10 and not (d["sweep"] and d["supper"]) and (n.date(), "d") not in fired:
                fired.add((n.date(), "d"))
                popup("Daily discipline check-in", "20:00 - log your KES sweep and supper rule now.")
            m = core.monday_state()
            if m["state"] == "DUE" and (m["week_start"], "m") not in fired:
                fired.add((m["week_start"], "m"))
                popup("Monday 10:00 lock", "Weekly investment check-in is due. Top up before anything else.")
        except Exception:  # noqa: BLE001
            pass
        time.sleep(30)


def ensure_started() -> bool:
    """Start the HTTP server + reminder loop once per process. False if the port is already taken."""
    global _server
    with _lock:
        if _server is not None:
            return True
        core.init_db()
        try:
            _server = ThreadingHTTPServer((HOST, PORT), _Handler)
        except OSError:
            return False
        threading.Thread(target=_server.serve_forever, daemon=True).start()
        threading.Thread(target=_reminder_loop, daemon=True).start()
        return True
