"""查看/刷新科室入口、挂号、取消最近一次待支付锁号。"""
import argparse
import json
import os
import random
import re
import time
import uuid
from contextlib import closing
from datetime import datetime, timezone
from urllib.parse import urlencode, urlsplit

import requests

from client import Client, quiet_hours, retry_after
from config import BEIJING, ROOT, load_config, log, timestamp
from parsers import (parse_cancel_candidates, parse_cards, parse_departments,
                     parse_links, parse_patient, parse_slots)


def read_catalog(cfg):
    try:
        data = json.loads((ROOT / cfg["departmentCachePath"]).read_text(encoding="utf-8-sig"))
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    return data if data["version"] == 1 and data["base"] == cfg["base"].rstrip("/") else None


def write_catalog(cfg, data):
    path = (ROOT / cfg["departmentCachePath"])
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def select_department(rows, name):
    if not name.strip():
        raise ValueError("departmentName 不能为空。")
    matches = [r for r in rows if r["name"] == name] or [r for r in rows if name in r["name"]]
    if len(matches) > 1:
        raise ValueError("科室名称匹配多个结果：" + "、".join(r["name"] for r in matches) + "。请填写完整名称或 departmentCode。")
    return matches[0] if matches else None


def department_entry(row):
    if len(row["entries"]) != 1:
        raise ValueError(f"「{row['name']}」有 {len(row['entries'])} 个预约入口，请查看 departments 并填写 departmentCode。")
    return row["entries"][0]["departmentCode"]


def list_departments(client, cfg):
    client.ensure_session()
    recent = client.department_page
    if recent and time.monotonic() - recent["at"] < 60:
        rows = parse_departments(recent["text"], cfg["base"])
        if rows:
            return rows
    for path in ("/opregister/choosedept?v=5", "/opregister/choosedept", "/opregister/choosedept?v=6"):
        response = client.get(path)
        rows = parse_departments(response.text, cfg["base"]) if response.status_code == 200 else []
        if rows:
            return rows
    raise ValueError("科室页未解析到列表。")


def fetch_department(client, cfg, row):
    entries = row["entries"]
    if not entries and row["locId"]:
        response = client.post("/opregister/getConsultant", {"locId": row["locId"]})
        data = response.json()
        if str(data["code"]) != "0":
            raise ValueError("getConsultant 未返回有效入口。")
        entries = parse_links(data.get("html") or "", cfg["base"])
    return {"locId": row["locId"], "name": row["name"], "entries": entries,
            "status": "ok" if entries else "unavailable", "updatedAt": datetime.now(timezone.utc).isoformat()}


PREFERENCE_WARNED = set()


def _time_window(value):
    text = str(value or "").strip()
    text = text.replace("：", ":").replace("–", "-").replace("—", "-").replace("－", "-")
    text = re.sub(r"\s+", "", text)
    match = re.fullmatch(r"(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})", text)
    if not match:
        return None
    start_hour, start_minute, end_hour, end_minute = (int(part) for part in match.groups())
    start = start_hour * 60 + start_minute
    end = end_hour * 60 + end_minute
    return (start, end) if end > start else None


def _normalized_range(value):
    text = str(value or "").strip()
    text = text.replace("：", ":").replace("–", "-").replace("—", "-").replace("－", "-")
    return re.sub(r"\s+", "", text)


def pick_range(card, slots, preferred):
    pool = slots or ([card["timeRangeStr"]] if card.get("timeRangeStr") else [])
    if not pool:
        return ""
    if isinstance(preferred, str):
        preferred = [preferred]
    preferred = [value for value in (preferred or []) if str(value).strip()]
    if not preferred:
        return pool[0]

    # 1) 字面完全一致（兼容站点整段放号，如 9:30-11:00）
    normalized = {_normalized_range(slot): slot for slot in pool}
    for value in preferred:
        key = _normalized_range(value)
        if key in normalized:
            return normalized[key]

    # 2) 把偏好当窗口：只选完全落在窗口内的时段
    windows = [window for window in (_time_window(value) for value in preferred) if window]
    if not windows:
        return ""
    for window_start, window_end in windows:
        for slot in pool:
            slot_window = _time_window(slot)
            if slot_window and slot_window[0] >= window_start and slot_window[1] <= window_end:
                return slot

    # 3) 没有匹配就返回空，由调用方跳过；绝不回退到第一个时段
    return ""


def available(candidate):
    card = candidate["card"]
    return bool(card.get("scheduleCode") and card.get("status") != "S" and (
        candidate["slots"] or (candidate["flag"] == "N" and card.get("timeRangeStr"))))


