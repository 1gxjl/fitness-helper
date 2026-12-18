import os
import re
import sys
import json
import signal
import datetime
from collections import defaultdict
import requests
from garminconnect import Garmin
from google import genai

# 1. 基础配置与泰国时区（UTC+7）
BKK_TZ = datetime.timezone(datetime.timedelta(hours=7))
MODEL_NAME = "gemini-4-hydrogen"
FINAL_FALLBACK_HOUR = 15  # 泰国时间 15:00 前未出睡眠分则继续等待
HTTP_TIMEOUT = 30
AI_TIMEOUT_SEC = 95
MIN_HOURLY_SAMPLES = 5    # 每小时至少约 10 分钟采样才写入/计入基线
MAX_MEMORY_UPDATES = 5
EXCEPTION_KEEP_DAYS = 14

email = os.environ["GARMIN_EMAIL"].strip()
password = os.environ["GARMIN_PASSWORD"].strip()
supabase_url = os.environ["SUPABASE_URL"].strip().rstrip("/")
supabase_key = (
    os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    or os.environ["SUPABASE_KEY"].strip()
)
gemini_api_key = os.environ["GEMINI_API_KEY"].strip()

now_local = datetime.datetime.now(BKK_TZ)
today = now_local.date()
yesterday_date = today - datetime.timedelta(days=1)
day_before_date = today - datetime.timedelta(days=2)
today_str = today.isoformat()
yesterday = yesterday_date.isoformat()
day_before = day_before_date.isoformat()

base_headers = {
    "apikey": supabase_key,
    "Authorization": f"Bearer {supabase_key}",
    "Content-Type": "application/json",
}
repr_headers = {**base_headers, "Prefer": "return=representation"}
upsert_headers = {**base_headers, "Prefer": "resolution=merge-duplicates,return=minimal"}


def log(msg):
    print(msg, flush=True)


def warn(msg):
    print(f"::warning::{msg}", flush=True)


def safe_get(obj, *keys, default=None):
    cur = obj
    for k in keys:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(k)
        if cur is None:
            return default
    return cur


def round_num(val, digits=1):
    if isinstance(val, (int, float)):
        return round(val, digits)
    return None


def sec_to_min(val):
    if isinstance(val, (int, float)):
        return round(val / 60)
    return None


def normalize_desc(text):
    return re.sub(r"[\s\W_]+", "", (text or "")).lower()


def sb_request(method, path, *, json_body=None, headers=None, allow_status=(200, 201, 204)):
    url = f"{supabase_url}{path}"
    res = requests.request(
        method,
        url,
        json=json_body,
        headers=headers or base_headers,
        timeout=HTTP_TIMEOUT,
    )
    if res.status_code not in allow_status:
        raise RuntimeError(
            f"Supabase {method} {path} 失败: HTTP {res.status_code} | {res.text[:400]}"
        )
    return res


def patch_or_insert_context(date_str, patch_fields, insert_defaults):
    res = sb_request(
        "GET",
        f"/rest/v1/daily_context?date=eq.{date_str}&select=id",
        headers=repr_headers,
    )
    rows = res.json()
    if rows:
        sb_request(
            "PATCH",
            f"/rest/v1/daily_context?id=eq.{rows[0]['id']}",
            json_body=patch_fields,
            headers=base_headers,
        )
        return

    payload = {"date": date_str, **insert_defaults, **patch_fields}
    create_res = requests.post(
        f"{supabase_url}/rest/v1/daily_context",
        json=payload,
        headers=base_headers,
        timeout=HTTP_TIMEOUT,
    )
    if create_res.status_code in (200, 201, 204):
        return
    if create_res.status_code == 409:
        retry = sb_request(
            "GET",
            f"/rest/v1/daily_context?date=eq.{date_str}&select=id",
            headers=repr_headers,
        ).json()
        if retry:
            sb_request(
                "PATCH",
                f"/rest/v1/daily_context?id=eq.{retry[0]['id']}",
                json_body=patch_fields,
                headers=base_headers,
            )
            return
    raise RuntimeError(
        f"Supabase POST daily_context 失败: HTTP {create_res.status_code} | {create_res.text[:400]}"
    )


