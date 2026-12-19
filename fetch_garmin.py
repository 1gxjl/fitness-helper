import os
import sys
import datetime
from collections import defaultdict
import requests
from garminconnect import Garmin

# ===== 基础配置（统一采用泰国时区 UTC+7，生理日界凌晨 04:00） =====
BKK_TZ = datetime.timezone(datetime.timedelta(hours=7))
NOW_BKK = datetime.datetime.now(BKK_TZ)
PHYSIO_TODAY = (NOW_BKK - datetime.timedelta(hours=4)).date()
TARGET_DATE = (PHYSIO_TODAY - datetime.timedelta(days=1)).isoformat()  # 结算日（昨天）
WAKE_DATE = PHYSIO_TODAY.isoformat()                                   # 醒来日（今天）
PREV_DATE = (PHYSIO_TODAY - datetime.timedelta(days=2)).isoformat()

EMAIL = os.environ.get("GARMIN_EMAIL", "")
PASSWORD = os.environ.get("GARMIN_PASSWORD", "")
SUPABASE_URL = os.environ["SUPABASE_URL"].rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ["SUPABASE_KEY"]
SKIP_GARMIN = os.environ.get("SKIP_GARMIN", "false").lower() == "true"

BRAIN_API = f"{SUPABASE_URL}/functions/v1/brain-api"
HEADERS = {
    "apikey": SUPABASE_KEY,
    "Authorization": f"Bearer {SUPABASE_KEY}",
    "Content-Type": "application/json",
    "Prefer": "return=representation",
}
UPSERT_HEADERS = {**HEADERS, "Prefer": "resolution=merge-duplicates,return=minimal"}


def safe_call(fn, *args, label="", **kwargs):
    try:
        return fn(*args, **kwargs)
    except Exception as e:
        print(f"[跳过] {label or fn.__name__}: {str(e)[:140]}")
        return None


def sb_get(path):
    r = requests.get(f"{SUPABASE_URL}{path}", headers=HEADERS, timeout=30)
    r.raise_for_status()
    return r.json()


def call_brain_api(target_date, skip_if_complete=True):
    print(f"正在调用云端大脑 brain-api 生成/更新 {target_date} 报告...")
    r = requests.post(
        BRAIN_API,
        headers={
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
            "Content-Type": "application/json",
        },
        json={
            "action": "regenerate",
            "target_date": target_date,
            "skip_if_complete": skip_if_complete,
        },
        timeout=110,
    )
    data = r.json() if r.text else {}
    if not r.ok or data.get("ok") is False:
        raise RuntimeError(f"brain-api 调用失败 ({r.status_code}): {data or r.text[:200]}")
    if data.get("skipped"):
        print(f"brain-api 跳过：{data.get('reason')}")
    else:
        print(f"brain-api 成功：model={data.get('model')} version={data.get('version')}")


def ms_to_bkk_dt(ts_ms):
    if ts_ms is None:
        return None
    return datetime.datetime.fromtimestamp(ts_ms / 1000.0, tz=BKK_TZ)


def iso_gmt_to_bkk_hour(iso_str):
    if not iso_str:
        return None
    try:
        s = iso_str.replace("Z", "+00:00")
        if "+" not in s[10:] and "-" not in s[10:]:
            s += "+00:00"
        dt = datetime.datetime.fromisoformat(s).astimezone(BKK_TZ)
        return dt.hour
    except Exception:
        return None


def round_or_none(val, ndigits=1):
    if val is None:
        return None
    try:
        return round(float(val), ndigits)
    except Exception:
        return None