def collect_candidates(client, cfg):
    data = client.post("/opregister/getschedoclist", {"departmentCode": cfg["departmentCode"], "schDate": cfg["date"]}).json()
    if str(data["code"]) != "0":
        if re.search(r"频繁|验证码|封禁|登录", data.get("msg") or ""):
            raise RuntimeError(data["msg"])
        notice = f"号源接口 code={data['code']} msg={data.get('msg', '')}"
        if notice != getattr(client, "schedule_notice", None):
            log(notice)
            client.schedule_notice = notice
        return []
    client.schedule_notice = None
    cards = parse_cards(data.get("html") or "")
    matching = [card for card in cards if card["status"] != "S" and (not cfg["doctor"] or cfg["doctor"] in card["doctor"])]
    candidates = []
    for card in matching[:cfg["maxCandidates"]]:
        data = client.post("/opregister/getscheduleinfo", {"scheduleCode": card["scheduleCode"]}).json()
        ok = str(data["code"]) == "0"
        candidates.append({"card": card, "slots": parse_slots(data.get("html") or "") if ok else [],
                           "flag": (data.get("regInfo") or {}).get("timeRangeFlag") if ok else None})
    return candidates


def lock_candidates(client, cfg, candidates, failures):
    for item in candidates:
        if not available(item):
            continue
        if quiet_hours():
            log("目前不在预约时段（00:00–07:00），停止锁号。")
            return "stop", failures
        card = item["card"]
        selected = pick_range(card, item["slots"], cfg["preferredRanges"])
        if not selected:
            key = (card["scheduleCode"], str(cfg["preferredRanges"]))
            if key not in PREFERENCE_WARNED:
                PREFERENCE_WARNED.add(key)
                options = ", ".join(item["slots"]) or card.get("timeRangeStr") or "无"
                log(f"跳过 {card['doctor']} {card['admTime']}：可约 {options} 不在偏好 {cfg['preferredRanges']} 内")
            continue
        if not (cfg["patientId"] and cfg["patientCard"]):
            adm_time = card["admTime"] if re.search(r"\d{1,2}:\d{2}", card["admTime"]) else card["admTime"] + " " + selected.split("-")[0]
            query = urlencode({"scheduleId": card["scheduleCode"], "doctorName": card["doctor"],
                               "deptName": card["dept"] or cfg["departmentName"], "admTime": adm_time,
                               "fee": card["fee"], "appFlag": "", "timeRange": selected})
            response = client.get("/opregister/confirmregister?" + query)
            patient = parse_patient(response.text)
            if not patient.get("patientId") or not patient.get("patientCard"):
                raise RuntimeError("确认页缺少就诊人信息，请检查绑定状态。")
            cfg.update({key: patient[key] for key in ("patientId", "patientCard")})
            log("已从确认页获取当前就诊人。")
        log(f"尝试锁号：{card['doctor']} {card['admTime']} {selected}")
        response = client.post("/opregister/lockorder", {"scheduleCode": card["scheduleCode"],
            "timeRange": selected, "patientId": cfg["patientId"], "patientCard": cfg["patientCard"]})
        data = response.json()
        if str(data["code"]) == "0":
            if not data.get("tradeNo"):
                log("接口报告锁号成功但未返回订单号，请在官方页面核对，勿重复抢号。")
                return "success", 0
            url = cfg["base"].rstrip("/") + "/pay/payinfo?" + urlencode({
                "hisTradeNo": data["tradeNo"], "payType": "1", "subject": "挂号费",
                "patientId": data.get("patientId") or cfg["patientId"],
            })
            print("\n========== 锁号成功 ==========")
            print(f"医生：{card['doctor']}  时间：{card['admTime']} {selected}")
            print(f"tradeNo：{data['tradeNo']}")
            print(f"lockAlert：{data.get('lockAlert') or '(无)'}")
            print(f"支付链接：{url}")
            print("请尽快在官方页面完成支付，订单有效期以官方提示为准。")
            (ROOT / ".last-lock.json").write_text(json.dumps({
                "base": cfg["base"].rstrip("/"), "tradeNo": str(data["tradeNo"]),
            }, ensure_ascii=False), encoding="utf-8")
            print("不想支付时，运行 main.py cancel 取消这次锁号。")
            return "success", 0
        message = str(data.get("msg") or "")
        log(f"锁号失败：{message or data['code']}")
        if re.search(r"待付费|待支付|已有预约|重复", message):
            log("已有预约或待支付订单，停止。")
            return "stop", failures
        failures += 1
        if failures >= 5:
            log("连续 5 次明确锁号失败，停止。")
            return "stop", failures
    return "failed", failures


