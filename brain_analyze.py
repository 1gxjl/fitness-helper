import os
import re
import sys
import json
import signal
import datetime
from collections import defaultdict
import requests
from google import genai

BKK_TZ = datetime.timezone(datetime.timedelta(hours=7))
MODEL_CANDIDATES = [
    "gemini-4-hydrogen",
    "gemini-3.5-flash-lite",
    "gemini-2.5-flash",
]
FINAL_FALLBACK_HOUR = 15
HTTP_TIMEOUT = 30
AI_TIMEOUT_SEC = 75
MAX_MEMORY_UPDATES = 5
EXCEPTION_KEEP_DAYS = 14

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


def normalize_desc(text):
    return re.sub(r"[\s\W_]+", "", (text or "")).lower()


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


def patch_or_insert_context(date_str, patch_fields, insert_defaults):
    rows = sb_request("GET", f"/rest/v1/daily_context?date=eq.{date_str}&select=id", headers=repr_headers).json()
    if rows:
        sb_request("PATCH", f"/rest/v1/daily_context?id=eq.{rows[0]['id']}", json_body=patch_fields)
        return
    payload = {"date": date_str, **insert_defaults, **patch_fields}
    r = requests.post(f"{supabase_url}/rest/v1/daily_context", json=payload, headers=base_headers, timeout=HTTP_TIMEOUT)
    if r.status_code == 409:
        retry = sb_request("GET", f"/rest/v1/daily_context?date=eq.{date_str}&select=id", headers=repr_headers).json()
        if retry:
            sb_request("PATCH", f"/rest/v1/daily_context?id=eq.{retry[0]['id']}", json_body=patch_fields)
            return
    if r.status_code not in (200, 201, 204):
        raise RuntimeError(f"POST daily_context 失败: {r.status_code} | {r.text[:300]}")


def call_gemini_with_fallback(ai_client, prompt):
    last_err = None
    for model in MODEL_CANDIDATES:
        def _timeout(_s, _f):
            raise TimeoutError(f"{model} 超时 {AI_TIMEOUT_SEC}s")

        has_alarm = hasattr(signal, "SIGALRM")
        old = signal.signal(signal.SIGALRM, _timeout) if has_alarm else None
        if has_alarm:
            signal.alarm(AI_TIMEOUT_SEC)
        try:
            resp = ai_client.models.generate_content(
                model=model,
                contents=prompt,
                config={"response_mime_type": "application/json"},
            )
            txt = (resp.text or "").strip()
            if txt:
                return model, txt
        except Exception as e:
            last_err = e
            warn(f"模型 {model} 失败，尝试备选: {e}")
        finally:
            if has_alarm:
                signal.alarm(0)
                signal.signal(signal.SIGALRM, old)
    raise RuntimeError(f"所有模型均失败: {last_err}")


def parse_json_strict(raw):
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip())
    m = re.search(r"\{[\s\S]*\}", cleaned)
    data = json.loads(m.group(0) if m else cleaned)
    if not isinstance(data, dict) or not str(data.get("report_text") or "").strip():
        raise RuntimeError("AI JSON 缺少有效 report_text")
    return data


# 1. 检查是否已有完整报告
existing_reports = sb_request("GET", f"/rest/v1/daily_reports?date=eq.{yesterday}&select=id,is_complete", headers=repr_headers).json()
if existing_reports and existing_reports[0].get("is_complete") is True:
    log(f"{yesterday} 完整日报已存在，大脑跳过。")
    sys.exit(0)

# 2. 读取生理数据（过滤旧口径 v1_legacy_pre_bed）
vitals_rows = sb_request(
    "GET",
    f"/rest/v1/daily_vitals?date=gte.{(today - datetime.timedelta(days=31)).isoformat()}&date=lte.{yesterday}&order=date.asc&select=date,sleep_score,hrv_status,body_battery,resting_hr,anomalies,extra_metrics,metric_version,data_origin,is_outlier",
    headers=repr_headers,
).json()
valid_vitals = [v for v in vitals_rows if v.get("metric_version") != "v1_legacy_pre_bed"]
y_vital = next((v for v in reversed(valid_vitals) if v.get("date") == yesterday), {})
prev_vital = next((v for v in reversed(valid_vitals) if v.get("date") == day_before), None)

sleep_score = y_vital.get("sleep_score")
if sleep_score is None and now_local.hour < FINAL_FALLBACK_HOUR and not existing_reports:
    log(f"{today_str} 尚未出睡眠分且未到 {FINAL_FALLBACK_HOUR}:00 兜底，大脑等待。")
    sys.exit(0)

# 3. 读取情境与记忆（分层隔离，防 exception 挤掉 profile）
ctxs = sb_request(
    "GET",
    f"/rest/v1/daily_context?date=gte.{(today - datetime.timedelta(days=8)).isoformat()}&date=lte.{yesterday}&order=date.asc&select=date,source_status,subjective_feel,user_reply,prompt_question,inferred_note",
    headers=repr_headers,
).json()
y_ctx = next((c for c in ctxs if c.get("date") == yesterday), {})
prev_ctx = next((c for c in ctxs if c.get("date") == day_before), {})
user_reply = (y_ctx.get("user_reply") or "").strip()
subjective_feel = (y_ctx.get("subjective_feel") or "").strip()
y_question = (y_ctx.get("prompt_question") or "").strip()

exp_cutoff = (today - datetime.timedelta(days=EXCEPTION_KEEP_DAYS)).isoformat()
sb_request("PATCH", f"/rest/v1/ai_memories?memory_type=eq.exception&active=eq.true&date=lt.{exp_cutoff}", json_body={"active": False})

