"""默认参数、配置读取、北京时间和日志。"""
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BEIJING = timezone(timedelta(hours=8))
DEFAULTS = {
    "base": "https://xyyhis.buaa.edu.cn/wehospital",
    "casService": "https://xyyhis.buaa.edu.cn/wehospital/microsite/nav/index",
    "username": "", "password": "", "cookie": "",
    "userAgent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                 "(KHTML, like Gecko) Chrome/116.0.0.0 Safari/537.36 "
                 "MicroMessenger/8.0 wxwork/3.5.0.4370 wxworklocal/3.5.0.4370",
    "casUserAgent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "departmentName": "口腔科", "departmentCode": "", "date": "", "doctor": "",
    "preferredRanges": [], "patientId": "", "patientCard": "",
    "startDate": "", "startTime": "", "durationMinutes": 5,
    "minIntervalMs": 1500, "jitterMs": 700, "maxCandidates": 6,
    "minRequestIntervalMs": 2000, "maxBackoffMs": 120000,
    "maxConsecutiveErrors": 5,
    "departmentCachePath": "departments.json", "departmentCacheMaxAgeHours": 168,
}


def timestamp(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=BEIJING)).timestamp()


def load_config(filename=None):
    path = Path(filename or os.environ.get("BOOK_CONFIG") or ROOT / "config.json")
    cfg = {**DEFAULTS, **json.loads(path.read_text(encoding="utf-8-sig"))}
    cfg["startDate"] = cfg["startDate"].strip()
    cfg["startTime"] = cfg["startTime"].strip().replace("：", ":")
    return cfg


def log(message):
    print(f"[{datetime.now(BEIJING):%H:%M:%S}] {message}", flush=True)

