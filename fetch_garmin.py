import os
import json
import time
import shutil
import tempfile
import datetime
import statistics
from collections import defaultdict
import requests
import garminconnect
from garminconnect import Garmin

USER_ID = "00000000-0000-0000-0000-000000000001"
HTTP_TIMEOUT = 35
DEFAULT_TZ_OFFSET_MIN = 420  # 默认 UTC+7，会优先读取 app_config 动态时区

EMAIL = os.environ["GARMIN_EMAIL"].strip()
PASSWORD = os.environ["GARMIN_PASSWORD"].strip()
SUPABASE_URL = os.environ["SUPABASE_URL"].strip().rstrip("/")
SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
FALLBACK_KEY = os.environ.get("SUPABASE_KEY", "").strip()
SUPABASE_KEY = SERVICE_KEY or FALLBACK_KEY
SYNC_MODE = (os.environ.get("SYNC_MODE") or "auto").strip().lower()

if not SERVICE_KEY:
    print("::warning::未检测到 SUPABASE_SERVICE_ROLE_KEY，garmin_tokens 持久化将被跳过！", flush=True)

BASE_HEADERS = {
    "apikey": SUPABASE_KEY,
    "Authorization": f"Bearer {SUPABASE_KEY}",
    "Content-Type": "application/json",
}
UPSERT_HEADERS = {**BASE_HEADERS, "Prefer": "resolution=merge-duplicates,return=minimal"}


def log(msg):
    print(msg, flush=True)


def warn(msg):
    print(f"::warning::{msg}", flush=True)


def set_gh_output(key, value):
    out_path = os.environ.get("GITHUB_OUTPUT")
    if out_path:
        with open(out_path, "a", encoding="utf-8") as f:
            f.write(f"{key}={value}\n")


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


def sb_req(method, path, *, json_body=None, headers=None, allow_fail=False):
    res = requests.request(
        method,
        f"{SUPABASE_URL}{path}",
        json=json_body,
        headers=headers or BASE_HEADERS,
        timeout=HTTP_TIMEOUT,
    )
    if res.status_code not in (200, 201, 204):
        if allow_fail:
            return None
        raise RuntimeError(f"Supabase {method} {path} HTTP {res.status_code}: {res.text[:260]}")
    return res


def safe_garmin(label, fn, *args, default=None):
    try:
        res = fn(*args)
        return res if res is not None else ({} if default is None else default)
    except Exception as e:
        warn(f"{label} 跳过: {str(e)[:140]}")
        return {} if default is None else default


# ==================== 1. 动态表结构探测（防字段漂移报错） ====================
class SchemaHelper:
    def __init__(self):
        self.cols = {}
        self._load_openapi()

    def _load_openapi(self):
        res = sb_req("GET", "/rest/v1/", allow_fail=True)
        if res is not None:
            try:
                spec = res.json()
                defs = spec.get("definitions") or {}
                for tbl, meta in defs.items():
                    props = meta.get("properties")
                    if isinstance(props, dict):
                        self.cols[tbl] = set(props.keys())
            except Exception:
                pass

    def get_cols(self, table):
        if table in self.cols and self.cols[table]:
            return self.cols[table]
        res = sb_req("GET", f"/rest/v1/{table}?limit=1", allow_fail=True)
        if res is not None:
            try:
                rows = res.json()
                if rows and isinstance(rows[0], dict):
                    self.cols[table] = set(rows[0].keys())
                    return self.cols[table]
            except Exception:
                pass
        return set()

    def map_row(self, table, canonical, aliases=None):
        cols = self.get_cols(table)
        if not cols:
            return {k: v for k, v in canonical.items() if v is not None}
        out = {}
        for k, v in canonical.items():
            if v is None:
                continue
            if k in cols:
                out[k] = v
            elif aliases and k in aliases:
                for alt in aliases[k]:
                    if alt in cols and alt not in out:
                        out[alt] = v
                        break
        return out

    def date_col(self, table):
        cols = self.get_cols(table)
        for c in ("physio_date", "date", "workout_date"):
            if c in cols:
                return c
        return "physio_date"

    def upsert_smart(self, table, rows, conflict_candidates):
        if not rows:
            return
        cols = self.get_cols(table)
        chosen = None
        for cand in conflict_candidates:
            parts = [p.strip() for p in cand.split(",")]
            if not cols or all(p in cols for p in parts):
                chosen = cand
                break
        if chosen:
            res = sb_req(
                "POST",
                f"/rest/v1/{table}?on_conflict={chosen}",
                json_body=rows,
                headers=UPSERT_HEADERS,
                allow_fail=True,
            )
            if res is not None:
                return
        sb_req("POST", f"/rest/v1/{table}", json_body=rows, headers=UPSERT_HEADERS, allow_fail=True)