core_mems = sb_request("GET", "/rest/v1/ai_memories?active=eq.true&memory_type=in.(profile,routine)&order=id.asc&limit=100&select=id,memory_type,time_pattern,description,date", headers=repr_headers).json()
exc_mems = sb_request("GET", f"/rest/v1/ai_memories?active=eq.true&memory_type=eq.exception&date=gte.{exp_cutoff}&order=date.desc&limit=30&select=id,memory_type,time_pattern,description,date", headers=repr_headers).json()
memories = core_mems + exc_mems

# 4. 4 态判定与基线过滤（剔除 is_outlier=true）
has_user = bool(user_reply or subjective_feel)
if sleep_score is not None and has_user:
    source_status, inferred_note = "measured", None
elif sleep_score is not None:
    source_status, inferred_note = "inferred_routine", "未手动记录，结合心率曲线与已知记忆推断。"
elif has_user:
    source_status, inferred_note = "manual_estimated", "缺晨起睡眠分，按你的描述做边界估算。"
else:
    source_status, inferred_note = "context_imputed", "缺手表睡眠与自述，按前后记录做谨慎推断。"

patch_or_insert_context(
    yesterday,
    {"source_status": source_status, "inferred_note": inferred_note},
    {"subjective_feel": subjective_feel or None, "user_reply": user_reply or None, "prompt_question": y_question or None},
)

baseline_vitals = [v for v in valid_vitals if not v.get("is_outlier") and v.get("date") != yesterday][-14:]
calibration_days = len([v for v in baseline_vitals if v.get("sleep_score") is not None])
calibration_stage = "baseline_ready" if calibration_days >= 14 else f"calibrating_{max(calibration_days, 1)}d"

# 5. 生成报告、记忆更新与追问（先抛判断、算因果、不念内部术语）
prompt = f"""
你是用户的私人健康与训练搭档。
核心要求：
1. 第一句直接给判断或冲突，不报指标流水账；算清“今天这么干，明天会怎样”的因果与代价；一屏说完、克制留白。
2. 零数据或校准期（{calibration_stage}）也能靠推理和已知记录给出有吸引力的判断，严禁编造不存在的用户画像或假数值。
3. 禁止使用“客观数据/主观推断/交叉验证/置信度/AI助手”等内部术语。
4. 跨日归因：{yesterday} 的回复可能是在回答 {y_question or '无'}。

记忆：{json.dumps(memories, ensure_ascii=False)}
昨日生理：{json.dumps(y_vital, ensure_ascii=False)}
前日生理：{json.dumps(prev_vital, ensure_ascii=False)}
昨日情境：{json.dumps({"status": source_status, "feel": subjective_feel, "reply": user_reply, "prev_ctx": prev_ctx}, ensure_ascii=False)}
近14天非异常基线样本数：{calibration_days}

只输出合法 JSON：
{{
  "report_text": "Markdown，<=420字，三段：核心因果结论 / 值得留意的点 / 今天怎么安排",
  "memory_updates": [
    {{"action":"add|deactivate","id":null,"memory_type":"profile|routine|exception","time_pattern":null,"description":"","date":null}}
  ],
  "prompt_question": "最多1句自然追问或空字符串"
}}
"""

ai_client = genai.Client(api_key=gemini_api_key)
used_model, raw_txt = call_gemini_with_fallback(ai_client, prompt)
parsed = parse_json_strict(raw_txt)

is_complete = sleep_score is not None
sb_request(
    "POST",
    "/rest/v1/daily_reports?on_conflict=date",
    json_body={
        "date": yesterday,
        "report_text": parsed["report_text"].strip(),
        "model_name": used_model,
        "is_complete": is_complete,
        "calibration_stage": calibration_stage,
    },
    headers=upsert_headers,
)

# 6. 记忆去重写入（严格分来源，防 AI 自嗨污染）
valid_ids = {int(m["id"]) for m in memories if m.get("id") is not None}
seen_norms = {normalize_desc(m.get("description")) for m in memories if m.get("description")}
for item in (parsed.get("memory_updates") or [])[:MAX_MEMORY_UPDATES]:
    if not isinstance(item, dict):
        continue
    act = str(item.get("action") or "").lower()
    if act == "deactivate":
        try:
            mid = int(item.get("id"))
        except (TypeError, ValueError):
            continue
        if mid in valid_ids:
            sb_request("PATCH", f"/rest/v1/ai_memories?id=eq.{mid}", json_body={"active": False})
    elif act == "add":
        desc = str(item.get("description") or "").strip()
        norm = normalize_desc(desc)
        if not desc or not norm or norm in seen_norms:
            continue
        mtype = str(item.get("memory_type") or "profile").lower()
        if mtype not in ("profile", "routine", "exception"):
            mtype = "profile"
        mem_date = yesterday if mtype == "exception" else None
        sb_request(
            "POST",
            "/rest/v1/ai_memories",
            json_body={
                "memory_type": mtype,
                "time_pattern": item.get("time_pattern"),
                "description": desc,
                "active": True,
                "date": mem_date,
                "source_type": "ai_inferred_from_reply",
            },
        )
        seen_norms.add(norm)

q = (parsed.get("prompt_question") or "").strip()
if q:
    patch_or_insert_context(today_str, {"prompt_question": q}, {"source_status": "pending", "clarification_state": "pending"})

log(f"大脑完成：date={yesterday}, model={used_model}, complete={is_complete}, stage={calibration_stage}")
