import os
import re
import sys
import json
import time
import signal
import datetime
import requests
from google import genai

BKK_TZ = datetime.timezone(datetime.timedelta(hours=7))
PHYSIO_CUTOFF_HOUR = 4  # 凌晨 00:00–03:59 归入前一个清醒日
MODEL_CANDIDATES = [
    ("gemini-4-hydrogen", 110, 1),      # 旗舰优先，放宽到 110s，尝试 1 次
    ("gemini-3.5-flash-lite", 45, 3),   # 兜底模型遇 503 高峰时自动退避重试最多 3 次
]
FINAL_FALLBACK_HOUR = 15
HTTP_TIMEOUT = 30
MAX_MEMORY_UPDATES = 5
EXCEPTION_KEEP_DAYS = 14

supabase_url = os.environ["SUPABASE_URL"].strip().rstrip("/")
supabase_key = (
    os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    or os.environ["SUPABASE_KEY"].strip()
)
gemini_api_key = os.environ["GEMINI_API_KEY"].strip()

now_local = datetime.datetime.now(BKK_TZ)
physio_now = now_local - datetime.timedelta(hours=PHYSIO_CUTOFF_HOUR)
today = physio_now.date()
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


def extract_reply_text(ctx_row):
    if not ctx_row:
        return ""
    entries = ctx_row.get("note_entries")
    if isinstance(entries, list) and entries:
        parts = [str(e.get("text") or "").strip() for e in entries if isinstance(e, dict)]
        joined = "\n".join([p for p in parts if p])
        if joined:
            return joined
    return str(ctx_row.get("user_reply") or "").strip()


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
    for model, timeout_sec, max_attempts in MODEL_CANDIDATES:
        for attempt in range(1, max_attempts + 1):
            def _timeout(_s, _f):
                raise TimeoutError(f"{model} 超时 {timeout_sec}s")

            has_alarm = hasattr(signal, "SIGALRM")
            old = signal.signal(signal.SIGALRM, _timeout) if has_alarm else None
            if has_alarm:
                signal.alarm(timeout_sec)
            try:
                log(f"调用模型 {model}（第 {attempt}/{max_attempts} 次，超时上限 {timeout_sec}s）...")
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
                err_str = str(e)
                warn(f"模型 {model} 第 {attempt} 次失败: {err_str[:220]}")
                # 遇 503 / 临时过载且还有重试次数，退避等待后再试
                if attempt < max_attempts and ("503" in err_str or "UNAVAILABLE" in err_str or "429" in err_str):
                    wait_sec = 6 * attempt
                    log(f"等待 {wait_sec}s 后重试 {model}...")
                    time.sleep(wait_sec)
            finally:
                if has_alarm:
                    signal.alarm(0)
                    signal.signal(signal.SIGALRM, old)
    raise RuntimeError(f"所有模型均失败: {last_err}")


def render_report_text(report_json):
    headline = str(report_json.get("headline") or "").strip()
    causal = str(report_json.get("causal_insight") or "").strip()
    choices = report_json.get("today_choices") or {}
    move = str(choices.get("move") or "").strip()
    rest = str(choices.get("rest") or "").strip()

    lines = []
    if headline:
        lines.append(f"### {headline}")
    if causal:
        lines.append(causal)
    if move or rest:
        if move:
            lines.append(f"- **想继续动**：{move}")
        if rest:
            lines.append(f"- **想歇一天**：{rest}")
    return "\n\n".join(lines).strip()


def parse_json_strict(raw):
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip())
    m = re.search(r"\{[\s\S]*\}", cleaned)
    data = json.loads(m.group(0) if m else cleaned)
    if not isinstance(data, dict):
        raise RuntimeError("AI JSON 不是对象")

    rj = data.get("report_json")
    if isinstance(rj, dict) and str(rj.get("headline") or "").strip() and str(rj.get("causal_insight") or "").strip():
        choices = rj.get("today_choices") if isinstance(rj.get("today_choices"), dict) else {}
        clean_rj = {
            "headline": str(rj.get("headline") or "").strip(),
            "causal_insight": str(rj.get("causal_insight") or "").strip(),
            "today_choices": {
                "move": str(choices.get("move") or "").strip(),
                "rest": str(choices.get("rest") or "").strip(),
            },
        }
        data["report_json"] = clean_rj
        data["report_text"] = render_report_text(clean_rj)
        return data

    if str(data.get("report_text") or "").strip():
        data["report_json"] = None
        return data

    raise RuntimeError("AI JSON 缺少有效的 report_json 或 report_text")


existing_reports = sb_request(
    "GET",
    f"/rest/v1/daily_reports?date=eq.{yesterday}&select=id,is_complete",
    headers=repr_headers,
).json()
if existing_reports and existing_reports[0].get("is_complete") is True:
    log(f"{yesterday} 完整日报已存在，大脑跳过。")
    sys.exit(0)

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

ctxs = sb_request(
    "GET",
    f"/rest/v1/daily_context?date=gte.{(today - datetime.timedelta(days=8)).isoformat()}&date=lte.{today_str}&order=date.asc&select=date,source_status,subjective_feel,user_reply,note_entries,prompt_question,inferred_note",
    headers=repr_headers,
).json()
y_ctx = next((c for c in ctxs if c.get("date") == yesterday), {})
t_ctx = next((c for c in ctxs if c.get("date") == today_str), {})
prev_ctx = next((c for c in ctxs if c.get("date") == day_before), {})