# ==================== 2. 动态时区读取 ====================
def get_local_tz(schema):
    offset_min = DEFAULT_TZ_OFFSET_MIN
    res = sb_req("GET", "/rest/v1/app_config?limit=1", allow_fail=True)
    if res is not None:
        try:
            rows = res.json()
            if rows:
                r = rows[0]
                for key in ("tz_offset_min", "timezone_offset_min", "utc_offset_min"):
                    if isinstance(r.get(key), (int, float)):
                        offset_min = int(r[key])
                        break
        except Exception:
            pass
    return datetime.timezone(datetime.timedelta(minutes=offset_min)), offset_min


# ==================== 3. Garmin 0.3.x Token 持久化登录 ====================
def _token_backend(client):
    for attr in ("client", "garth"):
        obj = getattr(client, attr, None)
        if obj is not None and (hasattr(obj, "dump") or hasattr(obj, "dumps")):
            return obj
    return client


def _restore_token_arg(cached, token_dir):
    raw = cached.get("token_dump")
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and parsed.get("format") == "garmin_v3_bundle":
                files = parsed.get("files") or {}
                if isinstance(files, dict) and files:
                    for fname, content in files.items():
                        safe_name = os.path.basename(fname)
                        if safe_name.endswith(".json"):
                            with open(os.path.join(token_dir, safe_name), "w", encoding="utf-8") as f:
                                json.dump(content, f)
                    return token_dir
                raw_dump = parsed.get("raw_dump")
                if isinstance(raw_dump, str) and raw_dump.strip():
                    return raw_dump
            elif isinstance(parsed, dict) and ("di_token" in parsed or "access_token" in parsed):
                with open(os.path.join(token_dir, "garmin_tokens.json"), "w", encoding="utf-8") as f:
                    json.dump(parsed, f)
                return token_dir
        except Exception:
            return raw.strip()

    o2 = cached.get("oauth2_token")
    if isinstance(o2, dict) and ("di_token" in o2 or "client_id" in o2):
        with open(os.path.join(token_dir, "garmin_tokens.json"), "w", encoding="utf-8") as f:
            json.dump(o2, f)
        return token_dir
    return None


def save_garmin_token(client):
    if not SERVICE_KEY:
        return
    tmp_dir = tempfile.mkdtemp(prefix="garmin_save_")
    try:
        backend = _token_backend(client)
        if hasattr(backend, "dump"):
            backend.dump(tmp_dir)

        files_blob = {}
        for fname in sorted(os.listdir(tmp_dir)):
            fpath = os.path.join(tmp_dir, fname)
            if os.path.isfile(fpath) and fname.endswith(".json"):
                with open(fpath, "r", encoding="utf-8") as f:
                    files_blob[fname] = json.load(f)

        raw_dump = None
        if hasattr(backend, "dumps"):
            try:
                dumped = backend.dumps()
                if isinstance(dumped, str) and dumped.strip():
                    raw_dump = dumped
            except Exception:
                pass

        if not files_blob and not raw_dump:
            warn("未导出任何 Garmin Token 数据，跳过持久化。")
            return

        envelope = json.dumps(
            {"format": "garmin_v3_bundle", "files": files_blob, "raw_dump": raw_dump},
            ensure_ascii=False,
        )
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        sb_req(
            "POST",
            "/rest/v1/garmin_tokens?on_conflict=user_id",
            json_body={
                "user_id": USER_ID,
                "oauth1_token": files_blob.get("oauth1_token.json"),
                "oauth2_token": files_blob.get("garmin_tokens.json") or files_blob.get("oauth2_token.json"),
                "token_dump": envelope,
                "last_refreshed_at": now_iso,
                "updated_at": now_iso,
            },
            headers=UPSERT_HEADERS,
            allow_fail=True,
        )
    except Exception as e:
        warn(f"保存 Garmin Token 失败（不影响本次抓取）: {str(e)[:140]}")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def login_garmin_with_token():
    log(f"garminconnect 版本: {getattr(garminconnect, '__version__', 'unknown')}")
    token_dir = tempfile.mkdtemp(prefix="garmin_tok_")
    try:
        cached = None
        if SERVICE_KEY:
            res = sb_req(
                "GET",
                f"/rest/v1/garmin_tokens?user_id=eq.{USER_ID}&limit=1",
                allow_fail=True,
            )
            if res is not None:
                rows = res.json()
                if rows:
                    cached = rows[0]

        if cached:
            store_arg = _restore_token_arg(cached, token_dir)
            if store_arg:
                try:
                    client = Garmin()
                    client.login(tokenstore=store_arg)
                    log("Garmin Token 恢复成功（0 次密码登录）。")
                    save_garmin_token(client)
                    return client
                except Exception as e:
                    warn(f"缓存 Token 失效，回退账号密码登录: {str(e)[:140]}")

        client = Garmin(EMAIL, PASSWORD)
        client.login()
        log("Garmin 账号密码登录成功，正在持久化 Token...")
        save_garmin_token(client)
        return client
    finally:
        shutil.rmtree(token_dir, ignore_errors=True)


