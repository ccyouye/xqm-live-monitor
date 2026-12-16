#!/usr/bin/env python3
"""小球迷赛事直播/回放自动录制监控。

默认监控 2026 年“省长杯甲B淘汰赛”赛程：
- 比赛开始直播后自动获取签名直播地址，用 ffmpeg 录制到本地；
- 只在整场比赛真正结束后停止（含加时、点球），早于 90 分钟不会结束；
- 录制完成的 MP4 可由 BaiduPCS-Go 自动上传到百度网盘个人文件夹；
- 支持本地实时看板（dashboard.py）查看监控与上传进度；
- 由 launchd 在后台常驻运行。
"""

import argparse
import itertools
import json
import logging
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path

APP_DIR = Path(
    os.environ.get("XQM_APP_DIR")
    or (Path.home() / "Library/Application Support/XQMRecorder")
).expanduser()
TOKEN_FILE = APP_DIR / "usertoken"
CONFIG_FILE = APP_DIR / "config.json"
STATE_FILE = APP_DIR / "state.json"
STATUS_FILE = APP_DIR / "status.json"
LOG_FILE = Path(
    os.environ.get("XQM_LOG_FILE")
    or (Path.home() / "Library/Logs/XQMRecorder.log")
).expanduser()
LLOG_DIR = LOG_FILE.parent
RECORDINGS_DIR = APP_DIR / "recordings"

# 足球 status 映射（来自小球迷前端）：
# 1 上半场, 2 中场, 3 下半场, 7/8/9 加时, 11 点球大战, 16 金球, 20 暂停
# 4/10/12/19 才是真正结束：常规时间完场 / 加时完场 / 点球完场 / 弃权
# 5 中断, 6 取消, 13 延期, 14 腰斩, 15 待定, 18 比赛异常 都不是“比赛结束”，不能结束录制
LIVE_CODES = {1, 2, 3, 7, 8, 9, 11, 16, 20}
FINISH_CODES = {4, 10, 12, 19}

DEFAULT_CONFIG = {
    "competition_id": 400027585,
    "competition_name": "男子甲B组",
    "season_id": 2026,
    "sport_type": 0,
    "poll_seconds": 30,
    "download_vod": True,
    "vod_lookback_days": 14,
    "vod_check_interval_seconds": 600,
    "max_live_hours": 4,
    "min_live_minutes": 90,
    "prevent_sleep": True,
    "baidu_upload": False,
    "baidu_pcs_go": "",
    "baidu_remote_dir": "",
    "baidu_upload_policy": "rsync",
    "baidu_upload_retry": 5,
    "upload_priority_teams": [],
    "upload_preempt_priority": True,
    "upload_organize_by_school_stage": True,
    "only_match_ids": [],
    "upload_whitelist_match_ids": [],
}

API_BASE = "https://api.xiaoqiumi.co/api"

logger = logging.getLogger("xqmrecorder")


class AuthError(Exception):
    pass


class ApiError(Exception):
    pass


def setup_logging():
    LLOG_DIR.mkdir(parents=True, exist_ok=True)
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    fh = RotatingFileHandler(LOG_FILE, maxBytes=5_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stderr)
    sh.setFormatter(fmt)
    logger.addHandler(fh)
    logger.addHandler(sh)


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                cfg.update(json.load(f))
        except Exception as e:
            logger.error("failed to read config: %s", e)
    return cfg


def safe_name(value, limit=140):
    s = re.sub(r'[\\/:*?"<>|\s]+', "_", str(value or "")).strip("_")
    s = re.sub(r"_+", "_", s)
    if not s:
        s = "unknown"
    return s[:limit]


def parse_date(value):
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


def match_date_and_label(match):
    dt = parse_date(match.get("date") or "")
    home = safe_name(match.get("homeTeamName") or "主队")
    away = safe_name(match.get("awayTeamName") or "客队")
    if dt:
        date_part = dt.strftime("%Y-%m-%d")
        time_label = f"{dt.month}月{dt.day}日{dt.hour}点"
    else:
        date_part = "unknown-date"
        time_label = "未知时间"
    base = f"{time_label}，{home}和{away}"
    return dt, date_part, safe_name(base, 180)


def is_priority_upload(cfg, item):
    teams = [str(x).strip() for x in (cfg.get("upload_priority_teams") or []) if str(x).strip()]
    if not teams:
        return False
    if isinstance(item, dict):
        text = " ".join(
            str(item.get(key) or "") for key in ("homeTeamName", "awayTeamName")
        )
    else:
        text = str(item)
    return any(team in text for team in teams)


def upload_match_allowed(cfg, match_id):
    whitelist = [
        str(x).strip()
        for x in (cfg.get("upload_whitelist_match_ids") or [])
        if str(x).strip()
    ]
    if not whitelist:
        return True
    return str(match_id) in whitelist


def stage_folder_for_match(match):
    name = str((match or {}).get("roundName") or "").replace("—", "-").replace("–", "-")
    if not name:
        return None
    if "1/8" in name or "八分之一" in name or "十六强" in name or "16强" in name:
        return "16强"
    if "1/4" in name or "四分之一" in name or "八强" in name or "8强" in name:
        return "8强"
    if "半决赛" in name or "二分之一" in name:
        return "半决赛"
    if "5-8" in name:
        return "5-8名排位赛"
    if "季军" in name or "3/4" in name or "三四名" in name:
        return "季军赛"
    if "5.6" in name or "5-6" in name or "5、6" in name or "5-6名" in name:
        return "5.6名"
    if "7.8" in name or "7-8" in name or "7、8" in name or "7-8名" in name:
        return "7.8名"
    if "决赛" in name:
        return "决赛"
    return None