def analyze_heart_rates(hr_data, target_date):
    raw_hr_values = safe_get(hr_data, "heartRateValues") or []
    day_start_dt = datetime.datetime(target_date.year, target_date.month, target_date.day, 0, 0, 0, tzinfo=BKK_TZ)
    day_end_dt = datetime.datetime(target_date.year, target_date.month, target_date.day, 23, 59, 59, tzinfo=BKK_TZ)
    day_start_ms = int(day_start_dt.timestamp() * 1000)
    day_end_ms = int(day_end_dt.timestamp() * 1000)

    dedup = {}
    for item in raw_hr_values:
        if not item or len(item) < 2:
            continue
        ts_ms, hr = item[0], item[1]
        if not isinstance(ts_ms, (int, float)) or not isinstance(hr, (int, float)):
            continue
        if not (25 <= hr <= 240):
            continue
        ts_int = int(ts_ms)
        if day_start_ms <= ts_int <= day_end_ms:
            dedup[ts_int] = int(hr)

    hr_values = sorted(dedup.items(), key=lambda x: x[0])

    hourly_buckets = defaultdict(list)
    anomalies = []
    hr_gaps = []

    MIN_GAP_MIN = 90
    HR_THRESHOLD = 110
    HARD_DROP_HR = 92
    GRACE_BELOW_MIN = 6
    SPIKE_BREAK_GAP_MIN = 15
    MIN_ACTIVE_MIN = 15

    if not hr_values:
        hr_gaps.append({"time_range": "00:00-23:59", "duration_min": 1440})
        return hr_values, hourly_buckets, anomalies, hr_gaps

    # 首部断档检测（00:00 -> 首条采样）
    first_ts = hr_values[0][0]
    start_gap_min = (first_ts - day_start_ms) / 60000
    if start_gap_min >= MIN_GAP_MIN:
        g_end = datetime.datetime.fromtimestamp(first_ts / 1000, tz=BKK_TZ).strftime("%H:%M")
        hr_gaps.append({"time_range": f"00:00-{g_end}", "duration_min": round(start_gap_min)})

    state = {
        "in_spike": False,
        "start_ts": None,
        "last_high_ts": None,
        "below_since_ts": None,
        "prev_ts": None,
        "hrs": [],
        "active_ms": 0,
    }

    def flush_spike():
        if state["in_spike"] and state["start_ts"] is not None and state["last_high_ts"] is not None:
            active_min = state["active_ms"] / 60000
            span_min = (state["last_high_ts"] - state["start_ts"]) / 60000
            if active_min >= MIN_ACTIVE_MIN and span_min >= MIN_ACTIVE_MIN and state["hrs"]:
                s_str = datetime.datetime.fromtimestamp(state["start_ts"] / 1000, tz=BKK_TZ).strftime("%H:%M")
                e_str = datetime.datetime.fromtimestamp(state["last_high_ts"] / 1000, tz=BKK_TZ).strftime("%H:%M")
                anomalies.append({
                    "time_range": f"{s_str}-{e_str}",
                    "duration_min": round(span_min),
                    "active_min": round(active_min),
                    "avg_hr": round(sum(state["hrs"]) / len(state["hrs"])),
                    "max_hr": max(state["hrs"]),
                })
        state["in_spike"] = False
        state["start_ts"] = None
        state["last_high_ts"] = None
        state["below_since_ts"] = None
        state["hrs"] = []
        state["active_ms"] = 0

    for ts_ms, hr in hr_values:
        dt = datetime.datetime.fromtimestamp(ts_ms / 1000, tz=BKK_TZ)
        hourly_buckets[dt.hour].append(hr)

        prev_ts = state["prev_ts"]
        if prev_ts is not None:
            delta_min = (ts_ms - prev_ts) / 60000
            if delta_min >= MIN_GAP_MIN:
                g_start = datetime.datetime.fromtimestamp(prev_ts / 1000, tz=BKK_TZ).strftime("%H:%M")
                g_end = dt.strftime("%H:%M")
                hr_gaps.append({"time_range": f"{g_start}-{g_end}", "duration_min": round(delta_min)})
            if state["in_spike"] and delta_min >= SPIKE_BREAK_GAP_MIN:
                flush_spike()

        if (
            state["in_spike"]
            and state["below_since_ts"] is not None
            and (ts_ms - state["below_since_ts"]) / 60000 >= GRACE_BELOW_MIN
        ):
            flush_spike()

        if hr >= HR_THRESHOLD:
            if not state["in_spike"]:
                state["in_spike"] = True
                state["start_ts"] = ts_ms
                state["last_high_ts"] = ts_ms
                state["below_since_ts"] = None
                state["hrs"] = [hr]
                state["active_ms"] = 0
            else:
                if state["below_since_ts"] is None and prev_ts is not None:
                    state["active_ms"] += max(0, min(ts_ms - prev_ts, 5 * 60000))
                state["last_high_ts"] = ts_ms
                state["below_since_ts"] = None
                state["hrs"].append(hr)
        elif state["in_spike"]:
            if state["below_since_ts"] is None:
                state["below_since_ts"] = ts_ms
            below_min = (ts_ms - state["below_since_ts"]) / 60000
            if below_min >= GRACE_BELOW_MIN or (hr < HARD_DROP_HR and below_min >= 4):
                flush_spike()
            else:
                state["hrs"].append(hr)

        state["prev_ts"] = ts_ms

    if state["in_spike"]:
        flush_spike()

    # 尾部断档检测（末条采样 -> 23:59）
    last_ts = hr_values[-1][0]
    end_gap_min = (day_end_ms - last_ts) / 60000
    if end_gap_min >= MIN_GAP_MIN:
        g_start = datetime.datetime.fromtimestamp(last_ts / 1000, tz=BKK_TZ).strftime("%H:%M")
        hr_gaps.append({"time_range": f"{g_start}-23:59", "duration_min": round(end_gap_min)})

    return hr_values, hourly_buckets, anomalies, hr_gaps