# ==================== 4. 高频曲线解析与深层生理特征计算 ====================
def parse_intraday_points(target_date, tz, hr_data, stress_data, bb_data):
    day_start_ms = int(datetime.datetime(target_date.year, target_date.month, target_date.day, 0, 0, 0, tzinfo=tz).timestamp() * 1000)
    day_end_ms = int(datetime.datetime(target_date.year, target_date.month, target_date.day, 23, 59, 59, tzinfo=tz).timestamp() * 1000)

    def to_hhmm(ts_ms):
        return datetime.datetime.fromtimestamp(ts_ms / 1000, tz=tz).strftime("%H:%M")

    # 心率 2 分钟级
    hr_map = {}
    for item in (safe_get(hr_data, "heartRateValues") or []):
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            ts, v = item[0], item[1]
            if isinstance(ts, (int, float)) and isinstance(v, (int, float)) and 25 <= v <= 240:
                ts_i = int(ts)
                if day_start_ms <= ts_i <= day_end_ms:
                    hr_map[ts_i] = int(v)
    hr_sorted = sorted(hr_map.items())
    hr_points = [[to_hhmm(ts), v] for ts, v in hr_sorted]

    # 压力 3 分钟级
    st_map = {}
    for item in (safe_get(stress_data, "stressValuesArray") or []):
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            ts, v = item[0], item[1]
            if isinstance(ts, (int, float)) and isinstance(v, (int, float)) and 0 <= v <= 100:
                ts_i = int(ts)
                if day_start_ms <= ts_i <= day_end_ms:
                    st_map[ts_i] = int(v)
    st_sorted = sorted(st_map.items())
    stress_points = [[to_hhmm(ts), v] for ts, v in st_sorted]

    # 电量 3 分钟级
    bb_map = {}
    raw_bb = safe_get(stress_data, "bodyBatteryValuesArray") or []
    if not raw_bb and isinstance(bb_data, list):
        for entry in bb_data:
            if isinstance(entry, dict) and entry.get("bodyBatteryValuesArray"):
                raw_bb.extend(entry["bodyBatteryValuesArray"])
    for item in raw_bb:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            ts = item[0]
            v = item[2] if len(item) >= 3 and isinstance(item[2], (int, float)) else item[1]
            if isinstance(ts, (int, float)) and isinstance(v, (int, float)) and 0 <= v <= 100:
                ts_i = int(ts)
                if day_start_ms <= ts_i <= day_end_ms:
                    bb_map[ts_i] = int(v)
    bb_sorted = sorted(bb_map.items())
    bb_points = [[to_hhmm(ts), v] for ts, v in bb_sorted]

    return hr_sorted, st_sorted, bb_sorted, hr_points, stress_points, bb_points


