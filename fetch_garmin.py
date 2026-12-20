import os
import sys
import datetime
from collections import defaultdict
import requests
from garminconnect import Garmin

USER_ID = "00000000-0000-0000-0000-000000000001"
HTTP_TIMEOUT = 30
FINAL_CHECK_HOUR = 11  # 满 11:00 后做一次终版睡眠分校对，捕获佳明回笼觉/重算修正

EMAIL = os.environ.get("GARMIN_EMAIL", "").strip()
PASSWORD = os.environ.get("GARMIN_PASSWORD", "").strip()
SUPABASE_URL = os.environ["SUPABASE_URL"].strip().rstrip("/")
SUPABASE_KEY = (
    os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    or os.environ["SUPABASE_KEY"].strip()
)
RUN_GARMIN = os.environ.get("RUN_GARMIN", "true").strip().lower() == "true"
FORCE_GARMIN = os.environ.get("FORCE_GARMIN", "false").strip().lower() == "true"

BASE_HEADERS = {
    "apikey": SUPABASE_KEY,
    "Authorization": f"Bearer {SUPABASE_KEY}",
    "Content-Type": "application/json",
}
REPR_HEADERS = {**BASE_HEADERS, "Prefer": "return=representation"}
UPSERT_HEADERS = {**BASE_HEADERS, "Prefer": "resolution=merge-duplicates,return=minimal"}

OFFSET_TO_IANA = {
    420: "Asia/Bangkok",
    480: "Asia/Shanghai",
    540: "Asia/Tokyo",
    330: "Asia/Kolkata",
    240: "Asia/Dubai",
    60: "Europe/Berlin",
    0: "UTC",
    -300: "America/New_York",
    -480: "America/Los_Angeles",
}


def log(msg):
    print(msg, flush=True)


def to_int(val):
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(round(float(val)))
    except Exception:
        return None


def to_float(val, ndigits=1):
    if val is None or isinstance(val, bool):
        return None
    try:
        return round(float(val), ndigits)
    except Exception:
        return None


def sec_to_min(val):
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(round(float(val) / 60.0))
    except Exception:
        return None


def safe_get(obj, *keys, default=None):
    cur = obj
    for k in keys:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(k)
        if cur is None:
            return default
    return cur


def safe_call(fn, *args, label="", **kwargs):
    try:
        return fn(*args, **kwargs)
    except Exception as e:
        log(f"[跳过] {label or fn.__name__}: {str(e)[:160]}")
        return None


def sb_req(method, path, *, json_body=None, headers=None, ok=(200, 201, 204)):
    r = requests.request(
        method,
        f"{SUPABASE_URL}{path}",
        json=json_body,
        headers=headers or BASE_HEADERS,
        timeout=HTTP_TIMEOUT,
    )
    if r.status_code not in ok:
        raise RuntimeError(f"Supabase {method} {path} 失败 HTTP {r.status_code}: {r.text[:300]}")
    return r