def extract_combined_metrics(stats_day, stats_wake, sleep_wake, hrv_wake):
    dto = safe_get(sleep_wake, "dailySleepDTO") or {}
    sleep_score = safe_get(dto, "sleepScores", "overall", "value")

    bb_morning = safe_get(stats_wake, "bodyBatteryHighestValue")
    if bb_morning is None:
        bb_morning = safe_get(stats_wake, "bodyBatteryMostRecentValue")

    rhr_morning = safe_get(stats_wake, "restingHeartRate")
    rhr_day = safe_get(stats_day, "restingHeartRate")
    resting_hr = rhr_morning if rhr_morning is not None else rhr_day

    hrv_status = safe_get(hrv_wake, "hrvSummary", "status") or "UNKNOWN"
    hrv_last_night_avg = safe_get(hrv_wake, "hrvSummary", "lastNightAvg")
    if hrv_last_night_avg is None:
        hrv_last_night_avg = safe_get(sleep_wake, "avgOvernightHrv")

    extra = {
        "sleep_total_min": sec_to_min(safe_get(dto, "sleepTimeSeconds")),
        "sleep_deep_min": sec_to_min(safe_get(dto, "deepSleepSeconds")),
        "sleep_light_min": sec_to_min(safe_get(dto, "lightSleepSeconds")),
        "sleep_rem_min": sec_to_min(safe_get(dto, "remSleepSeconds")),
        "sleep_awake_min": sec_to_min(safe_get(dto, "awakeSleepSeconds")),
        "sleep_avg_respiration": round_num(safe_get(dto, "averageRespirationValue")),
        "sleep_avg_spo2": round_num(safe_get(dto, "averageSpO2Value")),
        "sleep_avg_stress": round_num(safe_get(dto, "avgSleepStress")),
        "hrv_last_night_avg": round_num(hrv_last_night_avg),
        "body_battery_morning_peak": bb_morning,
        "body_battery_current": safe_get(stats_wake, "bodyBatteryMostRecentValue"),
        "body_battery_charged": safe_get(stats_wake, "bodyBatteryChargedValue"),
        "body_battery_pre_bed": safe_get(stats_day, "bodyBatteryMostRecentValue"),
        "body_battery_drained_day": safe_get(stats_day, "bodyBatteryDrainedValue"),
        "resting_hr_morning": rhr_morning,
        "resting_hr_day": rhr_day,
        "resting_hr_7d_avg": safe_get(stats_wake, "lastSevenDaysAvgRestingHeartRate") or safe_get(stats_day, "lastSevenDaysAvgRestingHeartRate"),
        "steps": safe_get(stats_day, "totalSteps"),
        "distance_m": safe_get(stats_day, "totalDistanceMeters"),
        "active_kcal": safe_get(stats_day, "activeKilocalories"),
        "moderate_min": safe_get(stats_day, "moderateIntensityMinutes"),
        "vigorous_min": safe_get(stats_day, "vigorousIntensityMinutes"),
        "stress_avg": safe_get(stats_day, "averageStressLevel"),
        "stress_max": safe_get(stats_day, "maxStressLevel"),
        "stress_high_min": sec_to_min(safe_get(stats_day, "highStressDuration")),
        "stress_medium_min": sec_to_min(safe_get(stats_day, "mediumStressDuration")),
        "stress_low_min": sec_to_min(safe_get(stats_day, "lowStressDuration")),
        "stress_rest_min": sec_to_min(safe_get(stats_day, "restStressDuration")),
        "hr_min": safe_get(stats_day, "minHeartRate"),
        "hr_max": safe_get(stats_day, "maxHeartRate"),
    }
    extra = {k: v for k, v in extra.items() if v is not None}
    return sleep_score, hrv_status, bb_morning, resting_hr, extra


def safe_garmin_call(label, fn, *args):
    try:
        return fn(*args) or {}
    except Exception as e:
        log(f"{label} 抓取失败: {e}")
        return {}


class AITimeoutError(TimeoutError):
    pass


def call_gemini_with_timeout(ai_client, prompt):
    def _handler(_signum, _frame):
        raise AITimeoutError(f"{MODEL_NAME} 调用超过 {AI_TIMEOUT_SEC} 秒")

    has_alarm = hasattr(signal, "SIGALRM")
    old_handler = None
    if has_alarm:
        old_handler = signal.signal(signal.SIGALRM, _handler)
        signal.alarm(AI_TIMEOUT_SEC)
    try:
        return ai_client.models.generate_content(
            model=MODEL_NAME,
            contents=prompt,
            config={"response_mime_type": "application/json"},
        )
    finally:
        if has_alarm:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old_handler)


