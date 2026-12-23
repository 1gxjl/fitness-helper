import os, sys, json, time, shutil, tempfile, datetime, statistics
from collections import defaultdict
import requests, garminconnect
from garminconnect import Garmin

try:
    from zoneinfo import ZoneInfo
except Exception:
    ZoneInfo = None

UID = "00000000-0000-0000-0000-000000000001"
TIMEOUT = 35
EMAIL = os.environ["GARMIN_EMAIL"].strip()
PASSWORD = os.environ["GARMIN_PASSWORD"].strip()
SB_URL = os.environ["SUPABASE_URL"].strip().rstrip("/")
SVC_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
SB_KEY = SVC_KEY or os.environ["SUPABASE_KEY"].strip()
SYNC_MODE = (os.environ.get("SYNC_MODE") or "auto").strip().lower()

H_BASE = {"apikey": SB_KEY, "Authorization": f"Bearer {SB_KEY}", "Content-Type": "application/json"}
H_UPSERT = {**H_BASE, "Prefer": "resolution=merge-duplicates,return=minimal"}

log = lambda m: print(m, flush=True)
warn = lambda m: print(f"::warning::{m}", flush=True)
rnum = lambda v, d=1: round(v, d) if isinstance(v, (int, float)) else None
inum = lambda v: round(v) if isinstance(v, (int, float)) else None
s2m = lambda v: round(v / 60) if isinstance(v, (int, float)) else None

def sget(obj, *keys, default=None):
    for k in keys:
        if not isinstance(obj, dict) or obj.get(k) is None:
            return default
        obj = obj[k]
    return obj

def sb(method, path, body=None, headers=None, allow_fail=False):
    r = requests.request(method, f"{SB_URL}{path}", json=body, headers=headers or H_BASE, timeout=TIMEOUT)
    if r.status_code not in (200, 201, 204):
        if allow_fail:
            return None
        raise RuntimeError(f"SB {method} {path} {r.status_code}: {r.text[:280]}")
    return r

def gcall(label, fn, *args, default=None):
    try:
        res = fn(*args)
        return res if res is not None else ({} if default is None else default)
    except Exception as e:
        warn(f"{label} 跳过: {str(e)[:120]}")
        return {} if default is None else default

class Schema:
    def __init__(self):
        self.cols, self.ints = {}, {}
        r = sb("GET", "/rest/v1/", allow_fail=True)
        for tbl, meta in ((r.json().get("definitions") if r else None) or {}).items():
            props = meta.get("properties")
            if isinstance(props, dict):
                self.cols[tbl] = set(props.keys())
                self.ints[tbl] = {c for c, p in props.items() if isinstance(p, dict) and (p.get("type") == "integer" or p.get("format") in ("integer", "bigint", "smallint"))}

    def clean(self, tbl, row):
        cols, ints = self.cols.get(tbl), self.ints.get(tbl, set())
        out = {}
        for k, v in row.items():
            if v is None or (cols and k not in cols):
                continue
            out[k] = round(v) if isinstance(v, float) and k in ints else v
        return out

    def upsert(self, tbl, rows, conflict):
        if not rows:
            return
        cleaned = [self.clean(tbl, r) for r in rows]
        keys = sorted(set().union(*(r.keys() for r in cleaned)))
        norm = [{k: r.get(k) for k in keys} for r in cleaned]
        sb("POST", f"/rest/v1/{tbl}?on_conflict={conflict}", norm, H_UPSERT)