def update_app_config(fields):
    fields = {**fields, "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat()}
    sb_req("PATCH", f"/rest/v1/app_config?user_id=eq.{USER_ID}", json_body=fields)


def get_app_config():
    rows = sb_req("GET", f"/rest/v1/app_config?user_id=eq.{USER_ID}&limit=1", headers=REPR_HEADERS).json()
    if rows:
        return rows[0]
    default_cfg = {
        "user_id": USER_ID,
        "timezone_iana": "Asia/Bangkok",
        "tz_offset_min": 420,
        "unworn_mode": False,
        "health_meta": {},
    }
    sb_req("POST", "/rest/v1/app_config?on_conflict=user_id", json_body=default_cfg, headers=UPSERT_HEADERS)
    return default_cfg


def make_tz(offset_min):
    return datetime.timezone(datetime.timedelta(minutes=int(offset_min)))


def ms_to_utc_iso(ts_ms):
    if ts_ms is None:
        return None
    return datetime.datetime.fromtimestamp(ts_ms / 1000.0, tz=datetime.timezone.utc).isoformat()


def ms_to_local_dt(ts_ms, tz):
    if ts_ms is None:
        return None
    return datetime.datetime.fromtimestamp(ts_ms / 1000.0, tz=tz)


def detect_tz_offset_min(sleep_dto, hr_data, fallback_offset):
    pairs = [
        (safe_get(sleep_dto, "sleepEndTimestampLocal"), safe_get(sleep_dto, "sleepEndTimestampGMT")),
        (safe_get(sleep_dto, "sleepStartTimestampLocal"), safe_get(sleep_dto, "sleepStartTimestampGMT")),
        (safe_get(hr_data, "startTimestampLocal"), safe_get(hr_data, "startTimestampGMT")),
    ]
    for loc_ms, gmt_ms in pairs:
        if isinstance(loc_ms, (int, float)) and isinstance(gmt_ms, (int, float)):
            diff_min = int(round((loc_ms - gmt_ms) / 60000.0))
            if -720 <= diff_min <= 840 and diff_min % 15 == 0:
                return diff_min
    return fallback_offset


def offset_to_iana(offset_min, current_iana, current_offset):
    if offset_min == current_offset and current_iana:
        return current_iana
    if offset_min in OFFSET_TO_IANA:
        return OFFSET_TO_IANA[offset_min]
    hrs = offset_min // 60
    sign = "-" if hrs >= 0 else "+"
    return f"Etc/GMT{sign}{abs(hrs)}"


def physio_date_for_local_dt(dt_local):
    return (dt_local - datetime.timedelta(hours=4)).date().isoformat()


def parse_gmt_iso(iso_str):
    if not iso_str:
        return None
    try:
        s = str(iso_str).strip().replace(" ", "T").replace("Z", "+00:00")
        if "+" not in s[10:] and "-" not in s[10:]:
            s += "+00:00"
        return datetime.datetime.fromisoformat(s).astimezone(datetime.timezone.utc)
    except Exception:
        return None


def trigger_brain_if_ready(cfg, physio_date):
    health_meta = cfg.get("health_meta") or {}
    if not health_meta.get("brain_ready"):
        log("[提示] 第 3 层 brain-api 尚未上线，本次仅完成数据落库验收。")
        return
    try:
        r = requests.post(
            f"{SUPABASE_URL}/functions/v1/brain-api",
            headers={
                "apikey": SUPABASE_KEY,
                "Authorization": f"Bearer {SUPABASE_KEY}",
                "Content-Type": "application/json",
            },
            json={"action": "daily_briefing", "physio_date": physio_date},
            timeout=110,
        )
        log(f"brain-api 返回 HTTP {r.status_code}: {r.text[:200]}")
    except Exception as e:
        log(f"[警告] 触发 brain-api 失败（不影响数据落库）: {e}")


def run():
    cfg = get_app_config()
    tz_offset_min = int(cfg.get("tz_offset_min") or 420)
    tz_iana = cfg.get("timezone_iana") or "Asia/Bangkok"
    tz = make_tz(tz_offset_min)

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    now_local = now_utc.astimezone(tz)
    wake_date_obj = (now_local - datetime.timedelta(hours=4)).date()
    physio_date_obj = wake_date_obj - datetime.timedelta(days=1)
    prev_date_obj = wake_date_obj - datetime.timedelta(days=2)

    wake_date = wake_date_obj.isoformat()
    physio_date = physio_date_obj.isoformat()
    prev_date = prev_date_obj.isoformat()

    log(f"=== 同步启动 | 本地 {now_local.strftime('%Y-%m-%d %H:%M')} ({tz_iana}) | 生理日 {physio_date} / 醒来日 {wake_date} ===")

    # 0. 手动触发默认不登录 Garmin（防止误点触发 429）
    if not RUN_GARMIN:
        log("RUN_GARMIN=false，跳过 Garmin 登录，直接退出。")
        update_app_config({"last_sync_at": now_utc.isoformat(), "last_sync_status": "skipped_manual", "last_sync_error": None})
        return

    # 1. 摘表自由检查：开启摘表模式时 0 登录秒退，并写一条标准 unworn 行
    unworn_mode = bool(cfg.get("unworn_mode"))
    unworn_until = cfg.get("unworn_until")
    if unworn_mode and unworn_until and wake_date > unworn_until:
        unworn_mode = False
        update_app_config({"unworn_mode": False, "unworn_until": None, "unworn_note": None})

    if unworn_mode and not FORCE_GARMIN:
        log("检测到摘表模式已开启：0 登录跳过 Garmin，写入标准 unworn 标记。")
        sb_req(
            "POST",
            "/rest/v1/daily_physiology?on_conflict=user_id,physio_date",
            json_body={
                "user_id": USER_ID,
                "physio_date": physio_date,
                "wake_date": wake_date,
                "timezone_iana": tz_iana,
                "data_origin": "unworn",
                "wear_coverage_pct": 0,
                "updated_at": now_utc.isoformat(),
            },
            headers=UPSERT_HEADERS,
        )
        update_app_config({"last_sync_at": now_utc.isoformat(), "last_sync_status": "skipped_unworn", "last_sync_error": None})
        trigger_brain_if_ready(cfg, physio_date)
        return

    # 2. 防 429 + 终版睡眠分校对锁
    existing_rows = sb_req(
        "GET",
        f"/rest/v1/daily_physiology?user_id=eq.{USER_ID}&physio_date=eq.{physio_date}&limit=1",
        headers=REPR_HEADERS,
    ).json()
    existing = existing_rows[0] if existing_rows else None
    existing_score = existing.get("sleep_score") if existing else None
    existing_sync_count = int(existing.get("sleep_sync_count") or 0) if existing else 0
    existing_is_outlier = bool(existing.get("is_outlier")) if existing else False

    if not FORCE_GARMIN and existing_score is not None:
        if existing_sync_count >= 2:
            log(f"{physio_date} 已完成终版核对（sleep_score={existing_score}），0 登录秒退。")
            update_app_config({"last_sync_at": now_utc.isoformat(), "last_sync_status": "skipped_complete", "last_sync_error": None})
            return
        if now_local.hour < FINAL_CHECK_HOUR:
            log(f"{physio_date} 初版睡眠已入库（sleep_score={existing_score}），留待 {FINAL_CHECK_HOUR}:00 后做唯一 1 次终版核对，本次 0 登录。")
            update_app_config({"last_sync_at": now_utc.isoformat(), "last_sync_status": "skipped_complete", "last_sync_error": None})
            return
        log(f"已到 {FINAL_CHECK_HOUR}:00+，对 {physio_date} 执行唯一 1 次终版睡眠分校对...")

    # 3. 一次登录 Garmin，全量抓齐 4 大块
    if not EMAIL or not PASSWORD:
        raise RuntimeError("缺少环境变量 GARMIN_EMAIL 或 GARMIN_PASSWORD")
    log("正在登录 Garmin 国际区...")
    client = Garmin(EMAIL, PASSWORD)
    client.login()
    login_at_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    log("Garmin 登录成功，开始拉取全量数据...")

    # 块 A：日级统计、睡眠（严格只取 wake_date，绝不拿前一天顶包）、HRV
    stats_day = safe_call(client.get_stats, physio_date, label=f"get_stats({physio_date})") or {}
    stats_wake = safe_call(client.get_stats, wake_date, label=f"get_stats({wake_date})") or {}
    sleep_wake = safe_call(client.get_sleep_data, wake_date, label=f"get_sleep_data({wake_date})") or {}
    sleep_dto = sleep_wake.get("dailySleepDTO") or {}
    hrv_wake = safe_call(client.get_hrv_data, wake_date, label=f"get_hrv_data({wake_date})") or {}
    hrv_summary = hrv_wake.get("hrvSummary") or {}

    # 块 B：全天 + 跨午夜 24h 全维度切片（同时拉 physio_date 与 wake_date）
    hr_day = safe_call(client.get_heart_rates, physio_date, label=f"get_heart_rates({physio_date})") or {}
    hr_wake = safe_call(client.get_heart_rates, wake_date, label=f"get_heart_rates({wake_date})") or {}
    stress_day = safe_call(client.get_stress_data, physio_date, label=f"get_stress_data({physio_date})") or {}
    stress_wake = safe_call(client.get_stress_data, wake_date, label=f"get_stress_data({wake_date})") or {}
    steps_day = safe_call(client.get_steps_data, physio_date, label=f"get_steps_data({physio_date})") or []
    steps_wake = safe_call(client.get_steps_data, wake_date, label=f"get_steps_data({wake_date})") or []
    resp_day = safe_call(client.get_respiration_data, physio_date, label=f"get_respiration_data({physio_date})") or {}
    resp_wake = safe_call(client.get_respiration_data, wake_date, label=f"get_respiration_data({wake_date})") or {}
    spo2_day = safe_call(client.get_spo2_data, physio_date, label=f"get_spo2_data({physio_date})") or {}
    spo2_wake = safe_call(client.get_spo2_data, wake_date, label=f"get_spo2_data({wake_date})") or {}

    # 块 C：高阶训练状态（手表不支持时显式记 NULL）
    readiness = safe_call(client.get_training_readiness, wake_date, label="get_training_readiness")
    t_status = safe_call(client.get_training_status, wake_date, label="get_training_status")
    body_comp = safe_call(client.get_body_composition, wake_date, label="get_body_composition")

    # 块 D：主动运动实锤记录
    activities = safe_call(client.get_activities_by_date, prev_date, wake_date, label="get_activities_by_date") or []

    # 4. 动态时区跟随（从手表本地/GMT 差值自动推导）
    detected_offset = detect_tz_offset_min(sleep_dto, hr_wake or hr_day, tz_offset_min)
    if detected_offset != tz_offset_min:
        tz_iana = offset_to_iana(detected_offset, tz_iana, tz_offset_min)
        tz_offset_min = detected_offset
        tz = make_tz(tz_offset_min)
        log(f"检测到手表时区变更，自动切换为 {tz_iana} (UTC{tz_offset_min // 60:+d})")

    # 5. 校验睡眠归属日期，彻底杜绝旧睡眠顶包
    sleep_start_ms = sleep_dto.get("sleepStartTimestampGMT")
    sleep_end_ms = sleep_dto.get("sleepEndTimestampGMT")
    sleep_score = to_int(safe_get(sleep_dto, "sleepScores", "overall", "value"))
    if sleep_end_ms is not None:
        end_local_date = ms_to_local_dt(sleep_end_ms, tz).date()
        if end_local_date != wake_date_obj:
            log(f"[拦截] Garmin 返回的睡眠结束日为 {end_local_date}，并非今早 {wake_date}，拒绝冒充，记为空。")
            sleep_dto = {}
            sleep_start_ms = None
            sleep_end_ms = None
            sleep_score = None

    # 6. 合并 2 天全维度时间轴并按 (slice_date, hour) 唯一切片（零重复）
    b_hr = defaultdict(dict)       # (slice_date, hour) -> {ts_ms: hr}
    b_stress = defaultdict(dict)   # (slice_date, hour) -> {ts_ms: stress}
    b_bb = defaultdict(dict)       # (slice_date, hour) -> {ts_ms: bb}
    b_steps = defaultdict(int)     # (slice_date, hour) -> steps
    b_resp = defaultdict(list)     # (slice_date, hour) -> [resp]
    b_spo2 = defaultdict(list)     # (slice_date, hour) -> [spo2]
    all_bb_points = {}             # ts_ms -> bb

    for src in (hr_day, hr_wake):
        for item in (src.get("heartRateValues") or []):
            if not item or len(item) < 2 or item[0] is None or item[1] is None:
                continue
            ts_ms, hr = int(item[0]), to_int(item[1])
            if hr is None or not (25 <= hr <= 240):
                continue
            dt = ms_to_local_dt(ts_ms, tz)
            b_hr[(dt.date().isoformat(), dt.hour)][ts_ms] = hr

    for src in (stress_day, stress_wake):
        for item in (src.get("stressValuesArray") or []):
            if not item or len(item) < 2 or item[0] is None or item[1] is None:
                continue
            ts_ms, sv = int(item[0]), to_int(item[1])
            if sv is None or not (1 <= sv <= 100):
                continue
            dt = ms_to_local_dt(ts_ms, tz)
            b_stress[(dt.date().isoformat(), dt.hour)][ts_ms] = sv

        for item in (src.get("bodyBatteryValuesArray") or []):
            if not item or item[0] is None:
                continue
            ts_ms = int(item[0])
            lvl = None
            if len(item) >= 3 and isinstance(item[2], (int, float)):
                lvl = to_int(item[2])
            elif len(item) >= 2 and isinstance(item[1], (int, float)):
                lvl = to_int(item[1])
            if lvl is not None and 0 <= lvl <= 100:
                all_bb_points[ts_ms] = lvl
                dt = ms_to_local_dt(ts_ms, tz)
                b_bb[(dt.date().isoformat(), dt.hour)][ts_ms] = lvl

    for src in (steps_day, steps_wake):
        if not isinstance(src, list):
            continue
        seen_seg = set()
        for seg in src:
            sg = seg.get("startGMT")
            st = to_int(seg.get("steps"))
            if not sg or st is None or sg in seen_seg:
                continue
            seen_seg.add(sg)
            dt_utc = parse_gmt_iso(sg)
            if dt_utc:
                dt_loc = dt_utc.astimezone(tz)
                b_steps[(dt_loc.date().isoformat(), dt_loc.hour)] += st

    for src in (resp_day, resp_wake):
        for item in (src.get("respirationValuesArray") or []):
            if item and len(item) >= 2 and isinstance(item[1], (int, float)) and item[1] > 0:
                dt = ms_to_local_dt(int(item[0]), tz)
                b_resp[(dt.date().isoformat(), dt.hour)].append(float(item[1]))

    for src in (spo2_day, spo2_wake):
        for item in (src.get("spO2HourlyAverages") or []):
            if item and len(item) >= 2 and isinstance(item[1], (int, float)) and item[1] > 50:
                dt = ms_to_local_dt(int(item[0]), tz)
                b_spo2[(dt.date().isoformat(), dt.hour)].append(float(item[1]))

    all_keys = sorted(
        set(b_hr) | set(b_stress) | set(b_bb) | set(b_steps) | set(b_resp) | set(b_spo2)
    )
    valid_slice_dates = {physio_date, wake_date}
    slice_rows = []
    physio_covered_hours = 0

    for s_date, hr_idx in all_keys:
        if s_date not in valid_slice_dates:
            continue
        dt_probe = datetime.datetime.fromisoformat(f"{s_date}T{hr_idx:02d}:00:00").replace(tzinfo=tz)
        p_date = physio_date_for_local_dt(dt_probe)

        hrs = list(b_hr.get((s_date, hr_idx), {}).values())
        strs = list(b_stress.get((s_date, hr_idx), {}).values())
        bb_items = sorted(b_bb.get((s_date, hr_idx), {}).items(), key=lambda x: x[0])
        resps = b_resp.get((s_date, hr_idx), [])
        spo2s = b_spo2.get((s_date, hr_idx), [])

        if p_date == physio_date and len(hrs) >= 3:
            physio_covered_hours += 1

        bb_start = bb_items[0][1] if bb_items else None
        bb_end = bb_items[-1][1] if bb_items else None
        bb_delta = (bb_end - bb_start) if len(bb_items) >= 2 else None

        slice_rows.append({
            "user_id": USER_ID,
            "slice_date": s_date,
            "hour": hr_idx,
            "physio_date": p_date,
            "hr_avg": to_int(sum(hrs) / len(hrs)) if hrs else None,
            "hr_max": max(hrs) if hrs else None,
            "hr_min": min(hrs) if hrs else None,
            "hr_samples": len(hrs),
            "stress_avg": to_int(sum(strs) / len(strs)) if strs else None,
            "stress_max": max(strs) if strs else None,
            "bb_start": bb_start,
            "bb_end": bb_end,
            "bb_delta": bb_delta,
            "steps": b_steps.get((s_date, hr_idx)) if (s_date, hr_idx) in b_steps else None,
            "resp_avg": to_float(sum(resps) / len(resps), 1) if resps else None,
            "spo2_avg": to_float(sum(spo2s) / len(spo2s), 1) if spo2s else None,
            "updated_at": now_utc.isoformat(),
        })

    if slice_rows:
        sb_req(
            "POST",
            "/rest/v1/timeline_slices?on_conflict=user_id,slice_date,hour",
            json_body=slice_rows,
            headers=UPSERT_HEADERS,
        )
        log(f"timeline_slices 写入成功：{len(slice_rows)} 条小时切片")

    wear_coverage_pct = to_int((physio_covered_hours / 24.0) * 100.0) or 0

    # 7. 锁定睡前电量口径：严格取真实入睡时刻前最后一个有效电量点
    sorted_bb = sorted(all_bb_points.items(), key=lambda x: x[0])
    bb_pre_bed = None
    if sleep_start_ms is not None and sorted_bb:
        before_sleep = [lvl for ts, lvl in sorted_bb if ts <= sleep_start_ms]
        if before_sleep:
            bb_pre_bed = before_sleep[-1]

    bb_morning_peak = to_int(
        stats_wake.get("bodyBatteryHighestValue")
        or stats_wake.get("bodyBatteryMostRecentValue")
    )
    bb_charged = to_int(sleep_wake.get("bodyBatteryChange"))
    if bb_charged is None or bb_charged < 0:
        bb_charged = to_int(stats_wake.get("bodyBatteryChargedValue"))
    bb_drained = to_int(stats_day.get("bodyBatteryDrainedValue"))

    # 8. 组装高阶训练状态与 HRV
    hrv_status = hrv_summary.get("status")
    if hrv_status in ("", "UNKNOWN", "NONE"):
        hrv_status = None
    hrv_night_avg = to_float(hrv_summary.get("lastNightAvg") or sleep_wake.get("avgOvernightHrv"), 1)
    hrv_weekly_avg = to_float(hrv_summary.get("weeklyAvg"), 1)
    hrv_base = hrv_summary.get("baseline") or {}
    hrv_baseline_low = to_int(hrv_base.get("balancedLow") or hrv_base.get("lowUpper"))
    hrv_baseline_high = to_int(hrv_base.get("balancedUpper"))

    readiness_score = None
    if isinstance(readiness, list) and readiness:
        readiness_score = to_int(readiness[0].get("score"))
    elif isinstance(readiness, dict):
        readiness_score = to_int(readiness.get("score"))

    vo2_max = None
    acute_load = None
    chronic_load = None
    training_feedback = None
    if isinstance(t_status, dict):
        vo2_max = to_float(safe_get(t_status, "mostRecentVO2Max", "generic", "vo2MaxPreciseValue"), 1)
        latest_map = safe_get(t_status, "mostRecentTrainingStatus", "latestTrainingStatusData") or {}
        if isinstance(latest_map, dict) and latest_map:
            dev = next(iter(latest_map.values()))
            if isinstance(dev, dict):
                training_feedback = dev.get("trainingStatusFeedbackPhrase")
                ac = dev.get("acuteTrainingLoadDTO") or {}
                acute_load = to_float(ac.get("dailyTrainingLoadAcute"), 1)
                chronic_load = to_float(ac.get("dailyTrainingLoadChronic"), 1)

    weight_kg = None
    body_fat_pct = None
    if isinstance(body_comp, dict):
        ta = body_comp.get("totalAverage") or {}
        if ta.get("weight"):
            weight_kg = to_float(ta["weight"] / 1000.0, 2)
        if ta.get("bodyFat"):
            body_fat_pct = to_float(ta["bodyFat"], 1)

    resting_hr = to_int(stats_wake.get("restingHeartRate") or stats_day.get("restingHeartRate"))

    if sleep_score is not None and wear_coverage_pct >= 50:
        data_origin = "garmin_full"
    elif wear_coverage_pct < 15 and sleep_score is None and resting_hr is None:
        data_origin = "unworn"
    else:
        data_origin = "garmin_partial"

    if sleep_score is not None:
        new_sync_count = 2 if (now_local.hour >= FINAL_CHECK_HOUR or existing_sync_count >= 1) else 1
    else:
        new_sync_count = existing_sync_count

    raw_extra = {
        k: v
        for k, v in {
            "sleep_lowest_spo2": to_float(sleep_dto.get("lowestSpO2Value"), 1),
            "skin_temp_dev_c": to_float(sleep_dto.get("avgSkinTempDeviationC"), 2),
            "hrv_last_night_5min_high": to_int(hrv_summary.get("lastNight5MinHigh")),
            "training_feedback": training_feedback,
            "floors_ascended": to_float(stats_day.get("floorsAscended"), 1),
            "weight_kg": weight_kg,
            "body_fat_pct": body_fat_pct,
            "rhr_7d_avg": to_int(stats_wake.get("lastSevenDaysAvgRestingHeartRate")),
        }.items()
        if v is not None
    }

    physio_row = {
        "user_id": USER_ID,
        "physio_date": physio_date,
        "wake_date": wake_date,
        "timezone_iana": tz_iana,
        "sleep_start_at": ms_to_utc_iso(sleep_start_ms),
        "sleep_end_at": ms_to_utc_iso(sleep_end_ms),
        "sleep_score": sleep_score,
        "sleep_total_min": sec_to_min(sleep_dto.get("sleepTimeSeconds")),
        "sleep_deep_min": sec_to_min(sleep_dto.get("deepSleepSeconds")),
        "sleep_light_min": sec_to_min(sleep_dto.get("lightSleepSeconds")),
        "sleep_rem_min": sec_to_min(sleep_dto.get("remSleepSeconds")),
        "sleep_awake_min": sec_to_min(sleep_dto.get("awakeSleepSeconds")),
        "sleep_nap_min": sec_to_min(sleep_dto.get("napTimeSeconds")),
        "sleep_avg_stress": to_float(sleep_dto.get("avgSleepStress"), 1),
        "sleep_avg_resp": to_float(sleep_dto.get("averageRespirationValue"), 1),
        "sleep_avg_spo2": to_float(sleep_dto.get("averageSpO2Value"), 1),
        "resting_hr": resting_hr,
        "hrv_night_avg": hrv_night_avg,
        "hrv_weekly_avg": hrv_weekly_avg,
        "hrv_status": hrv_status,
        "hrv_baseline_low": hrv_baseline_low,
        "hrv_baseline_high": hrv_baseline_high,
        "bb_pre_bed": bb_pre_bed,
        "bb_morning_peak": bb_morning_peak,
        "bb_charged": bb_charged,
        "bb_drained": bb_drained,
        "steps_total": to_int(stats_day.get("totalSteps")),
        "distance_m": to_float(stats_day.get("totalDistanceMeters"), 1),
        "active_kcal": to_int(stats_day.get("activeKilocalories")),
        "moderate_min": to_int(stats_day.get("moderateIntensityMinutes")),
        "vigorous_min": to_int(stats_day.get("vigorousIntensityMinutes")),
        "stress_day_avg": to_float(stats_day.get("averageStressLevel"), 1),
        "stress_day_max": to_int(stats_day.get("maxStressLevel")),
        "hr_day_min": to_int(stats_day.get("minHeartRate")),
        "hr_day_max": to_int(stats_day.get("maxHeartRate")),
        "training_readiness": readiness_score,
        "acute_load": acute_load,
        "chronic_load": chronic_load,
        "vo2_max": vo2_max,
        "wear_coverage_pct": wear_coverage_pct,
        "data_origin": data_origin,
        "sleep_sync_count": new_sync_count,
        "is_outlier": existing_is_outlier,
        "raw_extra": raw_extra,
        "updated_at": now_utc.isoformat(),
    }

    sb_req(
        "POST",
        "/rest/v1/daily_physiology?on_conflict=user_id,physio_date",
        json_body=physio_row,
        headers=UPSERT_HEADERS,
    )
    log("daily_physiology 写入成功")

    # 9. 写入主动运动实锤记录（workouts）
    workout_rows = []
    for a in activities:
        act_id = a.get("activityId")
        if not act_id:
            continue
        start_utc = parse_gmt_iso(a.get("startTimeGMT"))
        if not start_utc:
            continue
        dur_sec = to_int(a.get("duration")) or 0
        end_utc = start_utc + datetime.timedelta(seconds=dur_sec)
        dist_m = to_float(a.get("distance"), 1)
        avg_pace = None
        if dist_m and dist_m >= 50 and dur_sec > 0:
            avg_pace = to_int(dur_sec / (dist_m / 1000.0))

        hr_zones_raw = safe_call(client.get_activity_hr_in_timezones, act_id, label=f"hr_zones({act_id})")
        hr_zones = {"zones": hr_zones_raw} if isinstance(hr_zones_raw, list) else (hr_zones_raw if isinstance(hr_zones_raw, dict) else {})

        splits_raw = safe_call(client.get_activity_splits, act_id, label=f"splits({act_id})")
        splits = []
        if isinstance(splits_raw, dict) and isinstance(splits_raw.get("lapDTOs"), list):
            splits = [
                {
                    "lap": idx + 1,
                    "duration_sec": to_int(lp.get("duration")),
                    "distance_m": to_float(lp.get("distance"), 1),
                    "hr_avg": to_int(lp.get("averageHR")),
                    "hr_max": to_int(lp.get("maxHR")),
                    "avg_speed_mps": to_float(lp.get("averageSpeed"), 2),
                }
                for idx, lp in enumerate(splits_raw["lapDTOs"][:30])
            ]

        w_extra = {
            k: v
            for k, v in {
                "elevation_gain_m": to_float(a.get("elevationGain"), 1),
                "avg_cadence": to_float(a.get("averageRunningCadenceInStepsPerMinute"), 1),
                "training_effect_label": a.get("trainingEffectLabel"),
                "total_sets": to_int(a.get("totalSets")),
                "total_reps": to_int(a.get("totalReps")),
            }.items()
            if v is not None
        }

        workout_rows.append({
            "user_id": USER_ID,
            "garmin_activity_id": str(act_id),
            "physio_date": physio_date_for_local_dt(start_utc.astimezone(tz)),
            "activity_type": safe_get(a, "activityType", "typeKey"),
            "activity_name": a.get("activityName"),
            "start_at": start_utc.isoformat(),
            "end_at": end_utc.isoformat(),
            "duration_sec": dur_sec,
            "distance_m": dist_m,
            "avg_pace_sec_per_km": avg_pace,
            "calories": to_int(a.get("calories")),
            "hr_avg": to_int(a.get("averageHR")),
            "hr_max": to_int(a.get("maxHR")),
            "training_load": to_float(a.get("activityTrainingLoad"), 1),
            "aerobic_te": to_float(a.get("aerobicTrainingEffect"), 1),
            "anaerobic_te": to_float(a.get("anaerobicTrainingEffect"), 1),
            "hr_zones": hr_zones,
            "splits": splits,
            "raw_extra": w_extra,
        })

    if workout_rows:
        sb_req(
            "POST",
            "/rest/v1/workouts?on_conflict=user_id,garmin_activity_id",
            json_body=workout_rows,
            headers=UPSERT_HEADERS,
        )
        log(f"workouts 写入成功：{len(workout_rows)} 条主动运动")

    # 10. 更新 app_config 健康状态
    new_health_meta = {
        **(cfg.get("health_meta") or {}),
        "latest_physio_date": physio_date,
        "latest_wake_date": wake_date,
        "latest_sleep_score": sleep_score,
        "latest_wear_coverage_pct": wear_coverage_pct,
        "latest_data_origin": data_origin,
        "latest_slices_count": len(slice_rows),
        "latest_workouts_count": len(workout_rows),
    }
    update_app_config({
        "timezone_iana": tz_iana,
        "tz_offset_min": tz_offset_min,
        "last_sync_at": now_utc.isoformat(),
        "last_garmin_login_at": login_at_iso,
        "last_sync_status": "ok",
        "last_sync_error": None,
        "health_meta": new_health_meta,
    })

    # 11. 输出 3 秒对表核对清单
    s_start_txt = ms_to_local_dt(sleep_start_ms, tz).strftime("%H:%M") if sleep_start_ms else "无"
    s_end_txt = ms_to_local_dt(sleep_end_ms, tz).strftime("%H:%M") if sleep_end_ms else "无"
    log("================ 核对清单（对照佳明手表）================")
    log(f"生理日: {physio_date} | 醒来日: {wake_date} | 时区: {tz_iana} (UTC{tz_offset_min // 60:+d})")
    log(f"入睡-起床: {s_start_txt} - {s_end_txt} | 睡眠分: {sleep_score} | 总时长: {physio_row['sleep_total_min']} 分钟")
    log(f"深/浅/REM/醒: {physio_row['sleep_deep_min']}/{physio_row['sleep_light_min']}/{physio_row['sleep_rem_min']}/{physio_row['sleep_awake_min']} 分钟")
    log(f"静息心率: {resting_hr} | 夜间HRV: {hrv_night_avg} ({hrv_status}, 基线 {hrv_baseline_low}-{hrv_baseline_high})")
    log(f"电量: 睡前 {bb_pre_bed} -> 晨起峰值 {bb_morning_peak} (夜充 {bb_charged} / 日耗 {bb_drained})")
    log(f"佩戴覆盖: {wear_coverage_pct}% ({data_origin}) | 小时切片: {len(slice_rows)} 条 | 主动运动: {len(workout_rows)} 条")
    log("=========================================================")

    # 12. 如第 3 层已上线且抓到睡眠分（或满 15:00），自动触发每日研判
    if sleep_score is not None or now_local.hour >= 15:
        trigger_brain_if_ready(cfg, physio_date)


if __name__ == "__main__":
    try:
        run()
    except Exception as err:
        log(f"[致命错误] {err}")
        try:
            update_app_config({
                "last_sync_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "last_sync_status": "error",
                "last_sync_error": str(err)[:500],
            })
        except Exception:
            pass
        sys.exit(1)