def main(argv=None):
    parser = argparse.ArgumentParser(description="i北航校医院预约辅助脚本；默认 run 会真实锁号。", allow_abbrev=False)
    parser.add_argument("command", nargs="?", default="run", choices=("run", "departments", "cancel"),
                        help="run 挂号；departments 查看科室；cancel 取消最近一次待支付锁号")
    parser.add_argument("--refresh", action="store_true", help="刷新全部科室入口，仅用于 departments")
    args = parser.parse_args(argv)
    if args.refresh and args.command != "departments":
        parser.error("--refresh 仅用于 departments。")
    cfg = load_config()
    if args.command == "run" and not cfg["date"]:
        raise ValueError("配置缺少 date（YYYY-MM-DD）。")
    if args.command == "cancel":
        receipt = ROOT / ".last-lock.json" 
        if not receipt.exists():
            log("没有本脚本保存的锁号记录，请在官方页面取消已有锁号。")
            return 1
        order = json.loads(receipt.read_text(encoding="utf-8"))
        if order["base"] != cfg["base"].rstrip("/"):
            raise ValueError("锁号记录与当前医院地址不一致。")
    if args.command == "run":
        now = time.time()
        start = timestamp(f"{cfg['startDate']} {cfg['startTime']}") if cfg["startDate"] or cfg["startTime"] else now
        duration = cfg["durationMinutes"] * 60
        end_at = start + duration
        if end_at <= now:
            raise ValueError("开始日期、时间加持续时长已过期，请更新开始时间。")
        if quiet_hours():
            log("目前不在预约时段（00:00–07:00）。")
            return 0
        lock_path = ROOT / ".booking.lock"
        with lock_path.open("x", encoding="utf-8") as stream:
            json.dump({"pid": os.getpid()}, stream)
    try:
        with closing(Client(cfg)) as client:
            if args.command == "run":
                client.deadline = end_at
                log(f"计划开始：{datetime.fromtimestamp(start, BEIJING):%Y-%m-%d %H:%M:%S}，"
                    f"持续 {cfg['durationMinutes']:g} 分钟（北京时间）。")
            if args.command == "departments":
                catalog = None if args.refresh else read_catalog(cfg)
                if not catalog or not catalog["departments"]:
                    rows = list_departments(client, cfg)
                    catalog = {"version": 1, "base": cfg["base"].rstrip("/"), "scannedAt": None, "complete": False,
                               "departments": [{**row, "status": "pending", "updatedAt": None} for row in rows]}
                    write_catalog(cfg, catalog)
                    for index, row in enumerate(rows):
                        catalog["departments"][index] = fetch_department(client, cfg, row)
                        write_catalog(cfg, catalog)
                        log(f"科室目录 {index + 1}/{len(rows)}：{row['name']}")
                    catalog["scannedAt"] = datetime.now(timezone.utc).isoformat()
                    catalog["complete"] = True
                    write_catalog(cfg, catalog)
                log(f"科室目录：{ROOT / cfg['departmentCachePath']}" + ("" if catalog["complete"] else "（部分目录）"))
                count = 0
                for row in catalog["departments"]:
                    print(f"  {row['name']} | locId={row['locId'] or '-'} | {row['status']} | {row.get('updatedAt') or '-'}")
                    for entry in row["entries"]:
                        count += 1
                        print(f"    {entry.get('label') or ''}")
                log(f"共 {len(catalog['departments'])} 个科室、{count} 个预约入口。")
                return 0
            if args.command == "run" and not cfg["departmentCode"]:
                catalog = read_catalog(cfg)
                cached = select_department(catalog["departments"], cfg["departmentName"]) if catalog else None
                fresh = (cached and cached["status"] == "ok" and cached["entries"]
                         and cfg["departmentCacheMaxAgeHours"] > 0
                         and -300 <= time.time() - timestamp(cached["updatedAt"]) <= cfg["departmentCacheMaxAgeHours"] * 3600)
                if fresh:
                    cfg["departmentCode"] = department_entry(cached)
                    log(f"复用科室缓存：{cached['name']} → {cfg['departmentCode']}")
                else:
                    hit = select_department(list_departments(client, cfg), cfg["departmentName"])
                    if not hit:
                        raise ValueError(f"未找到科室「{cfg['departmentName']}」。")
                    row = fetch_department(client, cfg, hit)
                    catalog = catalog or {"version": 1, "base": cfg["base"].rstrip("/"), "scannedAt": None, "complete": False, "departments": []}
                    catalog["departments"] = [r for r in catalog["departments"] if not (r["locId"] == row["locId"] if row["locId"] else r["name"] == row["name"])] + [row]
                    write_catalog(cfg, catalog)
                    cfg["departmentCode"] = department_entry(row)
            client.ensure_session()
            if args.command == "cancel":
                candidates = {}
                for path in ("/patcenter/opapplist?v=6", "/patcenter/opregisterlist?extra=out"):
                    response = client.get(path)
                    if response.status_code != 200:
                        continue
                    for candidate in parse_cancel_candidates(response.text, cfg["base"].rstrip("/") + path, order["tradeNo"]):
                        key = (candidate["method"], candidate["url"], tuple(sorted(candidate.get("data", {}).items())))
                        candidates[key] = candidate
                    if candidates:
                        break
                if len(candidates) != 1:
                    log("记录页未能唯一识别这笔待支付订单的取消入口，请在官方页面核对。")
                    return 1
                picked = next(iter(candidates.values()))
                base = cfg["base"].rstrip("/")
                url = picked["url"]
                target, origin = urlsplit(url), urlsplit(base)
                if (target.scheme, target.netloc) != (origin.scheme, origin.netloc) or not target.path.startswith(origin.path.rstrip("/") + "/"):
                    raise ValueError("取消地址必须位于当前医院服务内。")
                method, data = picked["method"], picked.get("data", {})
                log("取消最近一次待支付锁号。")
                response = client.post(url, data) if method == "POST" else client.get(url, params=data)
                result = response.json()
                if str(result["code"]) == "0":
                    receipt.unlink()
                    log("已取消锁号。")
                    return 0
                log(f"取消未成功：{result.get('msg') or result['code']}")
                return 1

            # run：预检命中立即尝试，否则等待计划时间，再进入同一套查询和锁号逻辑。
            lock_failures = 0
            candidates = collect_candidates(client, cfg)
            if any(available(item) for item in candidates):
                log("预检有可约号源，立即尝试。")
                end_at = client.deadline = min(end_at, time.time() + duration)
                result, lock_failures = lock_candidates(client, cfg, candidates, lock_failures)
                if result != "failed":
                    return 0 if result == "success" else 1
            else:
                wake = start - 5 * 60
                if wake > time.time():
                    log(f"预检暂无号源，{datetime.fromtimestamp(wake, BEIJING):%m-%d %H:%M:%S} 再检查会话（北京时间）。")
                    time.sleep(wake - time.time())
                    client.ensure_session(refresh=True)
                if start > time.time():
                    log(f"等待到 {cfg['startDate']} {cfg['startTime']}（北京时间）。")
                    time.sleep(max(0, start - time.time()))
            errors = relogins = attempt = 0
            while time.time() < end_at:
                if quiet_hours():
                    log("目前不在预约时段（00:00–07:00），停止。")
                    return 1
                attempt += 1
                delay = (cfg["minIntervalMs"] + random.random() * cfg["jitterMs"]) / 1000
                try:
                    candidates = collect_candidates(client, cfg)
                except (requests.ConnectionError, requests.Timeout, requests.HTTPError) as error:
                    response = error.response
                    status = response.status_code if response is not None else None
                    if status == 401 or (response is not None and response.is_redirect):
                        if not cfg["username"] or relogins or time.time() + 30 >= end_at:
                            raise
                        relogins += 1
                        log("会话失效，等待 30 秒后重新登录（最多一次）。")
                        time.sleep(30)
                        client.ensure_session(refresh=True)
                        continue
                    if status is not None and status != 429 and status < 500:
                        raise
                    errors += 1
                    if errors >= cfg["maxConsecutiveErrors"]:
                        raise
                    server_delay = retry_after(response.headers.get("Retry-After")) if response is not None else 0
                    if status == 429:
                        server_delay = max(30, server_delay)
                    delay = max(min(cfg["maxBackoffMs"] / 1000, 5 * 2 ** min(errors - 1, 10)), server_delay)
                    log(f"第 {attempt} 轮请求异常，等待 {delay:.0f} 秒后再查询。")
                    time.sleep(max(0, min(delay, end_at - time.time())))
                    continue
                # 提交不在查询重试范围内；锁号结果不明时直接结束。
                result, lock_failures = lock_candidates(client, cfg, candidates, lock_failures)
                if result != "failed":
                    return 0 if result == "success" else 1
                errors = 0
                if attempt % 30 == 0:
                    log(f"第 {attempt} 轮：暂无可约号源。")
                time.sleep(max(0, min(delay, end_at - time.time())))
            log("超时未抢到号。")
            return 1
    except TimeoutError as error:
        log(str(error))
        return 1
    finally:
        if args.command == "run":
            lock_path.unlink(missing_ok=True)


if __name__ == "__main__":
    main()