def get_cfg_and_tz():
    r = sb("GET", f"/rest/v1/app_config?user_id=eq.{UID}&limit=1", allow_fail=True)
    cfg = (r.json() or [{}])[0] if r else {}
    tz_iana = cfg.get("timezone_iana") or "Asia/Bangkok"
    off = int(cfg.get("tz_offset_min") or 420)
    if ZoneInfo:
        try:
            tz = ZoneInfo(tz_iana)
            return cfg, tz, tz_iana, int(datetime.datetime.now(tz).utcoffset().total_seconds() // 60)
        except Exception:
            pass
    return cfg, datetime.timezone(datetime.timedelta(minutes=off)), tz_iana, off

def patch_cfg(fields=None, meta_patch=None):
    r = sb("GET", f"/rest/v1/app_config?user_id=eq.{UID}&limit=1", allow_fail=True)
    cur = (r.json() or [{}])[0] if r else {}
    body = {**(fields or {}), "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat()}
    if meta_patch:
        body["health_meta"] = {**(cur.get("health_meta") or {}), **meta_patch}
    sb("PATCH", f"/rest/v1/app_config?user_id=eq.{UID}", body, allow_fail=True)

def call_brain(payload):
    log(f"唤醒 brain-api: {payload}")
    r = requests.post(f"{SB_URL}/functions/v1/brain-api", headers=H_BASE, json=payload, timeout=110)
    if not r.ok:
        raise RuntimeError(f"brain-api HTTP {r.status_code}: {r.text[:240]}")
    log(f"brain-api 完成: {r.text[:160]}")

# ---------- Garmin 0.3.x 免密 Token 持久化 ----------
def _tok_backend(client):
    for a in ("client", "garth"):
        obj = getattr(client, a, None)
        if obj is not None and (hasattr(obj, "dump") or hasattr(obj, "dumps")):
            return obj
    return client

def save_token(client):
    if not SVC_KEY:
        return
    tmp = tempfile.mkdtemp(prefix="g_save_")
    try:
        bk = _tok_backend(client)
        if hasattr(bk, "dump"):
            bk.dump(tmp)
        files = {f: json.load(open(os.path.join(tmp, f), encoding="utf-8")) for f in sorted(os.listdir(tmp)) if f.endswith(".json")}
        raw = bk.dumps() if hasattr(bk, "dumps") else None
        if not files and not raw:
            return
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        sb("POST", "/rest/v1/garmin_tokens?on_conflict=user_id", {
            "user_id": UID,
            "oauth1_token": files.get("oauth1_token.json"),
            "oauth2_token": files.get("garmin_tokens.json") or files.get("oauth2_token.json"),
            "token_dump": json.dumps({"format": "garmin_v3_bundle", "files": files, "raw_dump": raw}, ensure_ascii=False),
            "last_refreshed_at": now,
            "updated_at": now,
        }, H_UPSERT, allow_fail=True)
    except Exception as e:
        warn(f"保存 Token 跳过: {str(e)[:120]}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

def login_garmin():
    log(f"garminconnect {getattr(garminconnect, '__version__', '?')}")
    tmp = tempfile.mkdtemp(prefix="g_tok_")
    try:
        r = sb("GET", f"/rest/v1/garmin_tokens?user_id=eq.{UID}&limit=1", allow_fail=True) if SVC_KEY else None
        cached = (r.json() or [None])[0] if r else None
        arg = None
        if cached:
            raw = cached.get("token_dump")
            if isinstance(raw, str) and raw.strip():
                try:
                    p = json.loads(raw)
                    if isinstance(p, dict) and p.get("format") == "garmin_v3_bundle" and p.get("files"):
                        for fn, content in p["files"].items():
                            json.dump(content, open(os.path.join(tmp, os.path.basename(fn)), "w", encoding="utf-8"))
                        arg = tmp
                    elif isinstance(p, dict) and ("di_token" in p or "access_token" in p):
                        json.dump(p, open(os.path.join(tmp, "garmin_tokens.json"), "w", encoding="utf-8"))
                        arg = tmp
                    else:
                        arg = p.get("raw_dump") if isinstance(p, dict) else raw.strip()
                except Exception:
                    arg = raw.strip()
        if arg:
            try:
                c = Garmin()
                c.login(tokenstore=arg)
                log("Token 免密登录成功")
                save_token(c)
                return c
            except Exception as e:
                warn(f"缓存 Token 失效，回退密码登录: {str(e)[:120]}")
        c = Garmin(EMAIL, PASSWORD)
        c.login()
        log("密码登录成功，写入 Token")
        save_token(c)
        return c
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

# ---------- 高频解析 + 特征预计算 ----------
def parse_points(d, tz, hr_d, st_d, bb_d):
    s_ms = int(datetime.datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=tz).timestamp() * 1000)
    e_ms = int(datetime.datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=tz).timestamp() * 1000)
    hhmm = lambda ms: datetime.datetime.fromtimestamp(ms / 1000, tz=tz).strftime("%H:%M")

    def extract(arr, lo, hi, idx=1):
        m = {}
        for x in (arr or []):
            if isinstance(x, (list, tuple)) and len(x) >= 2:
                ts = x[0]
                v = x[idx] if len(x) > idx and isinstance(x[idx], (int, float)) else x[1]
                if isinstance(ts, (int, float)) and isinstance(v, (int, float)) and lo <= v <= hi and s_ms <= int(ts) <= e_ms:
                    m[int(ts)] = int(v)
        sd = sorted(m.items())
        return sd, [[hhmm(t), v] for t, v in sd]

    hr_s, hr_p = extract(sget(hr_d, "heartRateValues"), 25, 240, 1)
    st_s, st_p = extract(sget(st_d, "stressValuesArray"), 0, 100, 1)
    raw_bb = sget(st_d, "bodyBatteryValuesArray") or []
    if not raw_bb and isinstance(bb_d, list):
        for e in bb_d:
            if isinstance(e, dict):
                raw_bb.extend(e.get("bodyBatteryValuesArray") or [])
    bb_s, bb_p = extract(raw_bb, 0, 100, 2)
    return hr_s, st_s, bb_s, hr_p, st_p, bb_p

def compute_features(tz, hr_s, st_s, bb_s, has_sleep, is_today, now_local):
    hr_h = {datetime.datetime.fromtimestamp(t / 1000, tz=tz).hour for t, _ in hr_s}
    cov = min(100, round(len(hr_h) / max(1, now_local.hour + 1 if is_today else 24) * 100))
    gaps, shocks = [], []
    for i in range(1, len(hr_s)):
        pt, ct = hr_s[i - 1][0], hr_s[i][0]
        gm = (ct - pt) / 60000
        if gm >= 60:
            sd = datetime.datetime.fromtimestamp(pt / 1000, tz=tz)
            ed = datetime.datetime.fromtimestamp(ct / 1000, tz=tz)
            if 6 <= sd.hour <= 23:
                gaps.append({"range": f"{sd.strftime('%H:%M')}-{ed.strftime('%H:%M')}", "duration_min": round(gm)})
                ah = [v for t, v in hr_s if ct <= t <= ct + 7200000]
                ast = [v for t, v in st_s if ct <= t <= ct + 7200000]
                if len(ah) >= 5:
                    mid = max(1, len(ah) // 2)
                    shocks.append({
                        "rewear_at": ed.strftime("%H:%M"), "gap_min": round(gm),
                        "after_2h_avg_hr": round(sum(ah) / len(ah), 1), "after_2h_max_hr": max(ah),
                        "hr_drop_slope": round(sum(ah[:mid]) / mid - sum(ah[mid:]) / len(ah[mid:]), 1),
                        "after_2h_avg_stress": round(sum(ast) / len(ast), 1) if ast else None,
                    })

    nhr = [(t, v) for t, v in hr_s if datetime.datetime.fromtimestamp(t / 1000, tz=tz).hour < 8]
    n_min_t, n_min_v = min(nhr, key=lambda x: x[1]) if nhr else (None, None)
    fh = [v for t, v in st_s if 0 <= datetime.datetime.fromtimestamp(t / 1000, tz=tz).hour < 3]
    sh = [v for t, v in st_s if 3 <= datetime.datetime.fromtimestamp(t / 1000, tz=tz).hour < 7]
    dhr = sorted(v for t, v in hr_s if 9 <= datetime.datetime.fromtimestamp(t / 1000, tz=tz).hour <= 21)
    dst = [v for t, v in st_s if 9 <= datetime.datetime.fromtimestamp(t / 1000, tz=tz).hour <= 21]

    wear = "all_unworn" if len(hr_s) < 20 and not has_sleep else ("sleep_unworn" if not has_sleep else ("day_gap" if gaps else "full"))
    load_now = {"is_elevated_now": False}
    if is_today and hr_s:
        lt = hr_s[-1][0]
        lag = round((now_local.timestamp() * 1000 - lt) / 60000)
        rh = [v for t, v in hr_s if t >= lt - 3600000]
        rs = [v for t, v in st_s if t >= lt - 3600000]
        rb = [v for t, v in bb_s if t >= lt - 7200000]
        drop = (rb[0] - rb[-1]) if len(rb) >= 2 else 0
        ah60, mh60 = (round(sum(rh) / len(rh), 1), max(rh)) if rh else (None, None)
        as60 = round(sum(rs) / len(rs), 1) if rs else None
        elev = lag <= 90 and ((mh60 and mh60 >= 122 and ah60 and ah60 >= 95) or (as60 and as60 >= 62) or drop >= 18)
        load_now = {
            "is_elevated_now": bool(elev), "latest_sample_time": datetime.datetime.fromtimestamp(lt / 1000, tz=tz).strftime("%H:%M"),
            "sync_lag_min": lag, "avg_hr_60m": ah60, "max_hr_60m": mh60, "avg_stress_60m": as60,
            "bb_latest": bb_s[-1][1] if bb_s else None, "bb_drop_2h": drop,
        }

    return wear, cov, {
        "wear_mode": wear, "wear_coverage_pct": cov,
        "night_min_hr": n_min_v, "night_min_hr_time": datetime.datetime.fromtimestamp(n_min_t / 1000, tz=tz).strftime("%H:%M") if n_min_t else None,
        "first_half_night_stress_avg": round(sum(fh) / len(fh), 1) if fh else None,
        "second_half_night_stress_avg": round(sum(sh) / len(sh), 1) if sh else None,
        "daytime_rest_hr_median": round(statistics.median(dhr[:max(4, len(dhr) // 4)]), 1) if len(dhr) >= 12 else None,
        "daytime_stress_median": round(statistics.median(dst), 1) if len(dst) >= 6 else None,
        "day_gaps": gaps, "post_gap_aftershock": shocks, "active_load_now": load_now,
    }

def sync_day(client, schema, d, tz, tz_iana, now_local, *, light=False, prev_cache=None, write_physio=True):
    ds = d.isoformat()
    is_today = (d == now_local.date())
    stats = gcall(f"stats({ds})", client.get_stats, ds)
    hr_d = gcall(f"hr({ds})", client.get_heart_rates, ds)
    st_d = gcall(f"stress({ds})", client.get_stress_data, ds)
    bb_d = [] if sget(st_d, "bodyBatteryValuesArray") else gcall(f"bb({ds})", client.get_body_battery, ds, ds, default=[])

    sl_d = hrv_d = rd_d = ts_d = {}
    if not light and write_physio:
        sl_d = gcall(f"sleep({ds})", client.get_sleep_data, ds)
        hrv_d = gcall(f"hrv({ds})", client.get_hrv_data, ds)
        rd_d = gcall(f"readiness({ds})", client.get_training_readiness, ds)
        ts_d = gcall(f"ts({ds})", client.get_training_status, ds)

    dto = sget(sl_d, "dailySleepDTO") or {}
    sl_score = sget(dto, "sleepScores", "overall", "value")
    has_sleep = bool(dto.get("sleepTimeSeconds")) or sl_score is not None
    hr_s, st_s, bb_s, hr_p, st_p, bb_p = parse_points(d, tz, hr_d, st_d, bb_d)
    wear, cov, feat = compute_features(tz, hr_s, st_s, bb_s, has_sleep, is_today, now_local)
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()

    sb("POST", "/rest/v1/intraday_series?on_conflict=user_id,physio_date", {
        "user_id": UID, "physio_date": ds, "hr_points": hr_p, "stress_points": st_p,
        "bb_points": bb_p, "features": feat, "sample_count": len(hr_p), "updated_at": now_iso,
    }, H_UPSERT)

    hb, stb, bbb = defaultdict(list), defaultdict(list), defaultdict(list)
    for t, v in hr_s: hb[datetime.datetime.fromtimestamp(t / 1000, tz=tz).hour].append(v)
    for t, v in st_s: stb[datetime.datetime.fromtimestamp(t / 1000, tz=tz).hour].append(v)
    for t, v in bb_s: bbb[datetime.datetime.fromtimestamp(t / 1000, tz=tz).hour].append(v)
    prev_ds = (d - datetime.timedelta(days=1)).isoformat()
    slices = [{
        "user_id": UID, "slice_date": ds, "physio_date": prev_ds if h < 4 else ds, "hour": h,
        "hr_avg": round(sum(hb[h]) / len(hb[h])) if hb[h] else None, "hr_max": max(hb[h]) if hb[h] else None,
        "hr_min": min(hb[h]) if hb[h] else None, "hr_samples": len(hb[h]),
        "stress_avg": round(sum(stb[h]) / len(stb[h])) if stb[h] else None, "stress_max": max(stb[h]) if stb[h] else None,
        "bb_start": bbb[h][0] if bbb[h] else None, "bb_end": bbb[h][-1] if bbb[h] else None,
        "bb_delta": (bbb[h][-1] - bbb[h][0]) if len(bbb[h]) >= 2 else None,
    } for h in range(24) if hb[h] or stb[h] or bbb[h]]
    schema.upsert("timeline_slices", slices, "user_id,slice_date,hour")

    cache = {"stats": stats, "bb_s": bb_s, "hr_cnt": len(hr_s), "cov": cov, "feat": feat}
    if not light and write_physio:
        pc = prev_cache or {}
        ps, pbb, phc, pcov, pf = pc.get("stats") or {}, pc.get("bb_s") or [], pc.get("hr_cnt") or 0, pc.get("cov", cov), pc.get("feat") or {}
        rd = rd_d[0] if isinstance(rd_d, list) and rd_d else (rd_d if isinstance(rd_d, dict) else {})
        lb = next(iter((sget(ts_d, "mostRecentTrainingLoadBalance", "metricsTrainingLoadBalanceDTOMap") or {}).values()), {})
        st_obj = next(iter((sget(ts_d, "mostRecentTrainingStatus", "latestTrainingStatusData") or {}).values()), {})
        ac_dto = sget(st_obj, "acuteTrainingLoadDTO") or {}
        hrv_s = sget(hrv_d, "hrvSummary") or {}
        sgmt, egmt = dto.get("sleepStartTimestampGMT"), dto.get("sleepEndTimestampGMT")
        to_iso = lambda g, l: datetime.datetime.fromtimestamp(g / 1000, tz=tz).isoformat() if isinstance(g, (int, float)) else (datetime.datetime.fromtimestamp(l / 1000, tz=datetime.timezone.utc).replace(tzinfo=tz).isoformat() if isinstance(l, (int, float)) else None)

        comb_bb = sorted(pbb + bb_s, key=lambda x: x[0])
        bb_pre = None
        if isinstance(sgmt, (int, float)) and comb_bb:
            near = [(abs(t - sgmt), v) for t, v in comb_bb if sgmt - 2700000 <= t <= sgmt] or [(abs(t - sgmt), v) for t, v in comb_bb if abs(t - sgmt) <= 2700000]
            bb_pre = min(near, key=lambda x: x[0])[1] if near else None
        if bb_pre is None:
            bb_pre = pbb[-1][1] if pbb else ps.get("bodyBatteryMostRecentValue")

        bb_peak = stats.get("bodyBatteryHighestValue") or stats.get("bodyBatteryMostRecentValue")
        rhr = stats.get("restingHeartRate") if stats.get("restingHeartRate") is not None else ps.get("restingHeartRate")
        sw = "all_unworn" if phc < 20 and not has_sleep else ("sleep_unworn" if not has_sleep else ("day_gap" if pf.get("day_gaps") else "full"))
        orig = "garmin_full" if has_sleep and pcov >= 70 else ("garmin_partial" if has_sleep or phc >= 20 or rhr is not None else "unworn")

        if any([has_sleep, rhr is not None, phc >= 5, (ps.get("totalSteps") or 0) > 0, bb_peak is not None, is_today]):
            row = {
                "user_id": UID, "physio_date": prev_ds, "wake_date": ds, "timezone_iana": tz_iana,
                "sleep_start_at": to_iso(sgmt, dto.get("sleepStartTimestampLocal")),
                "sleep_end_at": to_iso(egmt, dto.get("sleepEndTimestampLocal")),
                "sleep_score": inum(sl_score), "sleep_total_min": s2m(dto.get("sleepTimeSeconds")),
                "sleep_deep_min": s2m(dto.get("deepSleepSeconds")), "sleep_light_min": s2m(dto.get("lightSleepSeconds")),
                "sleep_rem_min": s2m(dto.get("remSleepSeconds")), "sleep_awake_min": s2m(dto.get("awakeSleepSeconds")),
                "sleep_nap_min": s2m(dto.get("napTimeSeconds")), "sleep_avg_stress": rnum(dto.get("avgSleepStress")),
                "sleep_avg_resp": rnum(dto.get("averageRespirationValue")), "sleep_avg_spo2": rnum(dto.get("averageSpO2Value")),
                "resting_hr": inum(rhr), "hrv_night_avg": rnum(hrv_s.get("lastNightAvg") or sl_d.get("avgOvernightHrv")),
                "hrv_weekly_avg": rnum(hrv_s.get("weeklyAvg")), "hrv_status": hrv_s.get("status"),
                "hrv_baseline_low": rnum(sget(hrv_s, "baseline", "balancedLow")),
                "hrv_baseline_high": rnum(sget(hrv_s, "baseline", "balancedUpper")),
                "bb_pre_bed": inum(bb_pre), "bb_morning_peak": inum(bb_peak),
                "bb_charged": inum(stats.get("bodyBatteryChargedValue")), "bb_drained": inum(ps.get("bodyBatteryDrainedValue")),
                "steps_total": inum(ps.get("totalSteps")), "distance_m": inum(ps.get("totalDistanceMeters")),
                "active_kcal": inum(ps.get("activeKilocalories")), "moderate_min": inum(ps.get("moderateIntensityMinutes")),
                "vigorous_min": inum(ps.get("vigorousIntensityMinutes")), "stress_day_avg": inum(ps.get("averageStressLevel")),
                "stress_day_max": inum(ps.get("maxStressLevel")), "hr_day_min": inum(ps.get("minHeartRate")),
                "hr_day_max": inum(ps.get("maxHeartRate")), "training_readiness": inum(rd.get("score")),
                "acute_load": rnum(ac_dto.get("dailyTrainingLoadAcute")), "chronic_load": rnum(ac_dto.get("dailyTrainingLoadChronic")),
                "vo2_max": rnum(sget(ts_d, "mostRecentVO2Max", "generic", "vo2MaxPreciseValue") or sget(ts_d, "mostRecentVO2Max", "generic", "vo2MaxValue")),
                "wear_coverage_pct": inum(pcov), "data_origin": orig, "wear_mode": sw,
                "recovery_hours": rnum(rd["recoveryTime"] / 60) if isinstance(rd.get("recoveryTime"), (int, float)) else None,
                "load_focus": {k: v for k, v in {"aerobic_low": lb.get("monthlyLoadAerobicLow"), "aerobic_high": lb.get("monthlyLoadAerobicHigh"), "anaerobic": lb.get("monthlyLoadAnaerobic"), "feedback": lb.get("trainingBalanceFeedbackPhrase")}.items() if v is not None},
                "readiness_factors": {k: v for k, v in {"level": rd.get("level"), "sleep_factor_pct": rd.get("sleepScoreFactorPercent"), "recovery_factor_pct": rd.get("recoveryTimeFactorPercent"), "hrv_factor_pct": rd.get("hrvFactorPercent")}.items() if v is not None},
                "raw_extra": {k: v for k, v in {"skin_temp_dev_c": rnum(sl_d.get("avgSkinTempDeviationC"), 2), "acwr": rnum(ac_dto.get("dailyAcuteChronicWorkloadRatio"), 2), "day_features": pf, "wake_features": feat}.items() if v is not None},
                "updated_at": now_iso,
            }
            schema.upsert("daily_physiology", [row], "user_id,physio_date")

    return {"sleep_score": sl_score, "load_now": feat["active_load_now"], "cache": cache}

def sync_workouts(client, schema, start_d, end_d, tz):
    acts = gcall(f"acts({start_d}~{end_d})", client.get_activities_by_date, start_d.isoformat(), end_d.isoformat(), default=[])
    rows, meta = [], []
    for a in (acts if isinstance(acts, list) else []):
        aid = str(a.get("activityId") or "").strip()
        if not aid:
            continue
        dt = None
        for raw, is_g in ((a.get("startTimeGMT"), True), (a.get("startTimeLocal"), False)):
            if isinstance(raw, str) and raw.strip():
                try:
                    t = datetime.datetime.fromisoformat(raw.strip().replace(" ", "T"))
                    dt = (t.replace(tzinfo=datetime.timezone.utc).astimezone(tz) if is_g else t.replace(tzinfo=tz)) if t.tzinfo is None else t.astimezone(tz)
                    break
                except Exception:
                    pass
        dur = a.get("duration")
        end_dt = dt + datetime.timedelta(seconds=float(dur)) if dt and isinstance(dur, (int, float)) else None
        p_date = (dt.date() - datetime.timedelta(days=1) if dt.hour < 4 else dt.date()).isoformat() if dt else end_d.isoformat()
        spd = a.get("averageSpeed")
        zones = {f"z{z}": round(a[f"hrTimeInZone_{z}"]) for z in range(1, 6) if isinstance(a.get(f"hrTimeInZone_{z}"), (int, float))}
        rows.append({
            "user_id": UID, "physio_date": p_date, "garmin_activity_id": aid,
            "activity_type": sget(a, "activityType", "typeKey") or "other",
            "activity_name": a.get("activityName") or "运动记录",
            "start_at": dt.isoformat() if dt else None, "end_at": end_dt.isoformat() if end_dt else None,
            "duration_sec": inum(dur), "distance_m": rnum(a.get("distance")),
            "avg_pace_sec_per_km": round(1000 / spd) if isinstance(spd, (int, float)) and spd > 0 else None,
            "calories": inum(a.get("calories")), "hr_avg": inum(a.get("averageHR")), "hr_max": inum(a.get("maxHR")),
            "training_load": rnum(a.get("activityTrainingLoad")), "aerobic_te": rnum(a.get("aerobicTrainingEffect")),
            "anaerobic_te": rnum(a.get("anaerobicTrainingEffect")), "hr_zones": zones,
            "raw_extra": {k: v for k, v in {"training_effect_label": a.get("trainingEffectLabel"), "elevation_gain": rnum(a.get("elevationGain")), "total_sets": a.get("totalSets"), "total_reps": a.get("totalReps")}.items() if v is not None},
        })
        meta.append((aid, end_dt.timestamp() * 1000 if end_dt else 0))
    schema.upsert("workouts", rows, "user_id,garmin_activity_id")
    return meta

def run_rolling(client, schema, today, days_back, tz, tz_iana, now_local):
    start_d = today - datetime.timedelta(days=days_back)
    sync_workouts(client, schema, start_d, today, tz)
    prev = None
    today_info = None
    for i in range(days_back, -1, -1):
        d = today - datetime.timedelta(days=i)
        info = sync_day(client, schema, d, tz, tz_iana, now_local, light=False, prev_cache=prev, write_physio=(i != days_back))
        prev = info["cache"]
        if d == today:
            today_info = info
        if days_back >= 14:
            time.sleep(0.35)
    cutoff = (today - datetime.timedelta(days=32)).isoformat()
    sb("DELETE", f"/rest/v1/intraday_series?user_id=eq.{UID}&physio_date=lt.{cutoff}", allow_fail=True)
    return today_info

# ---------- 主流程与 3 事件状态机 ----------
def main():
    schema = Schema()
    cfg, tz, tz_iana, off = get_cfg_and_tz()
    meta = cfg.get("health_meta") or {}
    now_local = datetime.datetime.now(tz)
    today = now_local.date()
    today_str = today.isoformat()
    yest = today - datetime.timedelta(days=1)

    mode = SYNC_MODE
    if mode == "auto":
        r = sb("GET", f"/rest/v1/intraday_series?user_id=eq.{UID}&select=physio_date&limit=7", allow_fail=True)
        if len(r.json() if r else []) < 7:
            mode = "backfill_30d"

    log(f"[{now_local.strftime('%Y-%m-%d %H:%M')} {tz_iana}] mode={mode}")
    client = login_garmin()

    # 1. 手动全量回刷模式（不主动推送）
    if mode in ("backfill_30d", "weekly_14d", "daily_7d"):
        days = 30 if mode == "backfill_30d" else (14 if mode == "weekly_14d" else 7)
        run_rolling(client, schema, today, days, tz, tz_iana, now_local)
        save_token(client)
        patch_cfg({"last_sync_at": datetime.datetime.now(datetime.timezone.utc).isoformat(), "last_sync_status": "ok", "last_sync_error": None})
        return

    # 2. /report 触发的极速实时模式（约 25-35 秒出新报告）
    if mode == "live_now":
        y_info = sync_day(client, schema, yest, tz, tz_iana, now_local, light=True, write_physio=False)
        t_info = sync_day(client, schema, today, tz, tz_iana, now_local, light=False, prev_cache=y_info["cache"], write_physio=True)
        w_meta = sync_workouts(client, schema, today, today, tz)
        save_token(client)
        seen = list(meta.get("notified_workout_ids") or [])
        for wid, _ in w_meta:
            if wid not in seen:
                seen.append(wid)
        mp = {"notified_workout_ids": seen[-40:]}
        if t_info["sleep_score"] is not None:
            mp["morning_sent_date"] = today_str
        patch_cfg({"last_sync_at": datetime.datetime.now(datetime.timezone.utc).isoformat(), "last_sync_status": "ok", "last_sync_error": None}, mp)
        call_brain({"action": "live_report", "wake_date": today_str})
        return

    # 3. 每小时静默保鲜 + 3 类确定性事件状态机（auto）
    morning_done = (meta.get("morning_sent_date") == today_str)
    if "morning_sent_date" not in meta:
        rb = sb("GET", f"/rest/v1/daily_briefings?user_id=eq.{UID}&wake_date=eq.{today_str}&input_completeness=eq.full&limit=1", allow_fail=True)
        if rb and rb.json():
            morning_done = True
            patch_cfg(meta_patch={"morning_sent_date": today_str})

    if not morning_done:
        y_info = sync_day(client, schema, yest, tz, tz_iana, now_local, light=True, write_physio=False)
        t_info = sync_day(client, schema, today, tz, tz_iana, now_local, light=False, prev_cache=y_info["cache"], write_physio=True)
    else:
        t_info = sync_day(client, schema, today, tz, tz_iana, now_local, light=True, write_physio=False)

    w_meta = sync_workouts(client, schema, today, today, tz)

    # 每日首次拿到睡眠分时，自动滚刷近 7 天（周日 14 天）吸收佳明事后微调
    if t_info["sleep_score"] is not None and meta.get("rolling_synced_date") != today_str:
        days = 14 if today.weekday() == 6 else 7
        log(f"今日睡眠已出分({t_info['sleep_score']})，执行每日 {days} 天滚刷保准...")
        t_info = run_rolling(client, schema, today, days, tz, tz_iana, now_local)
        patch_cfg(meta_patch={"rolling_synced_date": today_str})

    save_token(client)
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    patch_cfg({"last_sync_at": now_utc.isoformat(), "last_sync_status": "ok", "last_sync_error": None})

    # 初始化已通知运动基线（首次升级不补发旧运动）
    notified = meta.get("notified_workout_ids")
    if notified is None:
        rw = sb("GET", f"/rest/v1/workouts?user_id=eq.{UID}&select=garmin_activity_id&order=start_at.desc&limit=40", allow_fail=True)
        notified = [str(x["garmin_activity_id"]) for x in (rw.json() if rw else [])]
        patch_cfg(meta_patch={"notified_workout_ids": notified})
    notified_set = set(map(str, notified))
    new_wids = [wid for wid, _ in w_meta if wid not in notified_set]

    # 事件 A：每日早报（有睡眠分即推，全天硬锁 1 次）
    if t_info["sleep_score"] is not None and not morning_done:
        call_brain({"action": "morning_briefing", "wake_date": today_str})
        merged = list(dict.fromkeys(list(notified) + [wid for wid, _ in w_meta]))[-40:]
        patch_cfg(meta_patch={"morning_sent_date": today_str, "notified_workout_ids": merged})
        return

    # 事件 A2：睡觉摘表主动询问（满 11:00 仍无睡眠分，轻问 1 次，不锁死后续补传升级）
    if t_info["sleep_score"] is None and not morning_done and now_local.hour >= 11 and meta.get("unworn_asked_date") != today_str:
        call_brain({"action": "unworn_ask", "wake_date": today_str})
        patch_cfg(meta_patch={"unworn_asked_date": today_str})
        return

    # 事件 B：新运动完成（按 garmin_activity_id 精确去重，绝不反复误触发）
    if new_wids:
        call_brain({"action": "new_workout", "wake_date": today_str, "workout_ids": new_wids})
        patch_cfg(meta_patch={"notified_workout_ids": (list(notified) + new_wids)[-40:]})
        return

    # 事件 C：盘中显著异动（4 小时冷却 + 排除 90 分钟内刚练完的余温）
    ln = t_info["load_now"]
    now_ms = int(now_utc.timestamp() * 1000)
    recent_w = any(now_ms - end_ms < 5400_000 for _, end_ms in w_meta if end_ms)
    if ln.get("is_elevated_now") and not recent_w and (now_ms - int(meta.get("last_alert_at") or 0) >= 14400_000):
        detail = f"截至 {ln.get('latest_sample_time')}，近60分均/峰心率 {ln.get('avg_hr_60m')}/{ln.get('max_hr_60m')}、压力 {ln.get('avg_stress_60m')}、2小时掉电 {ln.get('bb_drop_2h')}"
        call_brain({"action": "intraday_alert", "wake_date": today_str, "alert_detail": detail})
        patch_cfg(meta_patch={"last_alert_at": now_ms})
        return

    log("无新事件，静默入库完成（0 次 AI 调用）。")

if __name__ == "__main__":
    try:
        main()
    except Exception as err:
        log(f"[致命错误] {err}")
        patch_cfg({"last_sync_at": datetime.datetime.now(datetime.timezone.utc).isoformat(), "last_sync_status": "error", "last_sync_error": str(err)[:400]})
        sys.exit(1)