user_reply = extract_reply_text(y_ctx)
t_reply = extract_reply_text(t_ctx)
subjective_feel = (y_ctx.get("subjective_feel") or "").strip()
y_question = (y_ctx.get("prompt_question") or "").strip()

exp_cutoff = (today - datetime.timedelta(days=EXCEPTION_KEEP_DAYS)).isoformat()
sb_request(
    "PATCH",
    f"/rest/v1/ai_memories?memory_type=eq.exception&active=eq.true&date=lt.{exp_cutoff}",
    json_body={"active": False},
)

core_mems = sb_request(
    "GET",
    "/rest/v1/ai_memories?active=eq.true&memory_type=in.(profile,routine)&order=id.asc&limit=100&select=id,memory_type,time_pattern,description,date",
    headers=repr_headers,
).json()
exc_mems = sb_request(
    "GET",
    f"/rest/v1/ai_memories?active=eq.true&memory_type=eq.exception&date=gte.{exp_cutoff}&order=date.desc&limit=30&select=id,memory_type,time_pattern,description,date",
    headers=repr_headers,
).json()
memories = core_mems + exc_mems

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

prompt = f"""
你是用户的私人健康与训练搭档。说话像懂他身体的熟人：冷静、直白、有洞察，绝不写说明书、不念指标流水账、不喊空洞口号。

【绝对禁忌】
1. 禁止出现“建议彻底放空/注意休息/合理安排训练/适度运动/多喝水/客观数据/主观推断/交叉验证/置信度”等厂商废话和内部术语。
2. 严禁编造任何未提供过的用户信息（年龄、身高体重、项目、饮食、伤病等）。
3. headline 和 causal_insight 严禁复读同一句话。headline 不报数字，直接抛一句反差判断或结论（≤22字）。
4. 严格区分日期：结算对象是 {yesterday}，当前清醒日是 {today_str}。若今日线索里有事，只能当“今天刚发生的线索”，不能写成 {yesterday} 做的。
5. 若 prev_vital 为空或为旧口径，不要编造“前日底子”。若提到身体电量，只能作为因果切片写进 causal_insight（如“昨晚充进多少、晨起峰值到多少”），不要报孤立死数字。

【语气红黑榜（Few-Shot 锚点）】
- 禁用（厂商废话）：昨晚睡眠分数 88 分，静息心率 47 bpm，HRV 平衡。昨天运动量较大但恢复良好，建议今天合理安排训练，注意拉伸和补充水分。
- 正确（熟人人话）：
  headline: "早晚两顿都扛住了，但今天别贪第二顿。"
  causal_insight: "昨天早上空腹爬坡加晚上 4 公里，总负荷不轻，但今早睡眠深度和夜间心率都没被拉垮，说明这波有氧量还在你底盘承受范围内。不过下肢的累积疲劳往往隔 48 小时才冒泡，今天不酸不代表明天不沉。"
  today_choices:
    move: "切上肢力量或低冲击活动，把下肢彻底让出来，明天恢复不会掉链子。"
    rest: "今天彻底减负，明后天腿发沉、睡眠变浅的风险会明显压低。"

- 禁用（零数据废话）：已收到你的疲惫反馈，由于缺少设备数据，建议今天多休息、早点睡觉。
- 正确（零数据推理感）：
  headline: "睡够还发沉，八成是前两天的账今天才结。"
  causal_insight: "没戴表不影响判断——“时长够了却提不起劲”很少是昨晚单夜的问题，更像是前两天连着消耗攒下的延迟疲劳，或者睡前脑子一直没真正停下来。"
  today_choices:
    move: "先做 10 分钟动态热身看身体能不能热开，热不开立刻收手改散步。"
    rest: "干脆歇一天，明天精神弹回来的速度通常比硬撑快得多。"

【输入素材】
- 记忆：{json.dumps(memories, ensure_ascii=False)}
- 结算日({yesterday})生理：{json.dumps(y_vital, ensure_ascii=False)}
- 前一日({day_before})生理：{json.dumps(prev_vital, ensure_ascii=False)}
- 结算日情境：{json.dumps({"status": source_status, "feel": subjective_feel, "reply": user_reply, "prev_reply": extract_reply_text(prev_ctx)}, ensure_ascii=False)}
- 今日({today_str})刚记线索：{json.dumps({"feel": t_ctx.get("subjective_feel"), "reply": t_reply}, ensure_ascii=False)}
- 有效校准天数：{calibration_days}

只输出一个合法 JSON 对象：
{{
  "report_json": {{
    "headline": "≤22字，一句反差判断，不报数字，不与正文重复",
    "causal_insight": "2-3句直白洞察，串起现实事件与身体反应（及48h滞后/睡眠结构/夜间压力/电量充入等有效切片）",
    "today_choices": {{
      "move": "今天如果想动，具体怎么选 + 换来什么/付出什么代价",
      "rest": "今天如果想歇，彻底减负 + 换来什么好处"
    }}
  }},
  "memory_updates": [
    {{"action":"add|deactivate","id":null,"memory_type":"profile|routine|exception","time_pattern":null,"description":"","date":null}}
  ],
  "prompt_question": "最多1句像朋友一样的自然追问（仅在有异常、断档、冲突或缺少关键拼图时才问），平稳则返回空字符串"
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
        "report_json": parsed.get("report_json"),
        "model_name": used_model,
        "is_complete": is_complete,
        "calibration_stage": calibration_stage,
    },
    headers=upsert_headers,
)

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
