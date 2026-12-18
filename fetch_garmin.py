import os
import sys
import datetime
from collections import defaultdict
import requests
from garminconnect import Garmin

BKK_TZ = datetime.timezone(datetime.timedelta(hours=7))
HTTP_TIMEOUT = 30
MIN_HOURLY_SAMPLES = 5

email = os.environ["GARMIN_EMAIL"].strip()
password = os.environ["GARMIN_PASSWORD"].strip()
supabase_url = os.environ["SUPABASE_URL"].strip().rstrip("/")
supabase_key = (
    os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    or os.environ["SUPABASE_KEY"].strip()
)

now_local = datetime.datetime.now(BKK_TZ)
today = now_local.date()
yesterday_date = today - datetime.timedelta(days=1)
today_str = today.isoformat()
yesterday = yesterday_date.isoformat()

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
    return round(val, digits) if isinstance(val, (int, float)) else None


def sec_to_min(val):
    return round(val / 60) if isinstance(val, (int, float)) else None


def sb_request(method, path, *, json_body=None, headers=None):
    res = requests.request(
        method,
        f"{supabase_url}{path}",
        json=json_body,
        headers=headers or base_headers,
        timeout=HTTP_TIMEOUT,
    )
    if res.status_code not in (200, 201, 204):
        raise RuntimeError(f"Supabase {method} {path} 失败: HTTP {res.status_code} | {res.text[:300]}")
    return res


def safe_garmin_call(label, fn, *args):
    try:
        return fn(*args) or {}
    except Exception as e:
        warn(f"{label} 抓取失败: {e}")
        return {}


def analyze_heart_rates(hr_data, target_date):
    raw_hr_values = safe_get(hr_data, "heartRateValues") or []
    day_start_ms = int(datetime.datetime(target_date.year, target_date.month, target_date.day, 0, 0, 0, tzinfo=BKK_TZ).timestamp() * 1000)
    day_end_ms = int(datetime.datetime(target_date.year, target_date.month, target_date.day, 23, 59, 59, tzinfo=BKK_TZ).timestamp() * 1000)

    dedup = {}
    for item in raw_hr_values:
        if not item or len(item) < 2:
            continue
        ts_ms, hr = item[0], item[1]
        if isinstance(ts_ms, (int, float)) and isinstance(hr, (int, float)) and 25 <= hr <= 240:
            ts_int = int(ts_ms)
            if day_start_ms <= ts_int <= day_end_ms:
                dedup[ts_int] = int(hr)

    hr_values = sorted(dedup.items(), key=lambda x: x[0])
    hourly_buckets = defaultdict(list)
    anomalies = []
    hr_gaps = []

    if not hr_values:
        hr_gaps.append({"time_range": "00:00-23:59", "duration_min": 1440})
        return hr_values, hourly_buckets, anomalies, hr_gaps

    first_gap = (hr_values[0][0] - day_start_ms) / 60000
    if first_gap >= 90:
        end_s = datetime.datetime.fromtimestamp(hr_values[0][0] / 1000, tz=BKK_TZ).strftime("%H:%M")
        hr_gaps.append({"time_range": f"00:00-{end_s}", "duration_min": round(first_gap)})

    state = {"in_spike": False, "start_ts": None, "last_high_ts": None, "below_since_ts": None, "prev_ts": None, "hrs": [], "active_ms": 0}

    def flush_spike():
        if state["in_spike"] and state["start_ts"] is not None and state["last_high_ts"] is not None:
            active_min = state["active_ms"] / 60000
            span_min = (state["last_high_ts"] - state["start_ts"]) / 60000
            if active_min >= 15 and span_min >= 15 and state["hrs"]:
                s_str = datetime.datetime.fromtimestamp(state["start_ts"] / 1000, tz=BKK_TZ).strftime("%H:%M")
                e_str = datetime.datetime.fromtimestamp(state["last_high_ts"] / 1000, tz=BKK_TZ).strftime("%H:%M")
                anomalies.append({
                    "time_range": f"{s_str}-{e_str}",
                    "duration_min": round(span_min),
                    "active_min": round(active_min),
                    "avg_hr": round(sum(state["hrs"]) / len(state["hrs"])),
                    "max_hr": max(state["hrs"]),
                })
        state.update({"in_spike": False, "start_ts": None, "last_high_ts": None, "below_since_ts": None, "hrs": [], "active_ms": 0})

    for ts_ms, hr in hr_values:
        dt = datetime.datetime.fromtimestamp(ts_ms / 1000, tz=BKK_TZ)
        hourly_buckets[dt.hour].append(hr)
        prev_ts = state["prev_ts"]
        if prev_ts is not None:
            delta_min = (ts_ms - prev_ts) / 60000
            if delta_min >= 90:
                gs = datetime.datetime.fromtimestamp(prev_ts / 1000, tz=BKK_TZ).strftime("%H:%M")
                ge = dt.strftime("%H:%M")
                hr_gaps.append({"time_range": f"{gs}-{ge}", "duration_min": round(delta_min)})
            if state["in_spike"] and delta_min >= 15:
                flush_spike()
        if state["in_spike"] and state["below_since_ts"] is not None and (ts_ms - state["below_since_ts"]) / 60000 >= 6:
            flush_spike()
        if hr >= 110:
            if not state["in_spike"]:
                state.update({"in_spike": True, "start_ts": ts_ms, "last_high_ts": ts_ms, "below_since_ts": None, "hrs": [hr], "active_ms": 0})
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
            if below_min >= 6 or (hr < 92 and below_min >= 4):
                flush_spike()
            else:
                state["hrs"].append(hr)
        state["prev_ts"] = ts_ms

    if state["in_spike"]:
        flush_spike()

    last_gap = (day_end_ms - hr_values[-1][0]) / 60000
    if last_gap >= 90:
        start_s = datetime.datetime.fromtimestamp(hr_values[-1][0] / 1000, tz=BKK_TZ).strftime("%H:%M")
        hr_gaps.append({"time_range": f"{start_s}-23:59", "duration_min": round(last_gap)})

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
        "body_battery_pre_bed": safe_get(stats_day, "bodyBatteryMostRecentValue"),
        "resting_hr_morning": rhr_morning,
        "resting_hr_day": rhr_day,
        "steps": safe_get(stats_day, "totalSteps"),
        "stress_avg": safe_get(stats_day, "averageStressLevel"),
        "hr_min": safe_get(stats_day, "minHeartRate"),
        "hr_max": safe_get(stats_day, "maxHeartRate"),
    }
    extra = {k: v for k, v in extra.items() if v is not None}
    return sleep_score, hrv_status, bb_morning, resting_hr, extra


