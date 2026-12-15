#!/usr/bin/env python3
"""Refresh BaiduPCS-Go login from the local Baidu Netdisk client's session.

The local client must be running and logged in. Cookie values are passed to the
CLI through its argument list and are never written to the log.
"""
import logging
import sqlite3
import subprocess
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

APP_DIR = Path.home() / "Library/Application Support/XQMRecorder"
BIN = APP_DIR / "bin" / "BaiduPCS-Go"
COOKIE_DB = (
    Path.home()
    / "Library/Containers/com.baidu.netdisk/Data/Library/Application Support/baidunetdisk/Cookies"
)
LOG_FILE = Path.home() / "Library/Logs/XQMBaiduSession.log"


def setup_logging():
    logger = logging.getLogger("baidusession")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(LOG_FILE, maxBytes=512 * 1024, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    return logger


def read_cookies(logger):
    if not COOKIE_DB.exists():
        raise RuntimeError(f"Baidu Netdisk cookie DB not found: {COOKIE_DB}")
    con = sqlite3.connect(f"file:{COOKIE_DB}?mode=ro", uri=True)
    try:
        rows = con.execute(
            """
            SELECT name, host_key, value, expires_utc, last_access_utc
            FROM cookies
            WHERE host_key LIKE '%baidu.com%' AND value IS NOT NULL AND value != ''
            """
        ).fetchall()
    finally:
        con.close()
    wanted = [
        ("BAIDUID", [".baidu.com"]),
        ("BDUSS", [".pan.baidu.com", ".baidu.com"]),
        ("BDUSS_BFESS", [".baidu.com"]),
        ("STOKEN", [".pan.baidu.com", ".passport.baidu.com"]),
        ("STOKEN_BFESS", [".passport.baidu.com"]),
        ("PTOKEN", [".passport.baidu.com"]),
        ("UBI", [".passport.baidu.com"]),
        ("PANPSC", [".pan.baidu.com"]),
        ("PANWEB", [".pan.baidu.com"]),
    ]
    by_name = {}
    for name, host, value, expires_utc, last_access_utc in rows:
        by_name.setdefault(name, {})[host] = value
    chosen = []
    for name, hosts in wanted:
        for host in hosts:
            value = by_name.get(name, {}).get(host)
            if value:
                chosen.append((name, value))
                break
    if not any(name == "BDUSS" for name, _ in chosen):
        raise RuntimeError("local Baidu Netdisk client has no BDUSS cookie")
    if not any(name == "STOKEN" for name, _ in chosen):
        raise RuntimeError("local Baidu Netdisk client has no STOKEN cookie")
    return "; ".join(f"{name}={value}" for name, value in chosen)


def main():
    logger = setup_logging()
    if not BIN.exists():
        logger.error("BaiduPCS-Go binary missing: %s", BIN)
        return 1
    try:
        cookies = read_cookies(logger)
    except Exception as e:
        logger.error("cannot read local Baidu Netdisk session: %s", e)
        return 1
    logger.info("refreshing BaiduPCS-Go session from local Baidu Netdisk client")
    try:
        r = subprocess.run(
            [str(BIN), "login", f"-cookies={cookies}"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except Exception as e:
        logger.exception("BaiduPCS-Go login failed: %s", e)
        return 1
    out = (r.stdout or "").strip().replace("\n", " ")
    err = (r.stderr or "").strip().replace("\n", " ")
    if r.returncode == 0:
        logger.info("BaiduPCS-Go login refresh succeeded: %s", (out or err)[:240])
        return 0
    logger.error("BaiduPCS-Go login refresh failed rc=%s: %s %s", r.returncode, out[:240], err[:240])
    return 1


if __name__ == "__main__":
    sys.exit(main())