def main():
    print(f"=== 健身小助手 6.0 同步启动 | 泰国时间 {NOW_BKK.strftime('%Y-%m-%d %H:%M')} | 结算日 {TARGET_DATE} ===")

    # 1. 手动测试跳过 Garmin 开关：直接调云端大脑
    if SKIP_GARMIN:
        print("检测到 SKIP_GARMIN=true，跳过 Garmin 登录，直接触发 brain-api。")
        call_brain_api(TARGET_DATE, skip_if_complete=False)
        return

    # 2. 双重防重复锁：已抓到睡眠分且完整报告已存在 -> 秒退省 429
    rep_rows = sb_get(f"/rest/v1/daily_reports?date=eq.{TARGET_DATE}&select=date,is_complete")
    vit_rows = sb_get(f"/rest/v1/daily_vitals?date=eq.{TARGET_DATE}&source=eq.garmin&select=id,sleep_score,wear_coverage_pct")
    if rep_rows and rep_rows[0].get("is_complete") is True and vit_rows and vit_rows[0].get("sleep_score") is not None:
        print(f"{TARGET_DATE} 睡眠数据与完整报告均已就位，本次巡检直接退出，不登录 Garmin。")
        return

    # 3. 摘表休息开关检查：开启时直接跳过 Garmin 登录，仍由 brain-api 出无表早报
    ctx_rows = sb_get(f"/rest/v1/daily_context?date=in.({WAKE_DATE},{TARGET_DATE})&select=date,unworn_mode")
    if any(c.get("unworn_mode") is True for c in ctx_rows):
        print("检测到用户开启【摘表休息】，跳过 Garmin 登录，直接生成无表早报。")
        call_brain_api(TARGET_DATE, skip_if_complete=True)
        return

    # 4. 如果手表数据已抓齐但早报还没出，直接跳过登录补调大脑
    if vit_rows and vit_rows[0].get("sleep_score") is not None and vit_rows[0].get("wear_coverage_pct") is not None:
        print(f"{TARGET_DATE} 手表数据已入库，跳过 Garmin 登录，直接补调 brain-api。")
        call_brain_api(TARGET_DATE, skip_if_complete=True)
        return

    # 5. 登录 Garmin 国际区
    if not EMAIL or not PASSWORD:
        raise RuntimeError("缺少 GARMIN_EMAIL 或 GARMIN_PASSWORD")
    print(f"正在登录 Garmin，全量抓取 {TARGET_DATE}（及 {WAKE_DATE} 醒来恢复）...")
    client = Garmin(EMAIL, PASSWORD)
    client.login()

    # 6. 全量抓取日级与恢复数据（按需回退日期）
    stats = safe_call(client.get_stats, TARGET_DATE, label="get_stats") or {}
    wake_stats = safe_call(client.get_stats, WAKE_DATE, label="get_stats(wake)") or {}

    sleep_data = safe_call(client.get_sleep_data, WAKE_DATE, label="get_sleep_data(wake)")
    sleep_dto = (sleep_data or {}).get("dailySleepDTO") or {}
    if not sleep_dto.get("sleepScores"):
        alt_sleep = safe_call(client.get_sleep_data, TARGET_DATE, label="get_sleep_data(target)")
        if (alt_sleep or {}).get("dailySleepDTO", {}).get("sleepScores"):
            sleep_data = alt_sleep
            sleep_dto = sleep_data["dailySleepDTO"]

    hrv_data = safe_call(client.get_hrv_data, WAKE_DATE, label="get_hrv_data(wake)")
    hrv_summary = (hrv_data or {}).get("hrvSummary") or {}
    if not hrv_summary.get("status") or hrv_summary.get("status") == "UNKNOWN":
        alt_hrv = safe_call(client.get_hrv_data, TARGET_DATE, label="get_hrv_data(target)")
        if (alt_hrv or {}).get("hrvSummary", {}).get("status"):
            hrv_data = alt_hrv
            hrv_summary = hrv_data["hrvSummary"]

    readiness = safe_call(client.get_training_readiness, WAKE_DATE, label="get_training_readiness")
    t_status = safe_call(client.get_training_status, TARGET_DATE, label="get_training_status")
    body_comp = safe_call(client.get_body_composition, TARGET_DATE, label="get_body_composition")

    # 7. 全量抓取 24 小时时段明细（心率、压力、电量、步数、呼吸、血氧）
    hr_data = safe_call(client.get_heart_rates, TARGET_DATE, label="get_heart_rates") or {}
    stress_data = safe_call(client.get_stress_data, TARGET_DATE, label="get_stress_data") or {}
    steps_data = safe_call(client.get_steps_data, TARGET_DATE, label="get_steps_data") or []
    resp_data = safe_call(client.get_respiration_data, TARGET_DATE, label="get_respiration_data") or {}
    spo2_data = safe_call(client.get_spo2_data, TARGET_DATE, label="get_spo2_data") or {}

    # 8. 聚合 24 小时全维度切片 + 扫描心率飙升段（允许 <6 分钟组间歇）
    h_hr = defaultdict(list)
    h_stress = defaultdict(list)
    h_bb = defaultdict(list)
    h_steps = defaultdict(int)
    h_resp = defaultdict(list)
    h_spo2 = defaultdict(list)
    anomalies = []

    hr_values = hr_data.get("heartRateValues") or []
    valid_hr_points = []
    for item in hr_values:
        if not item or len(item) < 2 or item[1] is None:
            continue
        ts_ms, hr = item[0], item[1]
        if not (25 <= hr <= 240):
            continue
        dt = ms_to_bkk_dt(ts_ms)
        if dt.date().isoformat() == TARGET_DATE:
            h_hr[dt.hour].append(int(hr))
            valid_hr_points.append((ts_ms, int(hr)))

    # 扫描 >=110 bpm 持续 >=15 分钟（允许 <6 分钟组间歇）
    HR_TH = 110
    MIN_DUR_MS = 15 * 60 * 1000
    MAX_GAP_MS = 6 * 60 * 1000
    seg_start = None
    last_high = None
    seg_hrs = []
    for ts_ms, hr in valid_hr_points:
        if hr >= HR_TH:
            if seg_start is None:
                seg_start = ts_ms
                seg_hrs = [hr]
            else:
                seg_hrs.append(hr)
            last_high = ts_ms
        else:
            if seg_start is not None and (ts_ms - last_high) > MAX_GAP_MS:
                if (last_high - seg_start) >= MIN_DUR_MS:
                    anomalies.append({
                        "time_range": f"{ms_to_bkk_dt(seg_start).strftime('%H:%M')}-{ms_to_bkk_dt(last_high).strftime('%H:%M')}",
                        "duration_min": round((last_high - seg_start) / 60000),
                        "avg_hr": round(sum(seg_hrs) / len(seg_hrs)),
                        "max_hr": max(seg_hrs),
                    })
                seg_start = None
                last_high = None
                seg_hrs = []
    if seg_start is not None and (last_high - seg_start) >= MIN_DUR_MS:
        anomalies.append({
            "time_range": f"{ms_to_bkk_dt(seg_start).strftime('%H:%M')}-{ms_to_bkk_dt(last_high).strftime('%H:%M')}",
            "duration_min": round((last_high - seg_start) / 60000),
            "avg_hr": round(sum(seg_hrs) / len(seg_hrs)),
            "max_hr": max(seg_hrs),
        })

    # 压力与电量按小时聚合
    for item in (stress_data.get("stressValuesArray") or []):
        if not item or len(item) < 2 or item[1] is None:
            continue
        ts_ms, sv = item[0], item[1]
        if 1 <= sv <= 100:
            dt = ms_to_bkk_dt(ts_ms)
            if dt.date().isoformat() == TARGET_DATE:
                h_stress[dt.hour].append(int(sv))

    bb_timeline = []
    for item in (stress_data.get("bodyBatteryValuesArray") or []):
        if not item:
            continue
        ts_ms = item[0]
        lvl = None
        if len(item) >= 3 and isinstance(item[2], (int, float)):
            lvl = int(item[2])
        elif len(item) >= 2 and isinstance(item[1], (int, float)):
            lvl = int(item[1])
        if lvl is not None and 0 <= lvl <= 100:
            dt = ms_to_bkk_dt(ts_ms)
            bb_timeline.append((ts_ms, lvl))
            if dt.date().isoformat() == TARGET_DATE:
                h_bb[dt.hour].append(lvl)

    # 步数按小时聚合
    if isinstance(steps_data, list):
        for seg in steps_data:
            hr_idx = iso_gmt_to_bkk_hour(seg.get("startGMT"))
            st = seg.get("steps")
            if hr_idx is not None and isinstance(st, (int, float)):
                h_steps[hr_idx] += int(st)

    # 呼吸按小时聚合
    for item in (resp_data.get("respirationValuesArray") or []):
        if item and len(item) >= 2 and isinstance(item[1], (int, float)) and item[1] > 0:
            dt = ms_to_bkk_dt(item[0])
            if dt.date().isoformat() == TARGET_DATE:
                h_resp[dt.hour].append(float(item[1]))

    # 血氧按小时聚合
    for item in (spo2_data.get("spO2HourlyAverages") or []):
        if item and len(item) >= 2 and isinstance(item[1], (int, float)) and item[1] > 50:
            dt = ms_to_bkk_dt(item[0])
            if dt.date().isoformat() == TARGET_DATE:
                h_spo2[dt.hour].append(float(item[1]))

    # 组装 hourly_hr 入库行 + 计算佩戴覆盖度
    all_hours = sorted(set(h_hr) | set(h_stress) | set(h_bb) | set(h_steps) | set(h_resp) | set(h_spo2))
    hourly_rows = []
    covered_hours = 0
    for hr_i in all_hours:
        hrs = h_hr.get(hr_i, [])
        strs = h_stress.get(hr_i, [])
        bbs = h_bb.get(hr_i, [])
        resps = h_resp.get(hr_i, [])
        spo2s = h_spo2.get(hr_i, [])
        if len(hrs) >= 3:
            covered_hours += 1
        row = {
            "date": TARGET_DATE,
            "hour": hr_i,
            "avg_hr": round(sum(hrs) / len(hrs)) if hrs else None,
            "max_hr": max(hrs) if hrs else None,
            "min_hr": min(hrs) if hrs else None,
            "avg_stress": round(sum(strs) / len(strs)) if strs else None,
            "max_stress": max(strs) if strs else None,
            "body_battery": bbs[-1] if bbs else None,
            "bb_delta": (bbs[-1] - bbs[0]) if len(bbs) >= 2 else None,
            "steps": h_steps.get(hr_i) if hr_i in h_steps else None,
            "respiration": round(sum(resps) / len(resps), 1) if resps else None,
            "spo2": round(sum(spo2s) / len(spo2s), 1) if spo2s else None,
            "wear_samples": len(hrs),
        }
        hourly_rows.append(row)

    wear_coverage_pct = round((covered_hours / 24.0) * 100, 1) if all_hours else 0.0

    # 9. 提取核心生理指标与完整 extra_metrics
    sleep_score = sleep_dto.get("sleepScores", {}).get("overall", {}).get("value")
    sleep_sec = sleep_dto.get("sleepTimeSeconds")
    deep_sec = sleep_dto.get("deepSleepSeconds")
    light_sec = sleep_dto.get("lightSleepSeconds")
    rem_sec = sleep_dto.get("remSleepSeconds")
    awake_sec = sleep_dto.get("awakeSleepSeconds")
    nap_sec = sleep_dto.get("napTimeSeconds")

    resting_hr = wake_stats.get("restingHeartRate") or stats.get("restingHeartRate")
    wake_bb = wake_stats.get("bodyBatteryHighestValue") or wake_stats.get("bodyBatteryMostRecentValue") or stats.get("bodyBatteryMostRecentValue")
    pre_bed_bb = bb_timeline[-1][1] if bb_timeline else stats.get("bodyBatteryLowestValue")
    hrv_status = hrv_summary.get("status") or "UNKNOWN"

    sleep_start_str = None
    sleep_end_str = None
    if sleep_dto.get("sleepStartTimestampGMT"):
        sleep_start_str = ms_to_bkk_dt(sleep_dto["sleepStartTimestampGMT"]).strftime("%H:%M")
    if sleep_dto.get("sleepEndTimestampGMT"):
        sleep_end_str = ms_to_bkk_dt(sleep_dto["sleepEndTimestampGMT"]).strftime("%H:%M")

    # 训练准备度 / 训练负荷 / VO2 Max / 体成分（兼容不同手表型号结构）
    readiness_score = None
    if isinstance(readiness, list) and readiness:
        readiness_score = readiness[0].get("score")
    elif isinstance(readiness, dict):
        readiness_score = readiness.get("score")

    vo2_max = None
    acute_load = None
    chronic_load = None
    load_status = None
    if isinstance(t_status, dict):
        vo2_max = (t_status.get("mostRecentVO2Max") or {}).get("generic", {}).get("vo2MaxPreciseValue")
        m_status = (t_status.get("mostRecentTrainingStatus") or {}).get("latestTrainingStatusData") or {}
        if isinstance(m_status, dict) and m_status:
            first_dev = next(iter(m_status.values()))
            if isinstance(first_dev, dict):
                load_status = first_dev.get("trainingStatusFeedbackPhrase")
                ac = first_dev.get("acuteTrainingLoadDTO") or {}
                acute_load = ac.get("dailyTrainingLoadAcute")
                chronic_load = ac.get("dailyTrainingLoadChronic")

    weight_kg = None
    body_fat_pct = None
    if isinstance(body_comp, dict):
        ta = body_comp.get("totalAverage") or {}
        if ta.get("weight"):
            weight_kg = round(ta["weight"] / 1000.0, 2)
        if ta.get("bodyFat"):
            body_fat_pct = round(ta["bodyFat"], 1)

    extra_metrics = {
        "sleep_duration_min": round(sleep_sec / 60) if sleep_sec else None,
        "deep_sleep_min": round(deep_sec / 60) if deep_sec else None,
        "light_sleep_min": round(light_sec / 60) if light_sec else None,
        "rem_sleep_min": round(rem_sec / 60) if rem_sec else None,
        "awake_min": round(awake_sec / 60) if awake_sec else None,
        "nap_min": round(nap_sec / 60) if nap_sec else None,
        "sleep_start": sleep_start_str,
        "sleep_end": sleep_end_str,
        "sleep_avg_respiration": round_or_none(sleep_dto.get("averageRespirationValue")),
        "sleep_avg_spo2": round_or_none(sleep_dto.get("averageSpO2Value")),
        "sleep_lowest_spo2": round_or_none(sleep_dto.get("lowestSpO2Value")),
        "sleep_avg_stress": round_or_none(sleep_dto.get("avgSleepStress")),
        "skin_temp_deviation_c": round_or_none(sleep_dto.get("avgSkinTempDeviationC"), 2),
        "hrv_last_night_avg": hrv_summary.get("lastNightAvg"),
        "hrv_weekly_avg": hrv_summary.get("weeklyAvg"),
        "hrv_last_night_high": hrv_summary.get("lastNight5MinHigh"),
        "hrv_baseline": hrv_summary.get("baseline"),
        "pre_bed_body_battery": pre_bed_bb,
        "wake_body_battery": wake_bb,
        "bb_charged": stats.get("bodyBatteryChargedValue"),
        "bb_drained": stats.get("bodyBatteryDrainedValue"),
        "total_steps": stats.get("totalSteps"),
        "total_distance_m": stats.get("totalDistanceMeters"),
        "active_kcal": stats.get("activeKilocalories"),
        "total_kcal": stats.get("totalKilocalories"),
        "moderate_intensity_min": stats.get("moderateIntensityMinutes"),
        "vigorous_intensity_min": stats.get("vigorousIntensityMinutes"),
        "floors_ascended": round_or_none(stats.get("floorsAscended")),
        "avg_stress": stats.get("averageStressLevel"),
        "max_stress": stats.get("maxStressLevel"),
        "max_hr": stats.get("maxHeartRate"),
        "min_hr": stats.get("minHeartRate"),
        "training_readiness": readiness_score,
        "vo2_max": vo2_max,
        "acute_load": acute_load,
        "chronic_load": chronic_load,
        "training_status": load_status,
        "weight_kg": weight_kg,
        "body_fat_pct": body_fat_pct,
    }
    extra_metrics = {k: v for k, v in extra_metrics.items() if v is not None}

    # 10. 写入 daily_vitals 与 hourly_hr
    vitals_payload = {
        "date": TARGET_DATE,
        "source": "garmin",
        "sleep_score": sleep_score,
        "hrv_status": hrv_status,
        "body_battery": wake_bb,
        "resting_hr": resting_hr,
        "wear_coverage_pct": wear_coverage_pct,
        "anomalies": anomalies,
        "extra_metrics": extra_metrics,
        "metric_version": "v2_wake_full",
        "data_origin": "garmin_intl",
    }
    if vit_rows:
        requests.patch(
            f"{SUPABASE_URL}/rest/v1/daily_vitals?id=eq.{vit_rows[0]['id']}",
            json=vitals_payload,
            headers=HEADERS,
            timeout=30,
        ).raise_for_status()
    else:
        requests.post(
            f"{SUPABASE_URL}/rest/v1/daily_vitals",
            json=vitals_payload,
            headers=HEADERS,
            timeout=30,
        ).raise_for_status()
    print(f"daily_vitals 写入完成：sleep={sleep_score} rhr={resting_hr} hrv={hrv_status} bb={wake_bb} wear={wear_coverage_pct}%")

    if hourly_rows:
        requests.post(
            f"{SUPABASE_URL}/rest/v1/hourly_hr?on_conflict=date,hour",
            json=hourly_rows,
            headers=UPSERT_HEADERS,
            timeout=30,
        ).raise_for_status()
        print(f"hourly_hr 全维度切片写入完成：{len(hourly_rows)} 小时")

    # 11. 抓取近 2 天所有主动运动记录（garmin_activities）含心率区间与分段
    acts = safe_call(client.get_activities_by_date, PREV_DATE, WAKE_DATE, label="get_activities_by_date") or []
    act_rows = []
    for a in acts:
        act_id = a.get("activityId")
        if not act_id:
            continue
        start_local = a.get("startTimeLocal") or ""
        act_date = start_local[:10] if len(start_local) >= 10 else TARGET_DATE
        dur = int(round(a.get("duration") or 0))
        start_gmt = a.get("startTimeGMT")
        start_iso = None
        end_iso = None
        if start_gmt:
            try:
                sdt = datetime.datetime.fromisoformat(start_gmt.replace(" ", "T")).replace(tzinfo=datetime.timezone.utc)
                start_iso = sdt.isoformat()
                end_iso = (sdt + datetime.timedelta(seconds=dur)).isoformat()
            except Exception:
                pass

        hr_zones = safe_call(client.get_activity_hr_in_timezones, act_id, label=f"hr_zones({act_id})")
        splits_raw = safe_call(client.get_activity_splits, act_id, label=f"splits({act_id})")
        splits_compact = None
        if isinstance(splits_raw, dict) and isinstance(splits_raw.get("lapDTOs"), list):
            splits_compact = [
                {
                    "lap": i + 1,
                    "dur_s": round(lp.get("duration") or 0),
                    "dist_m": round(lp.get("distance") or 0),
                    "avg_hr": lp.get("averageHR"),
                    "max_hr": lp.get("maxHR"),
                    "avg_speed": round_or_none(lp.get("averageSpeed"), 2),
                }
                for i, lp in enumerate(splits_raw["lapDTOs"][:30])
            ]

        act_rows.append({
            "activity_id": act_id,
            "date": act_date,
            "start_time": start_iso,
            "end_time": end_iso,
            "activity_type": (a.get("activityType") or {}).get("typeKey"),
            "activity_name": a.get("activityName"),
            "duration_sec": dur,
            "distance_m": round_or_none(a.get("distance"), 1),
            "calories": int(round(a["calories"])) if a.get("calories") else None,
            "avg_hr": int(round(a["averageHR"])) if a.get("averageHR") else None,
            "max_hr": int(round(a["maxHR"])) if a.get("maxHR") else None,
            "aerobic_te": round_or_none(a.get("aerobicTrainingEffect"), 1),
            "anaerobic_te": round_or_none(a.get("anaerobicTrainingEffect"), 1),
            "training_load": round_or_none(a.get("activityTrainingLoad"), 1),
            "elevation_gain": round_or_none(a.get("elevationGain"), 1),
            "hr_zones": hr_zones,
            "splits": splits_compact,
            "raw_summary": {
                "avg_cadence": a.get("averageRunningCadenceInStepsPerMinute"),
                "vo2_max": a.get("vO2MaxValue"),
                "min_hr": a.get("minHR"),
                "avg_respiration": a.get("avgRespirationRate"),
                "training_effect_label": a.get("trainingEffectLabel"),
                "total_sets": a.get("totalSets"),
                "total_reps": a.get("totalReps"),
            },
        })

    if act_rows:
        requests.post(
            f"{SUPABASE_URL}/rest/v1/garmin_activities?on_conflict=activity_id",
            json=act_rows,
            headers=UPSERT_HEADERS,
            timeout=30,
        ).raise_for_status()
        print(f"garmin_activities 写入完成：{len(act_rows)} 条主动运动")

    # 12. 决定是否触发云端大脑：抓到睡眠分立刻出报；没抓到则等到 15:00 兜底出无表报告
    if sleep_score is not None:
        call_brain_api(TARGET_DATE, skip_if_complete=True)
    elif NOW_BKK.hour >= 15:
        print("已满泰国时间 15:00 且未抓到睡眠分，触发兜底早报（无表/半佩戴视角）。")
        call_brain_api(TARGET_DATE, skip_if_complete=True)
    else:
        print(f"{TARGET_DATE} 尚未同步到睡眠分（当前 {NOW_BKK.strftime('%H:%M')}），暂不生成早报，等待下一轮巡检。")


if __name__ == "__main__":
    main()