def upload_destinations(cfg, match):
    root = str(cfg.get("baidu_remote_dir") or "").strip().rstrip("/")
    if not root:
        return []
    if not cfg.get("upload_organize_by_school_stage", True):
        return [root]
    match = match or {}
    teams = []
    for key in ("homeTeamName", "awayTeamName"):
        team = str(match.get(key) or "").strip()
        if team and team not in teams:
            teams.append(team)
    stage = stage_folder_for_match(match)
    if not stage or not teams:
        return [root]
    return [f"{root}/{team}/{stage}" for team in teams]


def find_ffmpeg():
    try:
        import imageio_ffmpeg  # type: ignore

        return Path(imageio_ffmpeg.get_ffmpeg_exe())
    except Exception:
        pass
    path = shutil.which("ffmpeg")
    return Path(path) if path else None


class StateStore:
    def __init__(self):
        self.lock = threading.Lock()
        self.state = {"downloaded_vods": [], "vod_checks": {}}
        if STATE_FILE.exists():
            try:
                with open(STATE_FILE, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    self.state.update(loaded)
            except Exception as e:
                logger.error("failed to read state: %s", e)
        self.state.setdefault("downloaded_vods", [])
        self.state.setdefault("vod_checks", {})
        self.state.setdefault("uploaded_files", [])

    def _save_locked(self):
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except Exception:
            pass
        os.replace(tmp, STATE_FILE)

    def is_downloaded(self, video_id):
        with self.lock:
            return video_id in set(self.state.get("downloaded_vods", []))

    def mark_downloaded(self, video_id):
        with self.lock:
            ids = self.state.setdefault("downloaded_vods", [])
            if video_id not in ids:
                ids.append(video_id)
            self._save_locked()

    def is_uploaded(self, path_str):
        with self.lock:
            return path_str in set(self.state.get("uploaded_files", []))

    def mark_uploaded(self, path_str):
        with self.lock:
            files = self.state.setdefault("uploaded_files", [])
            if path_str not in files:
                files.append(path_str)
            self._save_locked()

    def get_vod_check(self, match_id):
        with self.lock:
            return float(self.state.get("vod_checks", {}).get(str(match_id), 0) or 0)

    def set_vod_check(self, match_id, timestamp):
        with self.lock:
            self.state.setdefault("vod_checks", {})[str(match_id)] = timestamp
            self._save_locked()


class ApiClient:
    def __init__(self):
        self.base = API_BASE

    def _token(self):
        if not TOKEN_FILE.exists():
            raise AuthError("token file missing")
        token = TOKEN_FILE.read_text(encoding="utf-8").strip()
        if not token:
            raise AuthError("token empty")
        return token

    def post(self, path, payload, auth=True):
        headers = {
            "Content-Type": "application/json",
            "source": "3",
            "versions": "119",
            "product": "H5-v1.0.306-rls2",
            "lytime": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "userAgent": "Mozilla/5.0",
        }
        if auth:
            headers["usertoken"] = self._token()
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.base + "/" + path,
            data=body,
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                data = json.loads(raw)
            except Exception:
                data = {}
            msg = str(data.get("msg") or data.get("message") or "")
            if e.code == 401 or "未登录" in msg or "登录令牌失效" in msg or "token失效" in msg:
                raise AuthError(msg or "not logged in")
            raise ApiError(f"HTTP {e.code} {msg}")
        except urllib.error.URLError as e:
            raise ApiError(f"network error: {e.reason}")
        try:
            data = json.loads(raw)
        except Exception:
            raise ApiError("non-json response")

        code = data.get("code")
        if code == 200:
            return data
        msg = str(data.get("msg") or data.get("message") or "")
        if code == 401 or "用户未登录" in msg or "登录令牌失效" in msg or "token失效" in msg:
            raise AuthError(msg or "not logged in")
        raise ApiError(f"code={code} msg={msg}")


def fetch_periods(api, cfg):
    r = api.post(
        "CompPeriodList",
        {
            "SportType": cfg["sport_type"],
            "CompetitionID": cfg["competition_id"],
            "SeasonID": cfg["season_id"],
            "Mode": 1,
        },
    )
    return r.get("data") or []


def fetch_schedule(api, cfg):
    periods = fetch_periods(api, cfg)
    seen_requests = set()
    matches = {}
    for period in periods:
        rounds = period.get("dicList") or []
        if not rounds:
            rounds = [{"name": period.get("name")}]
        for rd in rounds:
            payload = {
                "CompetitionID": cfg["competition_id"],
                "SportType": cfg["sport_type"],
                "SeasonID": cfg["season_id"],
                "Mode": period.get("mode"),
                "PeriodID": period.get("periodID"),
                "RoundName": rd.get("name") or period.get("name"),
            }
            if rd.get("groupId") is not None:
                payload["GroupId"] = rd.get("groupId")
            key = json.dumps(payload, sort_keys=True, ensure_ascii=False)
            if key in seen_requests:
                continue
            seen_requests.add(key)
            try:
                r = api.post("CompSchedule", payload)
            except AuthError:
                raise
            except ApiError as e:
                logger.warning("CompSchedule failed for %s: %s", payload.get("RoundName"), e)
                continue
            for group in r.get("data") or []:
                for m in group.get("groupScheduleList") or []:
                    mid = m.get("matchID")
                    if mid:
                        matches[int(mid)] = m
    return list(matches.values())


def fetch_match_info(api, cfg, match_id):
    r = api.post(
        "MatchInfo",
        {
            "sportType": cfg["sport_type"],
            "MatchID": match_id,
            "AccessPassword": None,
        },
    )
    return r.get("data") or {}


def verify_live_access(api, cfg, match_id):
    r = api.post(
        "VerifyMatchLiveNeedPay",
        {"MatchID": match_id, "sportType": cfg["sport_type"]},
    )
    need_buy = bool((r.get("data") or {}).get("needBuy"))
    if not need_buy:
        return True
    r2 = api.post(
        "VerifyTheMatchLivePurchase",
        {"sportType": cfg["sport_type"], "MatchID": match_id},
    )
    return bool((r2.get("data") or {}).get("isBuy"))


def verify_video_access(api, cfg, match_id):
    r = api.post(
        "VerifyMatchVideoNeedPay",
        {"MatchID": match_id, "sportType": cfg["sport_type"]},
    )
    need_buy = bool((r.get("data") or {}).get("needBuy"))
    if not need_buy:
        return True
    r2 = api.post(
        "VerifyTheMatchVideoPurchase",
        {"sportType": cfg["sport_type"], "MatchID": match_id},
    )
    return bool((r2.get("data") or {}).get("isBuy"))


def normalize_source(s):
    if not isinstance(s, dict):
        return None
    url = s.get("sourceUrl") or s.get("url") or s.get("videourl")
    if not url:
        return None
    if s.get("urlType") == 1:
        return None
    return {
        "sourceId": s.get("sourceId") or s.get("id"),
        "sourceName": s.get("sourceName") or s.get("liveTitle") or s.get("name") or "",
        "sourceUrl": url,
    }


def get_live_sources(api, cfg, match_id):
    sources = []
    seen = set()
    for ep, payload in (
        ("MatchLiveSources", {"MatchID": match_id, "sportType": cfg["sport_type"]}),
        ("MatchLiveUrls", {"matchID": match_id, "sportType": cfg["sport_type"]}),
    ):
        try:
            r = api.post(ep, payload)
        except AuthError:
            raise
        except ApiError as e:
            logger.warning("%s failed for %s: %s", ep, match_id, e)
            continue
        for s in r.get("data") or []:
            src = normalize_source(s)
            if not src:
                continue
            if src["sourceUrl"] in seen:
                continue
            seen.add(src["sourceUrl"])
            sources.append(src)
    return sources


def sign_live(api, source_url):
    r = api.post("LiveSource", {"Liveurl": source_url, "AccessPassword": None})
    data = r.get("data")
    if not isinstance(data, str) or not data.startswith("http"):
        raise ApiError("LiveSource returned no URL")
    return data


def sign_video(api, raw_url):
    r = api.post("VideoUrl", {"videoUrl": raw_url, "AccessPassword": None})
    data = r.get("data")
    if not isinstance(data, str) or not data.startswith("http"):
        raise ApiError("VideoUrl returned no URL")
    return data


def fetch_match_videos(api, cfg, match_id):
    info = fetch_match_info(api, cfg, match_id)
    tabs = info.get("tabs") or []
    tab8 = next((t for t in tabs if int(t.get("tabType") or -1) == 8), None)
    if not tab8:
        return []
    r = api.post(
        "MatchDetail",
        {
            "sportType": cfg["sport_type"],
            "MatchID": match_id,
            "tabId": tab8.get("tabId"),
            "AccessPassword": None,
        },
    )
    videos = []
    for section in (r.get("data") or {}).get("modeData") or []:
        if int(section.get("sectionType") or -1) != 17:
            continue
        vids = section.get("videos") or {}
        videos.extend(vids.get("playBacks") or [])
        videos.extend(vids.get("collectVideos") or [])
    return videos


class LiveRecorder:
    def __init__(self, match, api, cfg, ffmpeg, logger_obj):
        self.match = match
        self.api = api
        self.cfg = cfg
        self.ffmpeg = ffmpeg
        self.log = logger_obj
        self.match_id = int(match.get("matchID"))
        self.proc = None
        self.caff = None
        self.ff_log_handle = None
        self.current_ts_path = None
        self.part_paths = []
        self.part_index = 0
        self.started_at = time.time()
        self.session_created_at = self.started_at
        self.match_start_dt = parse_date(match.get("date") or "")
        self.source_name = ""
        self.source_url = ""
        _dt, date_part, base = match_date_and_label(match)
        self.out_dir = RECORDINGS_DIR / safe_name(cfg["competition_name"]) / "live" / date_part
        self.out_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%H%M%S")
        self.session_base = safe_name(f"{base}_{stamp}", 190)
        final_base = safe_name(base, 190)
        final_path = self.out_dir / (final_base + ".mp4")
        if final_path.exists() and final_path.stat().st_size > 0:
            n = 2
            while True:
                candidate = self.out_dir / (f"{final_base}_{n}.mp4")
                if not candidate.exists():
                    final_path = candidate
                    break
                n += 1
        self.mp4_path = final_path
        if self.match_start_dt is None:
            self.match_start_dt = datetime.fromtimestamp(self.session_created_at)

    @property
    def running(self):
        return self.proc is not None and self.proc.poll() is None

    def elapsed_from_kickoff(self):
        if self.match_start_dt is None:
            return time.time() - self.session_created_at
        return time.time() - self.match_start_dt.timestamp()

    def max_duration_exceeded(self):
        return time.time() - self.session_created_at > self.cfg.get("max_live_hours", 4) * 3600

    def start(self, source):
        if self.proc is not None and self.proc.poll() is None:
            return False
        if self.proc is not None:
            self._finish_processes()
        self.source_url = source.get("sourceUrl") or ""
        self.source_name = source.get("sourceName") or ""
        signed = sign_live(self.api, self.source_url)
        self.part_index += 1
        part_base = safe_name(f"{self.session_base}_part{self.part_index:02d}", 190)
        self.current_ts_path = self.out_dir / (part_base + ".ts")
        ff_log = self.out_dir / (part_base + ".ffmpeg.log")
        self.ff_log_handle = open(ff_log, "wb")
        cmd = [
            str(self.ffmpeg),
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "warning",
            "-i",
            signed,
            "-c",
            "copy",
            "-f",
            "mpegts",
            "-y",
            str(self.current_ts_path),
        ]
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=self.ff_log_handle,
            stderr=self.ff_log_handle,
        )
        if self.cfg.get("prevent_sleep", True) and Path("/usr/bin/caffeinate").exists():
            self.caff = subprocess.Popen(
                ["/usr/bin/caffeinate", "-i", "-w", str(self.proc.pid)]
            )
        self.log.info(
            "live recording part started match=%s part=%s source=%s pid=%s file=%s",
            self.match_id,
            self.part_index,
            self.source_name,
            self.proc.pid,
            self.current_ts_path.name,
        )
        time.sleep(3)
        if self.proc.poll() is not None:
            self.log.warning(
                "ffmpeg exited immediately match=%s part=%s rc=%s",
                self.match_id,
                self.part_index,
                self.proc.returncode,
            )
            self._finish_processes()
            return False
        self.part_paths.append(self.current_ts_path)
        return True

    def _finish_processes(self):
        if self.proc is not None and self.proc.poll() is None:
            try:
                self.proc.send_signal(signal.SIGINT)
            except ProcessLookupError:
                pass
            try:
                self.proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                try:
                    self.proc.terminate()
                    self.proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=5)
        if self.ff_log_handle is not None:
            try:
                self.ff_log_handle.close()
            except Exception:
                pass
            self.ff_log_handle = None
        if self.caff is not None:
            try:
                self.caff.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.caff.terminate()
            self.caff = None
        self.proc = None

    def finalize(self):
        self.log.info(
            "finalizing live recording match=%s parts=%s elapsed=%.1fs",
            self.match_id,
            len(self.part_paths),
            self.elapsed_from_kickoff(),
        )
        self._finish_processes()
        valid_parts = [p for p in self.part_paths if p.exists() and p.stat().st_size > 0]
        if not valid_parts:
            self.log.warning("live recording produced no parts match=%s", self.match_id)
            return
        self.part_paths = valid_parts
        self.log.info(
            "live parts match=%s count=%s total_bytes=%s",
            self.match_id,
            len(valid_parts),
            sum(p.stat().st_size for p in valid_parts),
        )
        self._remux()
        if self.mp4_path.exists() and self.mp4_path.stat().st_size > 0:
            try:
                destinations = upload_destinations(self.cfg, self.match)
                meta = {
                    "matchID": self.match_id,
                    "homeTeamName": self.match.get("homeTeamName"),
                    "awayTeamName": self.match.get("awayTeamName"),
                    "roundName": self.match.get("roundName"),
                    "destinations": destinations,
                }
                meta_path = self.mp4_path.with_suffix(".destinations.json")
                meta_path.write_text(
                    json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                self.log.info(
                    "upload destinations match=%s file=%s destinations=%s",
                    self.match_id,
                    self.mp4_path.name,
                    destinations,
                )
            except Exception:
                self.log.exception("failed to write upload destinations match=%s", self.match_id)

    def stop(self):
        self.finalize()

    def _remux(self):
        if not self.mp4_path or not self.part_paths:
            return
        list_path = self.out_dir / (self.session_base + ".concat.txt")
        lines = []
        for p in self.part_paths:
            escaped = str(p).replace("'", "'\\''")
            lines.append(f"file '{escaped}'\n")
        list_path.write_text("".join(lines), encoding="utf-8")
        cmd = [
            str(self.ffmpeg),
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "warning",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(list_path),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            "-y",
            str(self.mp4_path),
        ]
        remux_log = self.out_dir / (self.session_base + ".remux.log")
        self.log.info("remuxing match=%s parts=%s", self.match_id, len(self.part_paths))
        with open(remux_log, "ab") as logf:
            r = subprocess.run(cmd, stdout=logf, stderr=logf)
        if r.returncode == 0 and self.mp4_path.exists() and self.mp4_path.stat().st_size > 0:
            for p in self.part_paths:
                p.unlink(missing_ok=True)
            list_path.unlink(missing_ok=True)
            self.log.info(
                "remux ok match=%s file=%s bytes=%s",
                self.match_id,
                self.mp4_path.name,
                self.mp4_path.stat().st_size,
            )
        else:
            self.log.warning(
                "remux failed match=%s rc=%s; parts kept", self.match_id, r.returncode
            )


class VodWorker(threading.Thread):
    def __init__(self, task_queue, api, cfg, state, stop_event, logger_obj):
        super().__init__(daemon=True)
        self.q = task_queue
        self.api = api
        self.cfg = cfg
        self.state = state
        self.stop_event = stop_event
        self.log = logger_obj

    def run(self):
        while not self.stop_event.is_set():
            try:
                task = self.q.get(timeout=1)
            except queue.Empty:
                continue
            try:
                self._process(task)
            except AuthError as e:
                self.log.error("VOD download auth error: %s", e)
            except Exception:
                self.log.exception("VOD download failed")
            finally:
                self.q.task_done()

    def _process(self, task):
        match, video = task
        video_id = str(video.get("id") or "")
        if not video_id:
            return
        if self.state.is_downloaded(video_id):
            return
        raw_url = video.get("url")
        if not raw_url:
            return
        if video.get("isArchive"):
            self.log.info("skip archived video=%s match=%s", video_id, match.get("matchID"))
            return
        dt, date_part, base = match_date_and_label(match)
        title = safe_name(video.get("title") or "video")
        sub = safe_name(video.get("subName") or "")
        name = safe_name(f"{title}_{sub}_{video_id[:8]}", 180)
        out_dir = (
            RECORDINGS_DIR
            / safe_name(self.cfg["competition_name"])
            / "replay"
            / date_part
            / base
        )
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / (name + ".mp4")
        if out_path.exists() and out_path.stat().st_size > 0:
            self.state.mark_downloaded(video_id)
            return
        tmp_path = out_path.with_suffix(".mp4.part")
        self.log.info("signing VOD video=%s match=%s title=%s", video_id, match.get("matchID"), title)
        for attempt in range(3):
            try:
                signed = sign_video(self.api, raw_url)
                cmd = [
                    "curl",
                    "-L",
                    "--fail",
                    "--silent",
                    "--show-error",
                    "--retry",
                    "3",
                    "--retry-delay",
                    "2",
                    "-o",
                    str(tmp_path),
                    signed,
                ]
                r = subprocess.run(cmd)
                if r.returncode == 0 and tmp_path.exists() and tmp_path.stat().st_size > 0:
                    tmp_path.replace(out_path)
                    self.state.mark_downloaded(video_id)
                    self.log.info(
                        "VOD downloaded match=%s video=%s file=%s bytes=%s",
                        match.get("matchID"),
                        video_id,
                        out_path.name,
                        out_path.stat().st_size,
                    )
                    return
                self.log.warning(
                    "VOD attempt %s failed code=%s match=%s video=%s",
                    attempt + 1,
                    r.returncode,
                    match.get("matchID"),
                    video_id,
                )
            except AuthError:
                raise
            except Exception as e:
                self.log.warning(
                    "VOD attempt %s error match=%s video=%s: %s",
                    attempt + 1,
                    match.get("matchID"),
                    video_id,
                    e,
                )
            time.sleep(5 * (attempt + 1))
        self.log.error("VOD gave up match=%s video=%s", match.get("matchID"), video_id)


class UploadWorker(threading.Thread):
    def __init__(self, task_queue, cfg, state, stop_event, logger_obj, priority_event=None):
        super().__init__(daemon=True)
        self.q = task_queue
        self.cfg = cfg
        self.state = state
        self.stop_event = stop_event
        self.log = logger_obj
        self.priority_event = priority_event or threading.Event()
        self.log_dir = Path.home() / "Library/Logs/XQMRecorder_uploads"

    def run(self):
        while not self.stop_event.is_set():
            try:
                item = self.q.get(timeout=1)
            except queue.Empty:
                continue
            if isinstance(item, tuple) and len(item) >= 3:
                priority = item[0]
                path = item[2]
                destinations = item[3] if len(item) > 3 else None
            else:
                priority = 1
                path = item
                destinations = None
            if priority == 0:
                self.priority_event.clear()
            try:
                result = self._upload(path, priority, destinations)
                if result == "paused":
                    self.q.put((1, time.time_ns(), path, destinations))
                    self.log.info("requeued paused Baidu upload file=%s", path)
            except Exception:
                self.log.exception("Baidu upload worker error file=%s", path)
            finally:
                self.q.task_done()

    def _upload(self, path, priority=1, destinations=None):
        path = Path(path)
        if not path.exists():
            self.log.warning("Baidu upload source missing: %s", path)
            return
        if self.state.is_uploaded(str(path)):
            return
        if not self.cfg.get("baidu_upload"):
            return
        binary = self.cfg.get("baidu_pcs_go") or ""
        remote_dir = str(self.cfg.get("baidu_remote_dir") or "").strip().rstrip("/")
        if destinations is None:
            destinations = [remote_dir] if remote_dir else []
        destinations = [
            str(d).strip().rstrip("/") for d in destinations if str(d).strip()
        ]
        if not binary or not Path(binary).exists():
            self.log.error("BaiduPCS-Go not found: %s", binary)
            return
        if not destinations:
            self.log.error("no Baidu upload destinations configured")
            return
        sync_script = Path(__file__).with_name("baidu_session_sync.py")
        if sync_script.exists():
            try:
                sr = subprocess.run(
                    [sys.executable, str(sync_script)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=60,
                )
                if sr.returncode == 0:
                    self.log.info("refreshed Baidu session before upload file=%s", path.name)
                else:
                    self.log.warning(
                        "Baidu session refresh failed rc=%s before upload file=%s",
                        sr.returncode,
                        path.name,
                    )
            except Exception:
                self.log.exception(
                    "Baidu session refresh error before upload file=%s", path.name
                )
        for dest in destinations:
            try:
                r = subprocess.run(
                    [str(binary), "mkdir", dest],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=30,
                )
                if r.returncode == 0:
                    self.log.info("ensured Baidu destination folder=%s", dest)
                else:
                    self.log.info(
                        "Baidu destination folder mkdir returned rc=%s (may already exist)=%s",
                        r.returncode,
                        dest,
                    )
            except Exception:
                self.log.exception(
                    "failed to ensure Baidu destination folder=%s", dest
                )
        policy = self.cfg.get("baidu_upload_policy", "rsync")
        retry = int(self.cfg.get("baidu_upload_retry", 5) or 5)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.log_dir / (path.stem + ".upload.log")
        cmd = [
            str(binary),
            "upload",
            str(path),
            destinations[0],
            f"--policy={policy}",
            "--retry",
            str(retry),
        ]
        self.log.info(
            "Baidu upload starting file=%s destinations=%s", path.name, destinations
        )
        rc = None
        paused = False
        try:
            with open(log_path, "ab") as logf:
                logf.write(
                    ("# DESTINATIONS: " + json.dumps(destinations, ensure_ascii=False) + "\n").encode("utf-8")
                )
                logf.flush()
                proc = subprocess.Popen(
                    cmd, stdin=subprocess.DEVNULL, stdout=logf, stderr=logf
                )
                caff = None
                if self.cfg.get("prevent_sleep", True) and Path("/usr/bin/caffeinate").exists():
                    caff = subprocess.Popen(
                        ["/usr/bin/caffeinate", "-i", "-w", str(proc.pid)]
                    )
                if priority > 0:
                    while proc.poll() is None:
                        if self.priority_event.is_set():
                            paused = True
                            self.log.info(
                                "Baidu upload pausing file=%s to make room for priority upload",
                                path.name,
                            )
                            proc.terminate()
                            try:
                                proc.wait(timeout=10)
                            except subprocess.TimeoutExpired:
                                proc.kill()
                            break
                        time.sleep(0.5)
                    if not paused:
                        rc = proc.returncode
                else:
                    rc = proc.wait()
                if caff is not None:
                    try:
                        caff.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        caff.terminate()
        except Exception:
            self.log.exception("Baidu upload launch error file=%s", path.name)
            return
        if paused:
            self.log.info("Baidu upload paused file=%s; will retry after priority upload", path.name)
            return "paused"
        if rc == 0:
            for dest in destinations[1:]:
                src = f"{destinations[0]}/{path.name}"
                copy_log = self.log_dir / (path.stem + ".copy.log")
                self.log.info(
                    "Baidu server-side copy file=%s from=%s to=%s",
                    path.name,
                    src,
                    dest,
                )
                cr = None
                try:
                    with open(copy_log, "ab") as logf:
                        cr = subprocess.run(
                            [str(binary), "cp", src, dest],
                            stdin=subprocess.DEVNULL,
                            stdout=logf,
                            stderr=logf,
                            timeout=300,
                        )
                except Exception:
                    self.log.exception(
                        "Baidu server-side copy error file=%s dest=%s", path.name, dest
                    )
                if cr is None or cr.returncode != 0:
                    self.log.warning(
                        "Baidu server-side copy failed file=%s dest=%s; retrying via upload",
                        path.name,
                        dest,
                    )
                    try:
                        with open(copy_log, "ab") as logf:
                            cr = subprocess.run(
                                [
                                    str(binary),
                                    "upload",
                                    str(path),
                                    dest,
                                    f"--policy={policy}",
                                    "--retry",
                                    str(retry),
                                ],
                                stdin=subprocess.DEVNULL,
                                stdout=logf,
                                stderr=logf,
                                timeout=1200,
                            )
                    except Exception:
                        self.log.exception(
                            "Baidu secondary upload error file=%s dest=%s", path.name, dest
                        )
                if cr is None or cr.returncode != 0:
                    self.log.warning(
                        "Baidu secondary upload failed file=%s dest=%s", path.name, dest
                    )
                    return
            self.state.mark_uploaded(str(path))
            self.log.info(
                "Baidu upload success file=%s bytes=%s destinations=%s log=%s",
                path.name,
                path.stat().st_size,
                destinations,
                log_path,
            )
        else:
            self.log.warning(
                "Baidu upload failed file=%s rc=%s log=%s", path.name, rc, log_path
            )


def maybe_enqueue_vod(api, cfg, match, state, q, pending_vod, logger_obj):
    if not cfg.get("download_vod", True):
        return
    mid = int(match.get("matchID"))
    if match.get("status") not in FINISH_CODES:
        return
    if not (match.get("isHaveRecord") or match.get("isHaveCollectVideo")):
        return
    dt = parse_date(match.get("date") or "")
    lookback = cfg.get("vod_lookback_days", 14)
    if dt is not None and datetime.now() - dt > timedelta(days=lookback):
        return
    interval = cfg.get("vod_check_interval_seconds", 600)
    last = state.get_vod_check(mid)
    if last and time.time() - last < interval:
        return
    try:
        if not verify_video_access(api, cfg, mid):
            logger_obj.info("VOD access not purchased match=%s", mid)
            state.set_vod_check(mid, time.time())
            return
        videos = fetch_match_videos(api, cfg, mid)
    except AuthError:
        raise
    except ApiError as e:
        logger_obj.warning("VOD check failed match=%s: %s", mid, e)
        return
    state.set_vod_check(mid, time.time())
    for v in videos:
        vid = str(v.get("id") or "")
        if not vid or vid in pending_vod or state.is_downloaded(vid):
            continue
        if v.get("isArchive") or not v.get("url"):
            continue
        pending_vod.add(vid)
        q.put((match, v))
        logger_obj.info("queued VOD match=%s video=%s title=%s", mid, vid, v.get("title"))


def start_live_recording(api, cfg, match, ffmpeg, logger_obj, source_attempts, existing=None):
    mid = int(match.get("matchID"))
    try:
        sources = get_live_sources(api, cfg, mid)
    except AuthError:
        raise
    except ApiError as e:
        logger_obj.warning("live sources failed match=%s: %s", mid, e)
        return existing
    if not sources:
        logger_obj.info("live match has no sources yet match=%s", mid)
        return existing
    rec = existing
    if rec is None:
        rec = LiveRecorder(match, api, cfg, ffmpeg, logger_obj)
    start_idx = source_attempts.get(mid, 0) % len(sources)
    for offset in range(len(sources)):
        src = sources[(start_idx + offset) % len(sources)]
        try:
            if rec.start(src):
                source_attempts[mid] = (start_idx + offset + 1) % len(sources)
                return rec
        except AuthError:
            raise
        except Exception as e:
            logger_obj.warning(
                "live source start failed match=%s source=%s: %s",
                mid,
                src.get("sourceName"),
                e,
            )
        try:
            rec._finish_processes()
        except Exception:
            pass
    if existing is not None:
        # Keep the session alive so an already-recorded part is not lost.
        return existing
    return None


def run(args):
    setup_logging()
    cfg = load_config()
    if args.competition_id is not None:
        cfg["competition_id"] = args.competition_id
    if args.season_id is not None:
        cfg["season_id"] = args.season_id
    api = ApiClient()
    state = StateStore()
    ffmpeg = find_ffmpeg()
    if ffmpeg is None:
        logger.error("ffmpeg not found; live recording disabled")
    logger.info(
        "monitor starting competition=%s id=%s season=%s sport=%s poll=%ss",
        cfg.get("competition_name"),
        cfg.get("competition_id"),
        cfg.get("season_id"),
        cfg.get("sport_type"),
        cfg.get("poll_seconds"),
    )
    if not TOKEN_FILE.exists():
        logger.error("token file missing: %s", TOKEN_FILE)

    stop_event = threading.Event()

    def handle_signal(signum, frame):
        logger.info("received signal %s; stopping", signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    task_queue: "queue.Queue" = queue.Queue()
    worker = VodWorker(task_queue, api, cfg, state, stop_event, logger)
    worker.start()

    upload_queue: "queue.PriorityQueue" = queue.PriorityQueue()
    upload_seq = itertools.count()
    priority_event = threading.Event()
    upload_worker = UploadWorker(
        upload_queue, cfg, state, stop_event, logger, priority_event=priority_event
    )
    upload_worker.start()

    active = {}
    source_attempts = {}
    pending_vod = set()
    paywall_blocked_until = {}
    last_summary = 0.0
    cycles = 0

    def enqueue_upload(rec):
        if not cfg.get("baidu_upload"):
            return
        path = getattr(rec, "mp4_path", None)
        if not path or not path.exists() or path.stat().st_size <= 0:
            return
        if state.is_uploaded(str(path)):
            return
        if not upload_match_allowed(cfg, getattr(rec, "match_id", None)):
            logger.info(
                "upload skipped by upload_whitelist match=%s file=%s; local recording retained",
                getattr(rec, "match_id", None),
                path.name,
            )
            return
        priority = 0 if is_priority_upload(cfg, getattr(rec, "match", {})) else 1
        destinations = upload_destinations(cfg, getattr(rec, "match", {}))
        upload_queue.put((priority, next(upload_seq), path, destinations))
        if priority == 0 and cfg.get("upload_preempt_priority", True):
            priority_event.set()
        logger.info(
            "queued Baidu upload match=%s file=%s priority=%s destinations=%s",
            rec.match_id,
            path.name,
            priority,
            destinations,
        )

    def enqueue_existing_uploads():
        if not cfg.get("baidu_upload"):
            return
        root = RECORDINGS_DIR / safe_name(cfg["competition_name"])
        if not root.exists():
            return
        for p in sorted(root.rglob("*.mp4")):
            if p.is_file() and p.stat().st_size > 0 and not state.is_uploaded(str(p)):
                priority = 0 if is_priority_upload(cfg, p.name) else 1
                destinations = None
                match_id = None
                meta_path = p.with_suffix(".destinations.json")
                if meta_path.exists():
                    try:
                        meta = json.loads(meta_path.read_text(encoding="utf-8"))
                        destinations = meta.get("destinations")
                        match_id = meta.get("matchID")
                    except Exception:
                        destinations = None
                if not upload_match_allowed(cfg, match_id):
                    logger.info(
                        "existing local video skipped by upload_whitelist match=%s file=%s",
                        match_id,
                        p.name,
                    )
                    continue
                if not destinations:
                    destinations = upload_destinations(cfg, {})
                logger.info(
                    "queuing existing local video for Baidu upload: %s (priority=%s destinations=%s)",
                    p.name,
                    priority,
                    destinations,
                )
                upload_queue.put((priority, next(upload_seq), p, destinations))
                if priority == 0 and cfg.get("upload_preempt_priority", True):
                    priority_event.set()

    def write_status(matches_now, live_now, finished_now):
        try:
            now = datetime.now()
            upcoming = []
            for m in matches_now:
                st = m.get("status")
                dt = parse_date(m.get("date") or "")
                if st in FINISH_CODES:
                    continue
                if st not in LIVE_CODES and (dt is None or dt < now - timedelta(hours=2)):
                    continue
                upcoming.append(
                    {
                        "matchID": m.get("matchID"),
                        "date": m.get("date"),
                        "status": st,
                        "roundName": m.get("roundName"),
                        "competitionName": m.get("competitionName"),
                        "homeTeamName": m.get("homeTeamName"),
                        "awayTeamName": m.get("awayTeamName"),
                        "homeScoreAll": m.get("homeScoreAll"),
                        "awayScoreAll": m.get("awayScoreAll"),
                    }
                )
            upcoming.sort(key=lambda x: (x.get("date") or "", x.get("matchID") or 0))
            active_list = []
            for mid, rec in active.items():
                mm = rec.match or {}
                active_list.append(
                    {
                        "matchID": mid,
                        "homeTeamName": mm.get("homeTeamName"),
                        "awayTeamName": mm.get("awayTeamName"),
                        "date": mm.get("date"),
                        "running": bool(rec.running),
                        "parts": len(rec.part_paths),
                        "elapsed_seconds": round(rec.elapsed_from_kickoff(), 1),
                        "source": rec.source_name,
                        "mp4": str(rec.mp4_path) if rec.mp4_path else None,
                    }
                )
            live_list = [
                {
                    "matchID": m.get("matchID"),
                    "date": m.get("date"),
                    "homeTeamName": m.get("homeTeamName"),
                    "awayTeamName": m.get("awayTeamName"),
                    "status": m.get("status"),
                }
                for m in live_now
            ]
            payload = {
                "updated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
                "pid": os.getpid(),
                "cycle": cycles,
                "competition": cfg.get("competition_name"),
                "competition_id": cfg.get("competition_id"),
                "matches_total": len(matches_now),
                "live_count": len(live_now),
                "finished_count": len(finished_now),
                "live_matches": live_list,
                "upcoming": upcoming[:20],
                "active_recordings": active_list,
                "queued_upload": upload_queue.qsize(),
                "queued_vod": task_queue.qsize(),
                "baidu_upload": bool(cfg.get("baidu_upload")),
                "baidu_remote_dir": cfg.get("baidu_remote_dir") or "",
                "upload_priority_teams": cfg.get("upload_priority_teams") or [],
                "upload_preempt_priority": bool(cfg.get("upload_preempt_priority", True)),
                "local_root": str(RECORDINGS_DIR / safe_name(cfg["competition_name"])),
            }
            tmp = STATUS_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, STATUS_FILE)
        except Exception:
            logger.exception("failed to write monitor status")

    enqueue_existing_uploads()

    def stop_all():
        for mid, rec in list(active.items()):
            try:
                rec.stop()
            except Exception:
                logger.exception("failed stopping recorder match=%s", mid)
            active.pop(mid, None)

    try:
        while not stop_event.is_set():
            cycles += 1
            try:
                matches = fetch_schedule(api, cfg)
            except AuthError as e:
                logger.error("schedule auth error: %s", e)
                stop_event.wait(60)
                continue
            except Exception:
                logger.exception("schedule fetch failed")
                stop_event.wait(30)
                continue

            only_ids = {
                int(x)
                for x in (cfg.get("only_match_ids") or [])
                if str(x).strip().isdigit()
            }
            if only_ids:
                matches = [
                    m for m in matches if int(m.get("matchID") or 0) in only_ids
                ]

            live_matches = [m for m in matches if m.get("status") in LIVE_CODES]
            finished_matches = [m for m in matches if m.get("status") in FINISH_CODES]

            # Active recordings: only finalize when the match has ended and it is
            # already more than min_live_minutes since kickoff. Early stream drops
            # are treated as interruptions and trigger reconnect attempts.
            min_live_seconds = cfg.get("min_live_minutes", 90) * 60
            for mid, rec in list(active.items()):
                try:
                    info = fetch_match_info(api, cfg, mid)
                    status = info.get("status")
                except AuthError as e:
                    logger.error("match status auth error match=%s: %s", mid, e)
                    continue
                except Exception as e:
                    logger.warning("match status failed match=%s: %s", mid, e)
                    continue
                elapsed = rec.elapsed_from_kickoff()
                if rec.max_duration_exceeded():
                    logger.warning(
                        "max live duration reached match=%s elapsed=%.1fs; finalizing", mid, elapsed
                    )
                    rec.finalize()
                    enqueue_upload(rec)
                    active.pop(mid, None)
                    continue
                if status in FINISH_CODES and elapsed > min_live_seconds:
                    logger.info(
                        "match finished and elapsed=%.1fs > %ss; finalizing match=%s",
                        elapsed,
                        min_live_seconds,
                        mid,
                    )
                    rec.finalize()
                    enqueue_upload(rec)
                    active.pop(mid, None)
                    continue
                if status in FINISH_CODES and elapsed <= min_live_seconds:
                    logger.info(
                        "match status=%s but elapsed=%.1fs <= %ss; keep recording/reconnecting match=%s",
                        status,
                        elapsed,
                        min_live_seconds,
                        mid,
                    )
                if not rec.running:
                    logger.info(
                        "live stream interrupted match=%s status=%s elapsed=%.1fs; attempting reconnect",
                        mid,
                        status,
                        elapsed,
                    )
                    try:
                        if ffmpeg:
                            rec = start_live_recording(
                                api,
                                cfg,
                                rec.match,
                                ffmpeg,
                                logger,
                                source_attempts,
                                existing=rec,
                            ) or rec
                        active[mid] = rec
                    except AuthError as e:
                        logger.error("reconnect auth error match=%s: %s", mid, e)
                    except Exception as e:
                        logger.warning("reconnect failed match=%s: %s", mid, e)

            if not args.dry_run:
                for m in live_matches:
                    mid = int(m.get("matchID"))
                    if mid in active:
                        continue
                    now = time.time()
                    if paywall_blocked_until.get(mid, 0) > now:
                        continue
                    try:
                        if not verify_live_access(api, cfg, mid):
                            logger.info("live access not purchased; skip match=%s", mid)
                            paywall_blocked_until[mid] = now + 300
                            continue
                    except AuthError as e:
                        logger.error("live verify auth error match=%s: %s", mid, e)
                        continue
                    except ApiError as e:
                        logger.warning("live verify failed match=%s: %s", mid, e)
                        continue
                    rec = start_live_recording(api, cfg, m, ffmpeg, logger, source_attempts) if ffmpeg else None
                    if rec:
                        active[mid] = rec

                for m in finished_matches:
                    try:
                        maybe_enqueue_vod(api, cfg, m, state, task_queue, pending_vod, logger)
                    except AuthError as e:
                        logger.error("VOD check auth error match=%s: %s", m.get("matchID"), e)
                    except Exception:
                        logger.exception("VOD enqueue failed match=%s", m.get("matchID"))
            else:
                for m in live_matches:
                    logger.info(
                        "[dry-run] would record live match=%s status=%s %s vs %s",
                        m.get("matchID"),
                        m.get("status"),
                        m.get("homeTeamName"),
                        m.get("awayTeamName"),
                    )

            now = time.time()
            if now - last_summary > 300:
                last_summary = now
                logger.info(
                    "cycle=%s matches=%s live=%s finished=%s active=%s queued_vod=%s queued_upload=%s",
                    cycles,
                    len(matches),
                    len(live_matches),
                    len(finished_matches),
                    len(active),
                    task_queue.qsize(),
                    upload_queue.qsize(),
                )
            write_status(matches, live_matches, finished_matches)
            if args.once:
                break
            stop_event.wait(cfg.get("poll_seconds", 30))
    finally:
        stop_all()
        stop_event.set()
        worker.join(timeout=20)
        upload_worker.join(timeout=20)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="run one cycle and exit")
    parser.add_argument("--dry-run", action="store_true", help="do not record or download")
    parser.add_argument("--competition-id", type=int)
    parser.add_argument("--season-id", type=int)
    args = parser.parse_args()
    run(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
