#!/usr/bin/env python3
import base64
import hmac
import json
import os
import re
import subprocess
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

APP_DIR = Path.home() / "Library/Application Support/XQMRecorder"
STATUS_FILE = APP_DIR / "status.json"
CONFIG_FILE = APP_DIR / "config.json"
STATE_FILE = APP_DIR / "state.json"
MONITOR_LOG = Path.home() / "Library/Logs/XQMRecorder.log"
UPLOAD_LOG_DIR = Path.home() / "Library/Logs/XQMRecorder_uploads"
DASHBOARD_HTML = Path(__file__).with_name("dashboard.html")
AUTH_FILE = APP_DIR / "dashboard_auth.json"
PORT = int(os.environ.get("XQM_DASHBOARD_PORT", "8787"))
HOST = os.environ.get("XQM_DASHBOARD_HOST", "0.0.0.0")

SERVICE_LABEL = "com.yeye.xqmrecorder"
MANUAL_UPLOAD_NAME = "丙B实验视频_手动上传.upload.log"
MANUAL_TARGET = "/省长杯录像/测试"

PROGRESS_RE = re.compile(
    r"\[\d+\]\s*↑\s*([0-9.]+)\s*([KMGT]?B)\s*/\s*([0-9.]+)\s*([KMGT]?B)"
    r"\s+([0-9.]+)\s*([KMGT]?B)/s\s+in\s+((?:\d+h)?(?:\d+m)?(?:\d+s)?)"
)
LOCAL_RE = re.compile(r"加入上传队列:\s*(.+)$", re.M)
REMOTE_RE = re.compile(r"保存到网盘路径:\s*(.+)$", re.M)
DESTINATIONS_RE = re.compile(r"^# DESTINATIONS:\s*(.+)$", re.M)

_service_cache = {"ts": 0.0, "value": None}


def unit_multiplier(unit):
    unit = (unit or "").upper()
    if unit.startswith("K"):
        return 1024
    if unit.startswith("M"):
        return 1024 ** 2
    if unit.startswith("G"):
        return 1024 ** 3
    if unit.startswith("T"):
        return 1024 ** 4
    return 1