log(f"[{now_local.strftime('%Y-%m-%d %H:%M:%S')} UTC+7] 搬运工巡检 {yesterday}（醒来日 {today_str}）...")

existing_vitals = sb_request(
    "GET",
    f"/rest/v1/daily_vitals?date=eq.{yesterday}&source=eq.garmin&select=id,sleep_score",
    headers=repr_headers,
).json()
existing_reports = sb_request(
    "GET",
    f"/rest/v1/daily_reports?date=eq.{yesterday}&select=id,is_complete",
    headers=repr_headers,
).json()

if existing_vitals and existing_vitals[0].get("sleep_score") is not None and existing_reports and existing_reports[0].get("is_complete") is True:
    log(f"{yesterday} 睡眠分与完整日报均已存在，搬运工跳过登录。")
    sys.exit(0)

client = Garmin(email, password)
client.login()
log("Garmin 登录成功。")

stats_day = safe_garmin_call(f"get_stats({yesterday})", client.get_stats, yesterday)
hr_data = safe_garmin_call(f"get_heart_rates({yesterday})", client.get_heart_rates, yesterday)
stats_wake = safe_garmin_call(f"get_stats({today_str})", client.get_stats, today_str)
sleep_wake = safe_garmin_call(f"get_sleep_data({today_str})", client.get_sleep_data, today_str)
hrv_wake = safe_garmin_call(f"get_hrv_data({today_str})", client.get_hrv_data, today_str)

sleep_score, hrv_status, body_battery, resting_hr, extra_metrics = extract_combined_metrics(
    stats_day, stats_wake, sleep_wake, hrv_wake
)
hr_values, hourly_buckets, anomalies, hr_gaps = analyze_heart_rates(hr_data, yesterday_date)
extra_metrics["hr_gaps"] = hr_gaps
extra_metrics["hr_sample_count"] = len(hr_values)
extra_metrics["wake_date"] = today_str

sb_request(
    "POST",
    "/rest/v1/daily_vitals?on_conflict=date,source",
    json_body={
        "date": yesterday,
        "source": "garmin",
        "sleep_score": sleep_score,
        "hrv_status": hrv_status,
        "body_battery": body_battery,
        "resting_hr": resting_hr,
        "anomalies": anomalies,
        "extra_metrics": extra_metrics,
        "metric_version": "v2_morning_peak",
        "data_origin": "measured",
        "is_outlier": False,
    },
    headers=upsert_headers,
)

hourly_rows = [
    {"date": yesterday, "hour": h, "avg_hr": round(sum(hrs) / len(hrs)), "max_hr": max(hrs)}
    for h, hrs in sorted(hourly_buckets.items())
    if len(hrs) >= MIN_HOURLY_SAMPLES
]
if hourly_rows:
    sb_request(
        "POST",
        "/rest/v1/hourly_hr?on_conflict=date,hour",
        json_body=hourly_rows,
        headers=upsert_headers,
    )

log(f"搬运完成：sleep_score={sleep_score}, hrv={hrv_status}, hourly_rows={len(hourly_rows)}")