def parse_ai_json_strict(raw_text):
    cleaned = (raw_text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        data = json.loads(cleaned)
    except Exception:
        match = re.search(r"\{[\s\S]*\}", cleaned)
        if not match:
            raise RuntimeError(f"AI 未返回合法 JSON: {cleaned[:300]}")
        data = json.loads(match.group(0))

    if not isinstance(data, dict):
        raise RuntimeError(f"AI 返回 JSON 不是对象: {cleaned[:300]}")

    report_text = data.get("report_text")
    if not isinstance(report_text, str) or not report_text.strip():
        raise RuntimeError(f"AI 返回缺少 report_text: {cleaned[:300]}")
    if report_text.lstrip().startswith("{") and '"report_text"' in report_text:
        raise RuntimeError("AI report_text 异常包含嵌套原始 JSON")
    return data


# ==========================================
# 2. 双重防重复锁：先查数据，再查报告完整性
# ==========================================
log(f"[{now_local.strftime('%Y-%m-%d %H:%M:%S')} UTC+7] 开始巡检结算日 {yesterday}（醒来日 {today_str}）...")

vital_res = sb_request(
    "GET",
    f"/rest/v1/daily_vitals?date=eq.{yesterday}&source=eq.garmin&select=id,sleep_score,hrv_status,body_battery,resting_hr,anomalies,extra_metrics",
    headers=repr_headers,
)
existing_vital = vital_res.json()[0] if vital_res.json() else None

rep_check_res = sb_request(
    "GET",
    f"/rest/v1/daily_reports?date=eq.{yesterday}&select=id,is_complete",
    headers=repr_headers,
)
existing_report = rep_check_res.json()[0] if rep_check_res.json() else None

has_existing_sleep = existing_vital is not None and existing_vital.get("sleep_score") is not None
has_complete_report = existing_report is not None and existing_report.get("is_complete") is True

if has_existing_sleep and has_complete_report:
    log(f"{yesterday} 睡眠数据（sleep_score={existing_vital['sleep_score']}）与完整日报均已存在，直接退出。")
    sys.exit(0)

anomalies = []
hr_gaps = []
hr_sample_count = 0
extra_metrics = {}
yesterday_hourly_summary = {}

if has_existing_sleep and not has_complete_report:
    log(f"{yesterday} 已有睡眠数据但缺少完整日报，跳过登录 Garmin，直接补跑 AI 分析。")
    sleep_score = existing_vital.get("sleep_score")
    hrv_status = existing_vital.get("hrv_status") or "UNKNOWN"
    body_battery = existing_vital.get("body_battery")
    resting_hr = existing_vital.get("resting_hr")
    anomalies = existing_vital.get("anomalies") or []
    extra_metrics = existing_vital.get("extra_metrics") or {}
    hr_gaps = extra_metrics.get("hr_gaps") or []
    hr_sample_count = int(extra_metrics.get("hr_sample_count") or 0)

    y_hr_res = sb_request(
        "GET",
        f"/rest/v1/hourly_hr?date=eq.{yesterday}&select=hour,avg_hr",
        headers=repr_headers,
    )
    for r in y_hr_res.json():
        if r.get("hour") is not None and r.get("avg_hr") is not None:
            yesterday_hourly_summary[r["hour"]] = r["avg_hr"]
else:
    # 3. 登录 Garmin 并抓取（昨天白天过程 + 今天晨起恢复）
    log(f"尚未抓到 {yesterday} 对应的今早（{today_str}）睡眠数据，正在登录 Garmin...")
    client = Garmin(email, password)
    client.login()
    log("Garmin 登录成功，正在拉取生理指标...")

    stats_day = safe_garmin_call(f"get_stats({yesterday})", client.get_stats, yesterday)
    hr_data = safe_garmin_call(f"get_heart_rates({yesterday})", client.get_heart_rates, yesterday)

    stats_wake = safe_garmin_call(f"get_stats({today_str})", client.get_stats, today_str)
    sleep_wake = safe_garmin_call(f"get_sleep_data({today_str})", client.get_sleep_data, today_str)
    hrv_wake = safe_garmin_call(f"get_hrv_data({today_str})", client.get_hrv_data, today_str)

    sleep_score, hrv_status, body_battery, resting_hr, extra_metrics = extract_combined_metrics(
        stats_day, stats_wake, sleep_wake, hrv_wake
    )
    log(f"睡眠日期核对 → wake={today_str}: sleep_score={sleep_score}, hrv={hrv_status}, morning_bb={body_battery}, rhr={resting_hr}")

    sleep_prev_check = None
    if sleep_score is None:
        sleep_prev_check = safe_garmin_call(f"get_sleep_data({yesterday})", client.get_sleep_data, yesterday)
        prev_sc = safe_get(sleep_prev_check, "dailySleepDTO", "sleepScores", "overall", "value")
        log(f"睡眠日期核对 → yesterday={yesterday}: sleep_score={prev_sc}（仅诊断，不混入今早恢复）")

    # 4. 心率清洗、小时聚合、飙升段与首尾断档检测
    hr_values, hourly_buckets, anomalies, hr_gaps = analyze_heart_rates(hr_data, yesterday_date)
    hr_sample_count = len(hr_values)
    extra_metrics["hr_gaps"] = hr_gaps
    extra_metrics["hr_sample_count"] = hr_sample_count
    extra_metrics["wake_date"] = today_str

    # 5. 写入 daily_vitals（依赖 UNIQUE(date, source) 幂等 upsert）
    vitals_payload = {
        "date": yesterday,
        "source": "garmin",
        "sleep_score": sleep_score,
        "hrv_status": hrv_status,
        "body_battery": body_battery,
        "resting_hr": resting_hr,
        "anomalies": anomalies,
        "extra_metrics": extra_metrics,
    }
    sb_request(
        "POST",
        "/rest/v1/daily_vitals?on_conflict=date,source",
        json_body=vitals_payload,
        headers=upsert_headers,
    )
    log(f"daily_vitals 写入成功（心率有效样本 {hr_sample_count}，飙升段 {len(anomalies)}，断档 {len(hr_gaps)}）")

    # 6. 写入 hourly_hr（只写采样充足的小时，防 1-2 点边缘数据污染基线）
    hourly_rows = []
    for hour, hrs in sorted(hourly_buckets.items()):
        if len(hrs) < MIN_HOURLY_SAMPLES:
            continue
        avg_hr = round(sum(hrs) / len(hrs))
        yesterday_hourly_summary[hour] = avg_hr
        hourly_rows.append({"date": yesterday, "hour": hour, "avg_hr": avg_hr, "max_hr": max(hrs)})

    if hourly_rows:
        sb_request(
            "POST",
            "/rest/v1/hourly_hr?on_conflict=date,hour",
            json_body=hourly_rows,
            headers=upsert_headers,
        )
        log(f"hourly_hr 写入成功（有效小时数: {len(hourly_rows)}）")

    # 6.5 仅在最终兜底时段，顺手补抓缺失的前一天（day_before）
    if now_local.hour >= FINAL_FALLBACK_HOUR:
        try:
            db_res = sb_request(
                "GET",
                f"/rest/v1/daily_vitals?date=eq.{day_before}&source=eq.garmin&select=id,sleep_score,anomalies,extra_metrics",
                headers=repr_headers,
            ).json()
            if not db_res or db_res[0].get("sleep_score") is None:
                log(f"检测到 {day_before} 缺睡眠分，趁当前会话补抓一次...")
                db_stats = safe_garmin_call(f"get_stats({day_before})", client.get_stats, day_before)
                db_sleep = sleep_prev_check if sleep_prev_check is not None else safe_garmin_call(f"get_sleep_data({yesterday})", client.get_sleep_data, yesterday)
                db_hrv = safe_garmin_call(f"get_hrv_data({yesterday})", client.get_hrv_data, yesterday)
                db_sc, db_hrv_s, db_bb, db_rhr, db_extra = extract_combined_metrics(db_stats, stats_day, db_sleep, db_hrv)
                if db_sc is not None:
                    old_extra = (db_res[0].get("extra_metrics") or {}) if db_res else {}
                    merged_extra = {**old_extra, **db_extra, "backfilled_on": today_str}
                    db_payload = {
                        "date": day_before,
                        "source": "garmin",
                        "sleep_score": db_sc,
                        "hrv_status": db_hrv_s,
                        "body_battery": db_bb,
                        "resting_hr": db_rhr,
                        "anomalies": (db_res[0].get("anomalies") or []) if db_res else [],
                        "extra_metrics": merged_extra,
                    }
                    sb_request(
                        "POST",
                        "/rest/v1/daily_vitals?on_conflict=date,source",
                        json_body=db_payload,
                        headers=upsert_headers,
                    )
                    log(f"{day_before} 补抓成功（sleep_score={db_sc}）")
        except Exception as e:
            warn(f"{day_before} 补抓跳过: {e}")

    if sleep_score is None and now_local.hour < FINAL_FALLBACK_HOUR:
        log(f"{today_str} 晨起睡眠分尚未同步到云端（当前泰国时间 {now_local.strftime('%H:%M')}），等待下一轮巡检。")
        sys.exit(0)

    if sleep_score is None and existing_report is not None:
        warn(f"{today_str} 已过兜底时间仍未同步到睡眠分，已有兜底报告，跳过重复调用 AI。")
        sys.exit(0)

is_complete_report = sleep_score is not None
if not is_complete_report:
    warn(f"{yesterday} 结算时截至泰国时间 {now_local.strftime('%H:%M')} 仍缺睡眠数据，先生成兜底报告。")

# ==========================================
# 7. 读取三段式闭环上下文（无静默吞错）
# ==========================================
start_30d = (today - datetime.timedelta(days=31)).isoformat()
vitals_history = sb_request(
    "GET",
    f"/rest/v1/daily_vitals?date=gte.{start_30d}&date=lt.{yesterday}&order=date.asc&select=date,sleep_score,body_battery,resting_hr,hrv_status,anomalies,extra_metrics",
    headers=repr_headers,
).json()
prev_day_vital = next((r for r in reversed(vitals_history) if r.get("date") == day_before), None)

start_7d = (today - datetime.timedelta(days=8)).isoformat()
recent_contexts = sb_request(
    "GET",
    f"/rest/v1/daily_context?date=gte.{start_7d}&date=lte.{yesterday}&order=date.asc&select=date,source_status,subjective_feel,user_reply,prompt_question,inferred_note",
    headers=repr_headers,
).json()
y_ctx = next((r for r in recent_contexts if r.get("date") == yesterday), {})
prev_ctx = next((r for r in recent_contexts if r.get("date") == day_before), {})
user_reply = (y_ctx.get("user_reply") or "").strip()
subjective_feel = (y_ctx.get("subjective_feel") or "").strip()
y_prompt_question = (y_ctx.get("prompt_question") or "").strip()

routine_rows = sb_request(
    "GET",
    "/rest/v1/user_routine?order=updated_at.desc&limit=1",
    headers=repr_headers,
).json()
routine = routine_rows[0] if routine_rows else {}

exp_cutoff = (today - datetime.timedelta(days=EXCEPTION_KEEP_DAYS)).isoformat()
sb_request(
    "PATCH",
    f"/rest/v1/ai_memories?memory_type=eq.exception&active=eq.true&date=lt.{exp_cutoff}",
    json_body={"active": False},
    headers=base_headers,
)

core_memories = sb_request(
    "GET",
    "/rest/v1/ai_memories?active=eq.true&memory_type=in.(profile,routine)&order=id.asc&limit=100&select=id,memory_type,time_pattern,description,date",
    headers=repr_headers,
).json()
recent_exceptions = sb_request(
    "GET",
    "/rest/v1/ai_memories?active=eq.true&memory_type=eq.exception&date=gte.{exp_cutoff}&order=date.desc&limit=30&select=id,memory_type,time_pattern,description,date",
    headers=repr_headers,
).json()
memories = core_memories + recent_exceptions

# ==========================================
# 8. 判断 4 态数据状态并回写昨天 daily_context（防覆盖）
# ==========================================
has_sleep = sleep_score is not None
has_daytime = hr_sample_count >= 60 or resting_hr is not None
has_user_input = bool(user_reply or subjective_feel)

if has_sleep and has_user_input:
    source_status = "measured"
    inferred_note = None
elif has_sleep and not has_user_input:
    source_status = "inferred_routine"
    win = (routine.get("workout_window") or "").strip()
    inferred_note = f"未手动记录，结合平时规律（{win}）与心率曲线推断。" if win else "未手动记录，结合心率曲线与已知记忆推断。"
elif not has_sleep and has_user_input:
    source_status = "manual_estimated"
    inferred_note = "缺晨起睡眠恢复数据（已有部分白天记录），按你的描述估算。" if has_daytime else "未检测到手表数据，按你的记录估算负荷。"
else:
    source_status = "context_imputed"
    inferred_note = "缺晨起睡眠数据且未手动记录（已有部分白天记录），仅做谨慎推断。" if has_daytime else "未戴表且未记录，结合前后恢复变化与已知记忆推断。"

patch_or_insert_context(
    yesterday,
    {"source_status": source_status, "inferred_note": inferred_note},
    {"subjective_feel": subjective_feel or None, "user_reply": user_reply or None, "prompt_question": y_prompt_question or None},
)

# ==========================================
# 9. 对比过去 14 天每小时心率基线（优先同日型：工作日/周末）
# ==========================================
start_14d = (today - datetime.timedelta(days=15)).isoformat()
hist_rows = sb_request(
    "GET",
    f"/rest/v1/hourly_hr?date=gte.{start_14d}&date=lt.{yesterday}&select=date,hour,avg_hr",
    headers=repr_headers,
).json()

is_y_weekend = yesterday_date.weekday() >= 5
hour_same_type = defaultdict(list)
hour_all = defaultdict(list)
for r in hist_rows:
    h, val, d_str = r.get("hour"), r.get("avg_hr"), r.get("date")
    if h is None or val is None or not d_str:
        continue
    hour_all[h].append(val)
    if (datetime.date.fromisoformat(d_str).weekday() >= 5) == is_y_weekend:
        hour_same_type[h].append(val)

deviations = []
for hour, y_hr in yesterday_hourly_summary.items():
    same_vals = hour_same_type.get(hour, [])
    all_vals = hour_all.get(hour, [])
    if len(same_vals) >= 3:
        vals, label = same_vals, ("周末基线" if is_y_weekend else "工作日基线")
    elif len(all_vals) >= 3:
        vals, label = all_vals, "全周混合基线"
    else:
        continue
    baseline_avg = round(sum(vals) / len(vals))
    diff = y_hr - baseline_avg
    if abs(diff) >= 12:
        deviations.append(f"{hour:02d}:00 {label}均 {baseline_avg}，昨天 {y_hr}（{'高' if diff > 0 else '低'} {abs(diff)}）")

compact_history = []
for r in vitals_history:
    ex = r.get("extra_metrics") or {}
    compact_history.append({
        "date": r.get("date"),
        "sleep_score": r.get("sleep_score"),
        "body_battery": r.get("body_battery"),
        "resting_hr": r.get("resting_hr"),
        "hrv_status": r.get("hrv_status"),
        "deep_min": ex.get("sleep_deep_min"),
        "rem_min": ex.get("sleep_rem_min"),
        "sleep_stress": ex.get("sleep_avg_stress"),
        "steps": ex.get("steps"),
        "stress_avg": ex.get("stress_avg"),
        "anomalies": r.get("anomalies") or [],
    })

# ==========================================
# 10. 单次调用 Gemini 4 Hydrogen（硬超时 + 强制 JSON）
# ==========================================
prompt = f"""
你是用户的私人健康与训练搭档。你的核心价值在于把【客观生理数据】、【用户真实生活记录】和【已沉淀的动态记忆】结合起来做判断，而不是孤立地复述手表数字。

严格约束：
- 只能使用下方提供的数据、记录和记忆。**严禁脑补或编造任何未提供过的用户信息**（如年龄、身高体重、体脂、训练项目、球类、饮食习惯、是否喝咖啡等）。
- 禁止使用“手表看到的客观数据”“现实里发生的主观情景”“交叉验证”“置信度”“AI助手”等内部术语。
- 说话直白、自然、像熟悉他的朋友，不客套、不打鸡血。
- 如果昨天缺晨起睡眠分，直白说明缺睡眠结算这一块、只基于现有白天数据谨慎判断，严禁把缺失当成 0 或“没活动”。
- HRV 若为 UNKNOWN，代表新账号基线建立中，不用提醒用户。
- 跨日归因提醒：昨天（{yesterday}）页面里的「他的随手记/回复」，有可能是在回答下方「之前问他的问题」（问题可能指向 {day_before} 或昨天白天/昨晚），务必看清问题上下文再归因，不要张冠李戴。

【已沉淀的用户动态记忆（ai_memories）】
{json.dumps(memories, ensure_ascii=False) if memories else '暂无（冷启动阶段，尚未记录任何个人背景）'}

【用户填写的基础大概规律（user_routine）】
{json.dumps(routine, ensure_ascii=False) if routine else '未设置'}

【昨天 {yesterday} 的三段式素材】
1. 前一天底子（{day_before}，含昨日醒来结果）：
   - 生理数据：{json.dumps(prev_day_vital, ensure_ascii=False) if prev_day_vital else '暂无前一天数据'}
   - 前一天情境：{json.dumps(prev_ctx, ensure_ascii=False) if prev_ctx else '无'}
2. 昨天现实情况（状态：{source_status}，{'周末' if is_y_weekend else '工作日'}）：
   - 之前问他的问题：{y_prompt_question or '无'}
   - 他的体感：{subjective_feel or '未填'}
   - 他的随手记/回复：{user_reply or '未记录'}
   - 心率飙升段（>=110bpm、活跃>=15分钟，允许组间歇短暂回落，泰国时间）：{json.dumps(anomalies, ensure_ascii=False) if anomalies else '无明显飙升'}
   - 心率数据断档（含首尾 00:00/23:59，>=90 分钟无有效读数，泰国时间）：{json.dumps(hr_gaps, ensure_ascii=False) if hr_gaps else '无明显断档'}
   - 与过去 14 天同时段心率偏差：{json.dumps(deviations, ensure_ascii=False) if deviations else '基线积累中或无明显偏差'}
   - 昨天全天活动/压力与今早详细睡眠结构：{json.dumps(extra_metrics, ensure_ascii=False) if extra_metrics else '无扩展指标'}
3. 今早（{today_str}）醒来结算结果：睡眠 {sleep_score}、晨起峰值电量 {body_battery}、静息心率 {resting_hr}、HRV {hrv_status}

【过去最多 30 天历史趋势（精简）】
{json.dumps(compact_history, ensure_ascii=False) if compact_history else '刚开始积累'}

请只输出一个合法 JSON 对象，结构如下：
{{
  "report_text": "Markdown 格式，不超过 450 字。固定三段：1. **核心因果结论**（2-3 句话串起前一天底子→昨天发生的事→今早结果；若体感和数据打架直接点破；特别关注深睡/REM/睡眠压力/电量充放电反映出的隐性信号） 2. **值得留意的点**（结合趋势或心率细节，点出 1-2 个容易忽略的信号） 3. **今天怎么安排**（仅基于已知信息给出具体强度与恢复建议；信息不足就给通用但实在的恢复/观察建议）",
  "memory_updates": [
    {{
      "action": "add 或 deactivate",
      "id": "deactivate 时填现有记忆整数 id，add 时填 null",
      "memory_type": "profile（基础背景/目标/旧伤/饮食或摘表习惯）| routine（长期作息或训练惯例）| exception（仅一次性临时事件）",
      "time_pattern": "可选时间段特征，无则填 null",
      "description": "简洁客观第三人称事实描述；严禁重复已有记忆",
      "date": "exception 时填对应事件日期（通常 {yesterday}，若明确指向前一天则填 {day_before}），其余填 null"
    }}
  ],
  "prompt_question": "最多 1 句自然的朋友式提问，或空字符串 \"\""
}}

memory_updates 规则：
- 只从【昨天用户的随手记/回复】和【user_routine.note 中尚未记录的新事实】里提取确实有价值的事实；最多返回 {MAX_MEMORY_UPDATES} 条。
- 旧习惯改变或记错时，先 deactivate 旧 id 再 add 新的；没新信息时必须返回 []。

prompt_question 规则（只问 1 句，或者不问）：
- 优先级 1：昨天有异常（心率飙升未记录、>=90 分钟断档、缺睡眠/手表数据、体感与恢复数据明显打架）→ 针对具体时段或感受轻问 1 句。
- 优先级 2：数据平稳，但 ai_memories 缺少关键拼图（运动类型、当前目标、旧伤/饮食/咖啡因/摘表习惯等）→ 挑最关键的 1 点自然问一句。
- 优先级 3：平稳且基础画像够用 → 返回 ""。
"""

log(f"正在调用 {MODEL_NAME} 生成报告、记忆与追问（超时上限 {AI_TIMEOUT_SEC}s）...")
ai_client = genai.Client(api_key=gemini_api_key)
ai_response = call_gemini_with_timeout(ai_client, prompt)
raw_ai_text = (ai_response.text or "").strip()
if not raw_ai_text:
    raise RuntimeError(f"{MODEL_NAME} 返回空内容")

parsed = parse_ai_json_strict(raw_ai_text)
report_text = parsed["report_text"].strip()
memory_updates = parsed.get("memory_updates") if isinstance(parsed.get("memory_updates"), list) else []
memory_updates = memory_updates[:MAX_MEMORY_UPDATES]
prompt_question = parsed.get("prompt_question")
prompt_question = prompt_question.strip() if isinstance(prompt_question, str) else ""
log(f"AI 返回成功（报告 {len(report_text)} 字，记忆变更 {len(memory_updates)} 条，追问={'有' if prompt_question else '无'}）")

# ==========================================
# 11. 写入 daily_reports（含 model_name 与 is_complete）
# ==========================================
sb_request(
    "POST",
    "/rest/v1/daily_reports?on_conflict=date",
    json_body={
        "date": yesterday,
        "report_text": report_text,
        "model_name": MODEL_NAME,
        "is_complete": is_complete_report,
    },
    headers=upsert_headers,
)
log(f"daily_reports 写入成功（is_complete={is_complete_report}）")

# ==========================================
# 12. 应用 ai_memories 增删更新（严格 id 强转 + 规范化去重 + 不吞错）
# ==========================================
valid_mem_ids = {int(m["id"]) for m in memories if m.get("id") is not None}
existing_norm_descs = {normalize_desc(m.get("description")) for m in memories if m.get("description")}

for item in memory_updates:
    if not isinstance(item, dict):
        continue
    action = str(item.get("action") or "").strip().lower()
    if action == "deactivate":
        raw_id = item.get("id")
        try:
            mid = int(raw_id)
        except (TypeError, ValueError):
            log(f"跳过无效停用记忆 id={raw_id!r}")
            continue
        if mid in valid_mem_ids:
            sb_request(
                "PATCH",
                f"/rest/v1/ai_memories?id=eq.{mid}",
                json_body={"active": False},
                headers=base_headers,
            )
            log(f"停用记忆 id={mid} 成功")
    elif action == "add":
        desc = str(item.get("description") or "").strip()
        norm = normalize_desc(desc)
        if not desc or not norm or norm in existing_norm_descs:
            continue
        mtype = str(item.get("memory_type") or "profile").strip().lower()
        if mtype not in ("profile", "routine", "exception"):
            mtype = "profile"
        mem_date = None
        if mtype == "exception":
            cand = str(item.get("date") or yesterday).strip()
            mem_date = cand if re.match(r"^\d{4}-\d{2}-\d{2}$", cand) else yesterday
        payload = {
            "memory_type": mtype,
            "time_pattern": str(item.get("time_pattern") or "").strip() or None,
            "description": desc,
            "active": True,
            "date": mem_date,
        }
        sb_request("POST", "/rest/v1/ai_memories", json_body=payload, headers=base_headers)
        existing_norm_descs.add(norm)
        log(f"新增记忆（{mtype}）成功")

# ==========================================
# 13. 写入今日追问（不覆盖用户随手记、不伪造 source_status=measured）
# ==========================================
if prompt_question:
    patch_or_insert_context(
        today_str,
        {"prompt_question": prompt_question},
        {"source_status": "pending"},
    )
    log("今日追问写入成功")

log("本轮巡检全部完成。")