def parse_elapsed(text):
    if not text:
        return None
    m = re.match(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", text)
    if not m:
        return None
    hours = int(m.group(1) or 0)
    minutes = int(m.group(2) or 0)
    seconds = int(m.group(3) or 0)
    return hours * 3600 + minutes * 60 + seconds


def read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def load_dashboard_auth():
    data = read_json(AUTH_FILE)
    if not data.get("username") or not data.get("password"):
        return None
    return data


def tail_text(path, max_bytes):
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read()
        return data.decode("utf-8", errors="ignore").replace("\r", "\n")
    except Exception:
        return ""


def monitor_service():
    now = time.time()
    if _service_cache["value"] is not None and now - _service_cache["ts"] < 5:
        return _service_cache["value"]
    value = {"running": False, "state": "unknown", "pid": None}
    try:
        r = subprocess.run(
            ["launchctl", "print", f"gui/{os.getuid()}/{SERVICE_LABEL}"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        out = r.stdout or ""
        state_match = re.search(r"^\s*state = (\w+)", out, re.M)
        pid_match = re.search(r"^\s*pid = (\d+)", out, re.M)
        if state_match:
            value["state"] = state_match.group(1)
            value["running"] = value["state"] == "running"
        if pid_match:
            value["pid"] = int(pid_match.group(1))
    except Exception:
        pass
    _service_cache["ts"] = now
    _service_cache["value"] = value
    return value


def parse_upload_log(path, config):
    manual = path.name == MANUAL_UPLOAD_NAME
    try:
        st = path.stat()
    except Exception:
        return None
    text = tail_text(path, 256 * 1024)
    if not text:
        return None
    progress = PROGRESS_RE.findall(text)
    uploaded = total = speed = elapsed = None
    if progress:
        pu, pue, pt, pte, ps, pse, pel = progress[-1]
        uploaded = float(pu) * unit_multiplier(pue)
        total = float(pt) * unit_multiplier(pte)
        speed = float(ps) * unit_multiplier(pse)
        elapsed = parse_elapsed(pel)
    completed = "上传文件成功" in text
    failed = ("上传失败" in text) and not completed
    if not total:
        local_match = LOCAL_RE.search(text)
        if local_match:
            local_path = Path(local_match.group(1).strip())
            try:
                total = local_path.stat().st_size
            except Exception:
                total = None
        if uploaded is None:
            uploaded = total if completed else 0
    local_match = LOCAL_RE.search(text)
    local_file = local_match.group(1).strip() if local_match else ""
    remote_match = REMOTE_RE.search(text)
    remote_file = remote_match.group(1).strip() if remote_match else ""
    destinations = []
    dest_matches = DESTINATIONS_RE.findall(text)
    if dest_matches:
        try:
            parsed = json.loads(dest_matches[-1])
            if isinstance(parsed, list):
                destinations = [str(x) for x in parsed]
        except Exception:
            pass
    if completed:
        status = "completed"
    elif failed:
        status = "failed"
    elif time.time() - st.st_mtime <= 300:
        status = "uploading"
    else:
        status = "interrupted"
    if total and uploaded:
        percent = min(100.0, max(0.0, uploaded / total * 100.0))
    elif completed:
        percent = 100.0
    else:
        percent = 0.0
    eta = None
    if status == "uploading" and speed and total and uploaded and speed > 0:
        eta = max(0.0, (total - uploaded) / speed)
    label = path.stem
    if label.endswith(".upload"):
        label = label[: -len(".upload")]
    target = (
        MANUAL_TARGET
        if manual
        else (destinations[0] if destinations else (config.get("baidu_remote_dir") or ""))
    )
    return {
        "id": path.name,
        "label": label,
        "local_file": local_file,
        "target": target,
        "destinations": destinations,
        "remote_file": remote_file,
        "status": status,
        "completed": completed,
        "uploaded_bytes": uploaded or 0,
        "total_bytes": total or 0,
        "percent": round(percent, 2),
        "speed_bytes_per_sec": speed or 0,
        "eta_seconds": eta,
        "elapsed_seconds": elapsed,
        "log_path": str(path),
        "last_update": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
        "mtime_age_seconds": max(0, int(time.time() - st.st_mtime)),
    }


def build_payload():
    config = read_json(CONFIG_FILE)
    status = read_json(STATUS_FILE)
    state = read_json(STATE_FILE)
    now = datetime.now()
    service = monitor_service()
    status_age = None
    if status.get("updated_at"):
        try:
            updated = datetime.strptime(status["updated_at"], "%Y-%m-%d %H:%M:%S")
            status_age = max(0, (now - updated).total_seconds())
        except Exception:
            pass
    uploads = []
    if UPLOAD_LOG_DIR.exists():
        for path in sorted(UPLOAD_LOG_DIR.glob("*.upload.log")):
            if not path.is_file():
                continue
            item = parse_upload_log(path, config)
            if item:
                uploads.append(item)
    uploads.sort(
        key=lambda u: (
            0 if u["status"] == "uploading" else 1,
            0 if u["status"] in ("uploading", "interrupted", "failed") else 1,
            -u["mtime_age_seconds"],
        )
    )
    total_speed = sum(u["speed_bytes_per_sec"] for u in uploads if u["status"] == "uploading")
    local_root = Path(
        status.get("local_root")
        or (APP_DIR / "recordings" / str(config.get("competition_name") or ""))
    )
    local_recordings = []
    if local_root.exists():
        for p in sorted(local_root.rglob("*.mp4"), key=lambda x: x.stat().st_mtime, reverse=True):
            try:
                st = p.stat()
            except Exception:
                continue
            local_recordings.append(
                {
                    "name": p.name,
                    "path": str(p),
                    "size_bytes": st.st_size,
                    "modified": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                }
            )
            if len(local_recordings) >= 60:
                break
    log_lines = [line for line in tail_text(MONITOR_LOG, 96 * 1024).splitlines() if line.strip()]
    return {
        "server_time": now.strftime("%Y-%m-%d %H:%M:%S"),
        "monitor": {
            "service": service,
            "status": status,
            "status_age_seconds": status_age,
            "log_tail": log_lines[-80:],
        },
        "uploads": uploads,
        "total_speed": total_speed,
        "local_recordings": local_recordings,
        "config": {
            "competition": config.get("competition_name") or "",
            "remote_dir": config.get("baidu_remote_dir") or "",
            "baidu_upload": bool(config.get("baidu_upload")),
            "upload_priority_teams": config.get("upload_priority_teams") or [],
            "upload_preempt_priority": bool(config.get("upload_preempt_priority", True)),
            "local_root": str(local_root),
        },
        "state": {
            "uploaded_count": len(state.get("uploaded_files") or []),
            "vod_count": len(state.get("downloaded_vods") or []),
        },
    }


class Handler(BaseHTTPRequestHandler):
    def _authorized(self):
        client = self.client_address[0] if self.client_address else ""
        host = (self.headers.get("Host") or "").split(":")[0].strip().lower()
        proxied = any(
            self.headers.get(name)
            for name in (
                "X-Forwarded-For",
                "X-Forwarded-Proto",
                "Tailscale-Funnel-Request",
                "Tailscale-User-Login",
                "CF-Connecting-IP",
            )
        )
        if client in ("127.0.0.1", "::1") and host in ("127.0.0.1", "localhost", "::1") and not proxied:
            return True
        auth = load_dashboard_auth()
        if not auth:
            return False
        header = self.headers.get("Authorization") or ""
        if not header.startswith("Basic "):
            return False
        try:
            raw = base64.b64decode(header[6:].strip()).decode("utf-8")
            user, password = raw.split(":", 1)
        except Exception:
            return False
        return hmac.compare_digest(user, auth["username"]) and hmac.compare_digest(
            password, auth["password"]
        )

    def _deny(self):
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="XQM Monitor", charset="UTF-8"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        if not self._authorized():
            self._deny()
            return
        path = urlparse(self.path).path
        if path in ("/", "/upload", "/monitor"):
            try:
                data = DASHBOARD_HTML.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except Exception as e:
                self._send_text(500, f"dashboard html error: {e}")
            return
        if path == "/api/status":
            try:
                payload = build_payload()
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except Exception as e:
                self._send_json(500, {"error": str(e)})
            return
        if path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        self._send_text(404, "not found")

    def _send_text(self, status, text):
        data = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, status, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        return


def main():
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    print(f"XQM dashboard listening on http://{HOST}:{PORT}/", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