def compute_intraday_features(target_date, tz, hr_sorted, st_sorted, bb_sorted, sleep_dto, is_today, now_local):
    # 1. 佩戴覆盖度与白天缺块
    hr_hours = set(datetime.datetime.fromtimestamp(ts / 1000, tz=tz).hour for ts, _ in hr_sorted)
    expected_hours = max(1, now_local.hour + 1) if is_today else 24
    wear_coverage_pct = min(100, round(len(hr_hours) / expected_hours * 100))

    day_gaps = []
    post_gap_aftershock = []

    for i in range(1, len(hr_sorted)):
        prev_ts, _ = hr_sorted[i - 1]
        cur_ts, _ = hr_sorted[i]
        gap_min = (cur_ts - prev_ts) / 60000
        if gap_min >= 60:
            s_dt = datetime.datetime.fromtimestamp(prev_ts / 1000, tz=tz)
            e_dt = datetime.datetime.fromtimestamp(cur_ts / 1000, tz=tz)
            if 6 <= s_dt.hour <= 23:
                day_gaps.append({
                    "range": f"{s_dt.strftime('%H:%M')}-{e_dt.strftime('%H:%M')}",
                    "duration_min": round(gap_min),
                })
                after_end = cur_ts + 120 * 60000
                after_hrs = [v for t, v in hr_sorted if cur_ts <= t <= after_end]
                after_sts = [v for t, v in st_sorted if cur_ts <= t <= after_end]
                if len(after_hrs) >= 5:
                    first_half = after_hrs[: max(1, len(after_hrs) // 2)]
                    second_half = after_hrs[max(1, len(after_hrs) // 2):]
                    post_gap_aftershock.append({
                        "rewear_at": e_dt.strftime("%H:%M"),
                        "gap_min": round(gap_min),
                        "after_2h_avg_hr": round(sum(after_hrs) / len(after_hrs), 1),
                        "after_2h_max_hr": max(after_hrs),
                        "hr_drop_slope": round((sum(first_half) / len(first_half)) - (sum(second_half) / len(second_half)), 1),
                        "after_2h_avg_stress": round(sum(after_sts) / len(after_sts), 1) if after_sts else None,
                    })

    # 2. 前半夜 vs 后半夜压力分界 & 夜间最低心率时刻
    night_hrs = [(ts, v) for ts, v in hr_sorted if datetime.datetime.fromtimestamp(ts / 1000, tz=tz).hour < 8]
    night_min_hr, night_min_hr_time = None, None
    if night_hrs:
        min_ts, min_v = min(night_hrs, key=lambda x: x[1])
        night_min_hr = min_v
        night_min_hr_time = datetime.datetime.fromtimestamp(min_ts / 1000, tz=tz).strftime("%H:%M")

    first_half_st = [v for ts, v in st_sorted if 0 <= datetime.datetime.fromtimestamp(ts / 1000, tz=tz).hour < 3]
    second_half_st = [v for ts, v in st_sorted if 3 <= datetime.datetime.fromtimestamp(ts / 1000, tz=tz).hour < 7]

    # 3. 白天低活动静息底噪（09:00-21:00 心率最低 25% 区间中位数，用于睡觉摘表裁判）
    day_hrs = [v for ts, v in hr_sorted if 9 <= datetime.datetime.fromtimestamp(ts / 1000, tz=tz).hour <= 21]
    day_sts = [v for ts, v in st_sorted if 9 <= datetime.datetime.fromtimestamp(ts / 1000, tz=tz).hour <= 21]
    daytime_rest_hr_median = None
    if len(day_hrs) >= 12:
        sorted_d = sorted(day_hrs)
        low_slice = sorted_d[: max(4, len(sorted_d) // 4)]
        daytime_rest_hr_median = round(statistics.median(low_slice), 1)
    daytime_stress_median = round(statistics.median(day_sts), 1) if len(day_sts) >= 6 else None

    # 4. 自动判定 4 种佩戴模式
    has_sleep = bool(safe_get(sleep_dto, "sleepTimeSeconds"))
    if len(hr_sorted) < 20 and not has_sleep:
        wear_mode = "all_unworn"
    elif not has_sleep and len(hr_sorted) >= 20:
        wear_mode = "sleep_unworn"
    elif day_gaps:
        wear_mode = "day_gap"
    else:
        wear_mode = "full"

    # 5. 盘中实时负荷探针（供 14:00 / 17:00 / 21:00 主动推送判定）
    active_load_now = {"is_elevated_now": False}
    if is_today and hr_sorted:
        latest_ts = hr_sorted[-1][0]
        lag_min = round((now_local.timestamp() * 1000 - latest_ts) / 60000)
        win_start = latest_ts - 60 * 60000
        recent_hrs = [v for ts, v in hr_sorted if ts >= win_start]
        recent_sts = [v for ts, v in st_sorted if ts >= win_start]
        recent_bbs = [v for ts, v in bb_sorted if ts >= latest_ts - 120 * 60000]
        bb_drop_2h = (recent_bbs[0] - recent_bbs[-1]) if len(recent_bbs) >= 2 else 0
        avg_hr_60m = round(sum(recent_hrs) / len(recent_hrs), 1) if recent_hrs else None
        max_hr_60m = max(recent_hrs) if recent_hrs else None
        avg_st_60m = round(sum(recent_sts) / len(recent_sts), 1) if recent_sts else None
        latest_bb = bb_sorted[-1][1] if bb_sorted else None

        is_elevated = (
            lag_min <= 90
            and (
                (max_hr_60m is not None and max_hr_60m >= 122 and avg_hr_60m is not None and avg_hr_60m >= 95)
                or (avg_st_60m is not None and avg_st_60m >= 60)
                or (bb_drop_2h >= 18)
            )
        )
        active_load_now = {
            "is_elevated_now": bool(is_elevated),
            "latest_sample_time": datetime.datetime.fromtimestamp(latest_ts / 1000, tz=tz).strftime("%H:%M"),
            "sync_lag_min": lag_min,
            "avg_hr_60m": avg_hr_60m,
            "max_hr_60m": max_hr_60m,
            "avg_stress_60m": avg_st_60m,
            "bb_latest": latest_bb,
            "bb_drop_2h": bb_drop_2h,
        }

    features = {
        "wear_mode": wear_mode,
        "wear_coverage_pct": wear_coverage_pct,
        "night_min_hr": night_min_hr,
        "night_min_hr_time": night_min_hr_time,
        "first_half_night_stress_avg": round(sum(first_half_st) / len(first_half_st), 1) if first_half_st else None,
        "second_half_night_stress_avg": round(sum(second_half_st) / len(second_half_st), 1) if second_half_st else None,
        "daytime_rest_hr_median": daytime_rest_hr_median,
        "daytime_stress_median": daytime_stress_median,
        "day_gaps": day_gaps,
        "post_gap_aftershock": post_gap_aftershock,
        "active_load_now": active_load_now,
    }
    return wear_mode, wear_coverage_pct, features


def build_hourly_slices(schema, target_date, tz, hr_sorted, st_sorted, bb_sorted):
    hr_b = defaultdict(list)
    st_b = defaultdict(list)
    bb_b = defaultdict(list)
    for ts, v in hr_sorted:
        hr_b[datetime.datetime.fromtimestamp(ts / 1000, tz=tz).hour].append(v)
    for ts, v in st_sorted:
        st_b[datetime.datetime.fromtimestamp(ts / 1000, tz=tz).hour].append(v)
    for ts, v in bb_sorted:
        bb_b[datetime.datetime.fromtimestamp(ts / 1000, tz=tz).hour].append(v)

    date_str = target_date.isoformat()
    d_col = schema.date_col("timeline_slices")
    rows = []
    for h in range(24):
        hrs, sts, bbs = hr_b[h], st_b[h], bb_b[h]
        if not hrs and not sts and not bbs:
            continue
        canonical = {
            "user_id": USER_ID,
            d_col: date_str,
            "hour": h,
            "avg_hr": round(sum(hrs) / len(hrs)) if hrs else None,
            "max_hr": max(hrs) if hrs else None,
            "min_hr": min(hrs) if hrs else None,
            "avg_stress": round(sum(sts) / len(sts)) if sts else None,
            "max_stress": max(sts) if sts else None,
            "bb_start": bbs[0] if bbs else None,
            "bb_end": bbs[-1] if bbs else None,
            "bb_delta": (bbs[-1] - bbs[0]) if len(bbs) >= 2 else None,
            "hr_samples": len(hrs),
        }
        aliases = {
            "avg_hr": ["hr_avg"],
            "max_hr": ["hr_max"],
            "min_hr": ["hr_min"],
            "avg_stress": ["stress_avg"],
            "max_stress": ["stress_max"],
            "hr_samples": ["sample_count", "samples"],
        }
        rows.append(schema.map_row("timeline_slices", canonical, aliases))
    return rows


# ==================== 5. 单日专业全量抓取 ====================
def extract_readiness(raw_rd):
    item = raw_rd[0] if isinstance(raw_rd, list) and raw_rd else (raw_rd if isinstance(raw_rd, dict) else {})
    if not isinstance(item, dict):
        return None, None, {}
    score = item.get("score")
    rec_min = item.get("recoveryTime")
    recovery_hours = round(rec_min / 60, 1) if isinstance(rec_min, (int, float)) else None
    factors = {
        "level": item.get("level"),
        "sleep_factor_pct": item.get("sleepScoreFactorPercent"),
        "recovery_factor_pct": item.get("recoveryTimeFactorPercent"),
        "hrv_factor_pct": item.get("hrvFactorPercent"),
        "stress_history_pct": item.get("stressHistoryFactorPercent"),
        "sleep_history_pct": item.get("sleepHistoryFactorPercent"),
        "acute_load": item.get("acuteLoad"),
    }
    factors = {k: v for k, v in factors.items() if v is not None}
    return score, recovery_hours, factors


def extract_training_status(raw_ts):
    if not isinstance(raw_ts, dict):
        return {}, None, None, None, None
    lb_map = safe_get(raw_ts, "mostRecentTrainingLoadBalance", "metricsTrainingLoadBalanceDTOMap") or {}
    lb = next(iter(lb_map.values()), {}) if isinstance(lb_map, dict) else {}
    load_focus = {
        "aerobic_low": lb.get("monthlyLoadAerobicLow"),
        "aerobic_high": lb.get("monthlyLoadAerobicHigh"),
        "anaerobic": lb.get("monthlyLoadAnaerobic"),
        "feedback": lb.get("trainingBalanceFeedbackPhrase"),
    }
    load_focus = {k: v for k, v in load_focus.items() if v is not None}

    st_map = safe_get(raw_ts, "mostRecentTrainingStatus", "latestTrainingStatusData") or {}
    st_obj = next(iter(st_map.values()), {}) if isinstance(st_map, dict) else {}
    ac_dto = safe_get(st_obj, "acuteTrainingLoadDTO") or {}
    acute = ac_dto.get("dailyTrainingLoadAcute")
    chronic = ac_dto.get("dailyTrainingLoadChronic")
    acwr = ac_dto.get("dailyAcuteChronicWorkloadRatio")
    vo2 = safe_get(raw_ts, "mostRecentVO2Max", "generic", "vo2MaxPreciseValue") or safe_get(raw_ts, "mostRecentVO2Max", "generic", "vo2MaxValue")
    return load_focus, acute, chronic, acwr, vo2


def sync_single_day(client, schema, target_date, tz, now_local, light_intraday=False):
    date_str = target_date.isoformat()
    is_today = (target_date == now_local.date())
    log(f"  -> 抓取 {date_str} ({'日内轻量' if light_intraday else '全量专业'})...")

    stats = safe_garmin(f"stats({date_str})", client.get_stats, date_str)
    hr_data = safe_garmin(f"hr({date_str})", client.get_heart_rates, date_str)
    stress_data = safe_garmin(f"stress({date_str})", client.get_stress_data, date_str)
    bb_data = [] if safe_get(stress_data, "bodyBatteryValuesArray") else safe_garmin(f"bb({date_str})", client.get_body_battery, date_str, date_str, default=[])

    sleep_data = {}
    hrv_data = {}
    readiness_raw = {}
    ts_raw = {}
    if not light_intraday:
        sleep_data = safe_garmin(f"sleep({date_str})", client.get_sleep_data, date_str)
        hrv_data = safe_garmin(f"hrv({date_str})", client.get_hrv_data, date_str)
        readiness_raw = safe_garmin(f"readiness({date_str})", client.get_training_readiness, date_str)
        ts_raw = safe_garmin(f"training_status({date_str})", client.get_training_status, date_str)

    dto = safe_get(sleep_data, "dailySleepDTO") or {}
    hr_sorted, st_sorted, bb_sorted, hr_pts, st_pts, bb_pts = parse_intraday_points(
        target_date, tz, hr_data, stress_data, bb_data
    )
    wear_mode, wear_pct, features = compute_intraday_features(
        target_date, tz, hr_sorted, st_sorted, bb_sorted, dto, is_today, now_local
    )

    # 1. 写入高频日内曲线表 intraday_series
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    sb_req(
        "POST",
        "/rest/v1/intraday_series?on_conflict=user_id,physio_date",
        json_body={
            "user_id": USER_ID,
            "physio_date": date_str,
            "hr_points": hr_pts,
            "stress_points": st_pts,
            "bb_points": bb_pts,
            "features": features,
            "sample_count": len(hr_pts),
            "updated_at": now_iso,
        },
        headers=UPSERT_HEADERS,
    )

    # 2. 兼容写入 timeline_slices
    slice_rows = build_hourly_slices(schema, target_date, tz, hr_sorted, st_sorted, bb_sorted)
    if slice_rows:
        d_col = schema.date_col("timeline_slices")
        schema.upsert_smart("timeline_slices", slice_rows, [f"user_id,{d_col},hour", f"{d_col},hour"])

    # 3. 全量模式写入 daily_physiology（日内轻量模式不覆盖今早睡眠结算）
    sleep_score = safe_get(dto, "sleepScores", "overall", "value")
    if not light_intraday:
        rd_score, recovery_hours, rd_factors = extract_readiness(readiness_raw)
        load_focus, acute, chronic, acwr, vo2 = extract_training_status(ts_raw)
        hrv_summary = safe_get(hrv_data, "hrvSummary") or {}
        hrv_avg = hrv_summary.get("lastNightAvg") or safe_get(sleep_data, "avgOvernightHrv")

        def sleep_ts_to_iso(gmt_ms, local_ms):
            if isinstance(gmt_ms, (int, float)):
                return datetime.datetime.fromtimestamp(gmt_ms / 1000, tz=tz).isoformat()
            if isinstance(local_ms, (int, float)):
                return datetime.datetime.fromtimestamp(local_ms / 1000, tz=datetime.timezone.utc).replace(tzinfo=tz).isoformat()
            return None

        d_col = schema.date_col("daily_physiology")
        extra = {
            "sleep_avg_respiration": round_num(dto.get("averageRespirationValue")),
            "sleep_avg_spo2": round_num(dto.get("averageSpO2Value")),
            "sleep_avg_stress": round_num(dto.get("avgSleepStress")),
            "nap_min": sec_to_min(dto.get("napTimeSeconds")),
            "skin_temp_dev_c": round_num(sleep_data.get("avgSkinTempDeviationC"), 2),
            "hrv_weekly_avg": round_num(hrv_summary.get("weeklyAvg")),
            "hrv_baseline": hrv_summary.get("baseline"),
            "bb_lowest": stats.get("bodyBatteryLowestValue"),
            "bb_recent": stats.get("bodyBatteryMostRecentValue"),
            "active_kcal": stats.get("activeKilocalories"),
            "steps": stats.get("totalSteps"),
            "stress_avg": stats.get("averageStressLevel"),
            "acute_load": round_num(acute),
            "chronic_load": round_num(chronic),
            "acwr": round_num(acwr, 2),
            "vo2_max": round_num(vo2),
            "features_summary": features,
        }
        extra = {k: v for k, v in extra.items() if v is not None}

        canonical = {
            "user_id": USER_ID,
            d_col: date_str,
            "sleep_score": sleep_score,
            "sleep_total_min": sec_to_min(dto.get("sleepTimeSeconds")),
            "sleep_deep_min": sec_to_min(dto.get("deepSleepSeconds")),
            "sleep_light_min": sec_to_min(dto.get("lightSleepSeconds")),
            "sleep_rem_min": sec_to_min(dto.get("remSleepSeconds")),
            "sleep_awake_min": sec_to_min(dto.get("awakeSleepSeconds")),
            "sleep_start_at": sleep_ts_to_iso(dto.get("sleepStartTimestampGMT"), dto.get("sleepStartTimestampLocal")),
            "sleep_end_at": sleep_ts_to_iso(dto.get("sleepEndTimestampGMT"), dto.get("sleepEndTimestampLocal")),
            "resting_hr": stats.get("restingHeartRate"),
            "hrv_avg": round_num(hrv_avg),
            "hrv_status": hrv_summary.get("status"),
            "bb_morning_peak": stats.get("bodyBatteryHighestValue") or stats.get("bodyBatteryMostRecentValue"),
            "bb_lowest": stats.get("bodyBatteryLowestValue"),
            "steps": stats.get("totalSteps"),
            "stress_avg": stats.get("averageStressLevel"),
            "training_readiness": rd_score,
            "acwr": round_num(acwr, 2),
            "vo2_max": round_num(vo2),
            "wear_coverage_pct": wear_pct,
            "recovery_hours": recovery_hours,
            "load_focus": load_focus,
            "readiness_factors": rd_factors,
            "wear_mode": wear_mode,
            "raw_extra": extra,
            "updated_at": now_iso,
        }
        aliases = {
            "sleep_total_min": ["sleep_duration_min"],
            "resting_hr": ["rhr"],
            "hrv_avg": ["hrv_night_avg", "hrv_last_night_avg"],
            "bb_morning_peak": ["morning_bb", "body_battery_peak", "body_battery"],
            "raw_extra": ["extra_metrics"],
        }
        mapped = schema.map_row("daily_physiology", canonical, aliases)
        schema.upsert_smart("daily_physiology", [mapped], [f"user_id,{d_col}", d_col])

    return {
        "date": date_str,
        "sleep_score": sleep_score,
        "wear_mode": wear_mode,
        "active_load_now": features.get("active_load_now", {}),
    }


# ==================== 6. 主动运动全明细抓取 ====================
def sync_workouts(client, schema, start_date, end_date):
    acts = safe_garmin(
        f"activities({start_date}~{end_date})",
        client.get_activities_by_date,
        start_date.isoformat(),
        end_date.isoformat(),
        default=[],
    )
    if not isinstance(acts, list) or not acts:
        return 0

    d_col = schema.date_col("workouts")
    rows = []
    for a in acts:
        if not isinstance(a, dict):
            continue
        act_id = str(a.get("activityId") or "")
        start_local = str(a.get("startTimeLocal") or "")
        act_date = start_local[:10] if len(start_local) >= 10 else end_date.isoformat()
        dur_sec = a.get("duration")
        dist_m = a.get("distance")

        hr_zones = {
            f"z{z}": round(a.get(f"hrTimeInZone_{z}", 0))
            for z in range(1, 6)
            if isinstance(a.get(f"hrTimeInZone_{z}"), (int, float))
        }
        raw_meta = {
            "aerobic_te": round_num(a.get("aerobicTrainingEffect")),
            "anaerobic_te": round_num(a.get("anaerobicTrainingEffect")),
            "training_effect_label": a.get("trainingEffectLabel"),
            "calories": a.get("calories"),
            "hr_zones_sec": hr_zones,
            "avg_speed_mps": round_num(a.get("averageSpeed"), 2),
        }
        raw_meta = {k: v for k, v in raw_meta.items() if v is not None}

        canonical = {
            "user_id": USER_ID,
            d_col: act_date,
            "garmin_activity_id": act_id,
            "activity_type": safe_get(a, "activityType", "typeKey") or "other",
            "activity_name": a.get("activityName") or "运动记录",
            "start_time_local": start_local or None,
            "duration_sec": round(dur_sec) if isinstance(dur_sec, (int, float)) else None,
            "duration_min": sec_to_min(dur_sec),
            "distance_m": round(dist_m) if isinstance(dist_m, (int, float)) else None,
            "avg_hr": round(a["averageHR"]) if isinstance(a.get("averageHR"), (int, float)) else None,
            "max_hr": round(a["maxHR"]) if isinstance(a.get("maxHR"), (int, float)) else None,
            "training_load": round_num(a.get("activityTrainingLoad")),
            "hr_zones": hr_zones,
            "raw_data": raw_meta,
        }
        aliases = {
            "garmin_activity_id": ["activity_id", "external_id"],
            "raw_data": ["extra", "raw_extra", "splits"],
        }
        rows.append(schema.map_row("workouts", canonical, aliases))

    if rows:
        schema.upsert_smart(
            "workouts",
            rows,
            ["user_id,garmin_activity_id", "garmin_activity_id", "user_id,activity_id", "activity_id"],
        )
    return len(rows)


def cleanup_old_intraday(today_date):
    cutoff = (today_date - datetime.timedelta(days=32)).isoformat()
    sb_req("DELETE", f"/rest/v1/intraday_series?user_id=eq.{USER_ID}&physio_date=lt.{cutoff}", allow_fail=True)


# ==================== 7. 主流程调度 ====================
def main():
    schema = SchemaHelper()
    tz, offset_min = get_local_tz(schema)
    now_local = datetime.datetime.now(tz)
    today = now_local.date()

    mode = SYNC_MODE
    if mode == "auto":
        res = sb_req("GET", f"/rest/v1/intraday_series?user_id=eq.{USER_ID}&select=physio_date&limit=7", allow_fail=True)
        existing_cnt = len(res.json()) if (res is not None and isinstance(res.json(), list)) else 0
        if existing_cnt < 7:
            mode = "backfill_30d"
        elif now_local.hour >= 12:
            mode = "intraday"
        elif today.weekday() == 6:
            mode = "weekly_14d"
        else:
            mode = "daily_7d"

    log(f"[{now_local.strftime('%Y-%m-%d %H:%M')} UTC{offset_min/60:+.0f}] 启动模式: {mode}")
    client = login_garmin_with_token()

    if mode == "intraday":
        info = sync_single_day(client, schema, today, tz, now_local, light_intraday=True)
        w_cnt = sync_workouts(client, schema, today, today)
        save_garmin_token(client)
        elevated = bool(safe_get(info, "active_load_now", "is_elevated_now"))
        log(f"日内轻量完成: workouts={w_cnt}, elevated_now={elevated}, load={info.get('active_load_now')}")
        if elevated or w_cnt > 0:
            set_gh_output("trigger_action", "intraday_pulse")
        else:
            set_gh_output("trigger_action", "none")
        return

    days_back = 30 if mode == "backfill_30d" else (14 if mode == "weekly_14d" else 7)
    start_date = today - datetime.timedelta(days=days_back)
    log(f"开始滚动回刷区间: {start_date.isoformat()} ~ {today.isoformat()}（共 {days_back + 1} 天）")

    w_cnt = sync_workouts(client, schema, start_date, today)
    log(f"主动运动同步完成: {w_cnt} 条")

    today_info = None
    for i in range(days_back, -1, -1):
        d = today - datetime.timedelta(days=i)
        res_info = sync_single_day(client, schema, d, tz, now_local, light_intraday=False)
        if d == today:
            today_info = res_info
        if days_back >= 14:
            time.sleep(0.4)

    cleanup_old_intraday(today)
    save_garmin_token(client)
    log(f"全量滚动完成！今日睡眠分={today_info.get('sleep_score') if today_info else None}")

    if mode in ("daily_7d", "weekly_14d") and today_info and today_info.get("sleep_score") is not None:
        set_gh_output("trigger_action", "regenerate")
    else:
        set_gh_output("trigger_action", "none")


if __name__ == "__main__":
    main()
