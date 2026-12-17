import os
import re
import sys
import json
import datetime
from collections import defaultdict
import requests
from garminconnect import Garmin
from google import genai

# 1. 基础配置与泰国时区（UTC+7）
BKK_TZ = datetime.timezone(datetime.timedelta(hours=7))

email = os.environ["GARMIN_EMAIL"]
password = os.environ["GARMIN_PASSWORD"]
supabase_url = os.environ["SUPABASE_URL"].rstrip("/")
supabase_key = os.environ["SUPABASE_KEY"]
gemini_api_key = os.environ["GEMINI_API_KEY"]

now_local = datetime.datetime.now(BKK_TZ)
today = now_local.date()
today_str = today.isoformat()
yesterday = (today - datetime.timedelta(days=1)).isoformat()
day_before = (today - datetime.timedelta(days=2)).isoformat()

headers = {
    "apikey": supabase_key,
    "Authorization": f"Bearer {supabase_key}",
    "Content-Type": "application/json",
    "Prefer": "return=representation",
}
upsert_headers = {**headers, "Prefer": "resolution=merge-duplicates,return=minimal"}


def parse_ai_json(raw_text):
    cleaned = (raw_text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        data = json.loads(cleaned)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    match = re.search(r"\{[\s\S]*\}", cleaned)
    if match:
        try:
            data = json.loads(match.group(0))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {"report_text": (raw_text or "").strip(), "memory_updates": [], "prompt_question": ""}


# 2. 防重复锁：若昨天睡眠分已入库，直接退出不登录 Garmin
print(f"[{now_local.strftime('%Y-%m-%d %H:%M:%S')} UTC+7] 开始巡检 {yesterday} 数据...", flush=True)
check_res = requests.get(
    f"{supabase_url}/rest/v1/daily_vitals?date=eq.{yesterday}&source=eq.garmin&select=id,sleep_score",
    headers=headers,
)
check_res.raise_for_status()
existing_rows = check_res.json()
if existing_rows and existing_rows[0].get("sleep_score") is not None:
    print(f"{yesterday} 睡眠数据已存在（sleep_score={existing_rows[0]['sleep_score']}），直接退出不登录 Garmin。", flush=True)
    sys.exit(0)

print(f"尚未抓到 {yesterday} 睡眠数据，正在登录 Garmin...", flush=True)
client = Garmin(email, password)
client.login()
print("Garmin 登录成功，正在拉取生理指标...", flush=True)

# 3. 抓取昨天基础生理数据
stats = client.get_stats(yesterday) or {}
sleep_data = client.get_sleep_data(yesterday) or {}

sleep_score = None
if "dailySleepDTO" in sleep_data and sleep_data["dailySleepDTO"]:
    sleep_score = (
        sleep_data["dailySleepDTO"]
        .get("sleepScores", {})
        .get("overall", {})
        .get("value")
    )

resting_hr = stats.get("restingHeartRate")
body_battery = stats.get("bodyBatteryMostRecentValue")
if body_battery is None:
    body_battery = stats.get("bodyBatteryHighestValue")

hrv_status = "UNKNOWN"
try:
    hrv_data = client.get_hrv_data(yesterday)
    if hrv_data and "hrvSummary" in hrv_data and hrv_data["hrvSummary"]:
        hrv_status = hrv_data["hrvSummary"].get("status") or "UNKNOWN"
except Exception as e:
    print("获取 HRV 失败:", e, flush=True)

# 4. 抓取全天心率：按泰国时间聚合小时桶 + 扫描飙升段 + 检测断档
hourly_buckets = defaultdict(list)
anomalies = []
hr_gaps = []
try:
    hr_data = client.get_heart_rates(yesterday) or {}
    raw_hr_values = hr_data.get("heartRateValues") or []
    hr_values = sorted(
        [item for item in raw_hr_values if item and len(item) >= 2 and item[0] is not None and item[1] is not None],
        key=lambda x: x[0],
    )

    HR_THRESHOLD = 110
    MIN_SPIKE_MIN = 15
    SPIKE_BREAK_MIN = 15
    MIN_GAP_MIN = 90

    in_spike = False
    spike_start_ts = None
    spike_hrs = []
    last_ts_ms = None

    def flush_spike(end_ts_ms):
        global in_spike, spike_start_ts, spike_hrs
        if in_spike and spike_start_ts is not None and end_ts_ms is not None:
            duration_min = (end_ts_ms - spike_start_ts) / 60000
            if duration_min >= MIN_SPIKE_MIN:
                start_str = datetime.datetime.fromtimestamp(spike_start_ts / 1000, tz=BKK_TZ).strftime("%H:%M")
                end_str = datetime.datetime.fromtimestamp(end_ts_ms / 1000, tz=BKK_TZ).strftime("%H:%M")
                anomalies.append({
                    "time_range": f"{start_str}-{end_str}",
                    "duration_min": round(duration_min),
                    "avg_hr": round(sum(spike_hrs) / len(spike_hrs)),
                    "max_hr": max(spike_hrs),
                })
        in_spike = False
        spike_start_ts = None
        spike_hrs = []

    for ts_ms, hr in hr_values:
        if last_ts_ms is not None:
            delta_min = (ts_ms - last_ts_ms) / 60000
            if delta_min >= SPIKE_BREAK_MIN and in_spike:
                flush_spike(last_ts_ms)
            if delta_min >= MIN_GAP_MIN:
                g_start = datetime.datetime.fromtimestamp(last_ts_ms / 1000, tz=BKK_TZ).strftime("%H:%M")
                g_end = datetime.datetime.fromtimestamp(ts_ms / 1000, tz=BKK_TZ).strftime("%H:%M")
                hr_gaps.append({"time_range": f"{g_start}-{g_end}", "duration_min": round(delta_min)})

        dt = datetime.datetime.fromtimestamp(ts_ms / 1000, tz=BKK_TZ)
        hourly_buckets[dt.hour].append(hr)

        if hr >= HR_THRESHOLD:
            if not in_spike:
                in_spike = True
                spike_start_ts = ts_ms
                spike_hrs = [hr]
            else:
                spike_hrs.append(hr)
        elif in_spike:
            flush_spike(ts_ms)

        last_ts_ms = ts_ms

    if in_spike:
        flush_spike(last_ts_ms)
except Exception as e:
    print("处理心率曲线失败:", e, flush=True)

# 5. 写入 daily_vitals
vitals_payload = {
    "date": yesterday,
    "source": "garmin",
    "sleep_score": sleep_score,
    "hrv_status": hrv_status,
    "body_battery": body_battery,
    "resting_hr": resting_hr,
    "anomalies": anomalies,
}
if existing_rows:
    row_id = existing_rows[0]["id"]
    requests.patch(
        f"{supabase_url}/rest/v1/daily_vitals?id=eq.{row_id}",
        json=vitals_payload,
        headers=headers,
    ).raise_for_status()
else:
    requests.post(
        f"{supabase_url}/rest/v1/daily_vitals",
        json=vitals_payload,
        headers=headers,
    ).raise_for_status()
print("daily_vitals 写入成功", flush=True)

# 6. 写入 hourly_hr
hourly_rows = []
yesterday_hourly_summary = {}
for hour, hrs in sorted(hourly_buckets.items()):
    avg_hr = round(sum(hrs) / len(hrs))
    yesterday_hourly_summary[hour] = avg_hr
    hourly_rows.append({"date": yesterday, "hour": hour, "avg_hr": avg_hr, "max_hr": max(hrs)})

if hourly_rows:
    hr_res = requests.post(
        f"{supabase_url}/rest/v1/hourly_hr?on_conflict=date,hour",
        json=hourly_rows,
        headers=upsert_headers,
    )
    print(f"hourly_hr 写入状态码: {hr_res.status_code}", flush=True)

# 未到最后一次巡检（12:00）且未出睡眠分数时，暂不调 AI，等下一整点继续看
if sleep_score is None and now_local.hour < 12:
    print(f"{yesterday} 尚未同步到睡眠分数（当前泰国时间 {now_local.strftime('%H:%M')}），等待下一整点巡检。", flush=True)
    sys.exit(0)

# 7. 读取三段式闭环所需的全部上下文（不含任何写死的人物画像）
start_30d = (today - datetime.timedelta(days=31)).isoformat()
vitals_hist_res = requests.get(
    f"{supabase_url}/rest/v1/daily_vitals?date=gte.{start_30d}&date=lt.{yesterday}&order=date.asc&select=date,sleep_score,body_battery,resting_hr,hrv_status,anomalies",
    headers=headers,
)
vitals_history = vitals_hist_res.json() if vitals_hist_res.status_code == 200 else []
prev_day_vital = next((r for r in reversed(vitals_history) if r.get("date") == day_before), None)

start_7d = (today - datetime.timedelta(days=8)).isoformat()
ctx_res = requests.get(
    f"{supabase_url}/rest/v1/daily_context?date=gte.{start_7d}&date=lte.{yesterday}&order=date.asc&select=date,source_status,subjective_feel,user_reply,prompt_question,inferred_note",
    headers=headers,
)
recent_contexts = ctx_res.json() if ctx_res.status_code == 200 else []
y_ctx = next((r for r in recent_contexts if r.get("date") == yesterday), {})
prev_ctx = next((r for r in recent_contexts if r.get("date") == day_before), {})
user_reply = (y_ctx.get("user_reply") or "").strip()
subjective_feel = (y_ctx.get("subjective_feel") or "").strip()
y_prompt_question = (y_ctx.get("prompt_question") or "").strip()

rt_res = requests.get(
    f"{supabase_url}/rest/v1/user_routine?order=updated_at.desc&limit=1",
    headers=headers,
)
routine_rows = rt_res.json() if rt_res.status_code == 200 else []
routine = routine_rows[0] if routine_rows else {}

mem_res = requests.get(
    f"{supabase_url}/rest/v1/ai_memories?active=eq.true&order=created_at.desc&limit=50&select=id,memory_type,time_pattern,description,date",
    headers=headers,
)
memories = mem_res.json() if mem_res.status_code == 200 else []

# 8. 判断 4 态数据状态并回写昨天 daily_context
has_watch_data = any(x is not None for x in (sleep_score, resting_hr, body_battery))
has_user_input = bool(user_reply or subjective_feel)

if has_watch_data and has_user_input:
    source_status = "measured"
    inferred_note = None
elif has_watch_data and not has_user_input:
    source_status = "inferred_routine"
    win = (routine.get("workout_window") or "").strip()
    inferred_note = f"未手动记录，结合平时规律（{win}）与心率曲线推断。" if win else "未手动记录，结合心率曲线与已知记忆推断。"
elif not has_watch_data and has_user_input:
    source_status = "manual_estimated"
    inferred_note = "未检测到完整手表数据，按你的记录估算负荷。"
else:
    source_status = "context_imputed"
    inferred_note = "未戴表且未记录，结合前后恢复变化与已知记忆做推断。"

requests.post(
    f"{supabase_url}/rest/v1/daily_context?on_conflict=date",
    json={
        "date": yesterday,
        "source_status": source_status,
        "subjective_feel": subjective_feel or None,
        "user_reply": user_reply or None,
        "prompt_question": y_prompt_question or None,
        "inferred_note": inferred_note,
    },
    headers=upsert_headers,
)

# 9. 对比过去 14 天每小时心率基线
start_14d = (today - datetime.timedelta(days=15)).isoformat()
hist_res = requests.get(
    f"{supabase_url}/rest/v1/hourly_hr?date=gte.{start_14d}&date=lt.{yesterday}&select=hour,avg_hr",
    headers=headers,
)
hour_hist_map = defaultdict(list)
for r in (hist_res.json() if hist_res.status_code == 200 else []):
    if r.get("avg_hr") is not None:
        hour_hist_map[r["hour"]].append(r["avg_hr"])

deviations = []
for hour, y_hr in yesterday_hourly_summary.items():
    past_vals = hour_hist_map.get(hour, [])
    if len(past_vals) >= 3:
        baseline_avg = round(sum(past_vals) / len(past_vals))
        diff = y_hr - baseline_avg
        if abs(diff) >= 12:
            deviations.append(f"{hour:02d}:00 平时均 {baseline_avg}，昨天 {y_hr}（{'高' if diff > 0 else '低'} {abs(diff)}）")

# 10. 单次调用 Gemini 4 Hydrogen，同时输出报告、记忆更新与今日追问
prompt = f"""
你是用户的私人健康与训练搭档。你的核心价值在于把【客观生理数据】、【用户真实生活记录】和【已沉淀的动态记忆】结合起来做判断，而不是孤立地复述手表数字。

严格约束：
- 你只能使用下面提供的数据、记录和记忆。**严禁脑补或编造任何未提供过的用户信息**（例如年龄、身高体重、体脂、训练项目、球类、饮食习惯、是否喝咖啡等）。
- 如果某方面信息还没记录过，保持克制，不要瞎猜；需要了解时，可在 prompt_question 里轻轻问一句。
- 禁止使用“手表看到的客观数据”“现实里发生的主观情景”“交叉验证”“置信度”“AI助手”等内部术语。
- 说话直白、自然、像熟悉他的朋友，不客套，不打鸡血。
- 如果昨天缺少睡眠/手表数据，直接按缺失处理并诚实说明边界，不要把缺失当成 0 或“没活动”。
- HRV 若为 UNKNOWN，代表新账号基线建立中，不用提醒用户。

【已沉淀的用户动态记忆（ai_memories）】
{json.dumps(memories, ensure_ascii=False) if memories else '暂无（当前处于冷启动，尚未记录任何个人背景）'}

【用户填写的基础大概规律（user_routine）】
{json.dumps(routine, ensure_ascii=False) if routine else '未设置'}

【昨天 {yesterday} 的三段式素材】
1. 前一天底子（{day_before}）：
   - 生理数据：{json.dumps(prev_day_vital, ensure_ascii=False) if prev_day_vital else '暂无前一天数据'}
   - 前一天情境：{json.dumps(prev_ctx, ensure_ascii=False) if prev_ctx else '无'}
2. 昨天现实情况（状态：{source_status}）：
   - 之前问他的问题：{y_prompt_question or '无'}
   - 他的体感：{subjective_feel or '未填'}
   - 他的随手记/回复：{user_reply or '未记录'}
   - 心率飙升段（>=110bpm 且 >=15 分钟，泰国时间）：{json.dumps(anomalies, ensure_ascii=False) if anomalies else '无明显飙升'}
   - 心率数据断档（>=90 分钟无读数，泰国时间）：{json.dumps(hr_gaps, ensure_ascii=False) if hr_gaps else '无明显断档'}
   - 与过去 14 天同时段心率偏差：{json.dumps(deviations, ensure_ascii=False) if deviations else '基线积累中或无明显偏差'}
3. 今早结算结果：睡眠 {sleep_score}、电量 {body_battery}、静息心率 {resting_hr}、HRV {hrv_status}

【过去最多 30 天历史生理数据】
{json.dumps(vitals_history, ensure_ascii=False) if vitals_history else '刚开始积累'}

请**只输出一个合法 JSON 对象**（不要加代码块包裹或多余文字），结构如下：
{{
  "report_text": "Markdown 格式，不超过 450 字。固定三段：1. **核心因果结论**（2-3 句话串起前一天底子→昨天发生的事→今早结果；若体感和数据打架直接点破） 2. **值得留意的点**（结合趋势或心率细节，点出 1-2 个容易忽略的信号） 3. **今天怎么安排**（仅基于已知信息给出具体强度与恢复建议；信息不足就给通用但实在的恢复/测试建议）",
  "memory_updates": [
    {{
      "action": "add 或 deactivate",
      "id": "deactivate 时填现有记忆的整数 id，add 时填 null",
      "memory_type": "profile（基础背景/目标/旧伤/饮食或摘表习惯）| routine（长期作息或训练惯例）| exception（仅昨天的临时事件）",
      "time_pattern": "可选时间段特征，无则填 null",
      "description": "简洁客观的第三人称事实描述；严禁重复已有记忆",
      "date": "exception 时填 {yesterday}，其余填 null"
    }}
  ],
  "prompt_question": "最多 1 句自然的朋友式提问，或空字符串 \"\""
}}

关于 memory_updates 的规则：
- 只从【昨天用户的随手记/回复】和【user_routine.note 中尚未被记录的新事实】里提取确实有价值的事实。
- 如果用户明确说某项旧习惯改了或某条记忆记错了，用 action="deactivate" 标出旧 id，再用 action="add" 补新的。
- 如果昨天没写任何有新信息的话，memory_updates 必须返回空数组 []。

关于 prompt_question 的规则（只问 1 句，或者不问）：
- 优先级 1：昨天有异常（心率飙升未记录、>=90 分钟断档、缺睡眠/手表数据、体感与恢复数据明显冲突）→ 针对昨天的具体时段或感受轻问 1 句。
- 优先级 2：昨天数据平稳，但 ai_memories 里还缺少关键拼图（如平时怎么运动、当前目标、有无旧伤/喝咖啡/摘表习惯等）→ 挑最关键的 1 点自然问一句。
- 优先级 3：数据平稳且基础画像已经够用 → 返回 ""，不要天天追问。
"""

print("正在调用 gemini-4-hydrogen 生成报告、记忆与追问...", flush=True)
ai_client = genai.Client(api_key=gemini_api_key)
ai_response = ai_client.models.generate_content(
    model="gemini-4-hydrogen",
    contents=prompt,
)
raw_ai_text = (ai_response.text or "").strip()
if not raw_ai_text:
    raise RuntimeError("gemini-4-hydrogen 返回空内容")

parsed = parse_ai_json(raw_ai_text)
report_text = (parsed.get("report_text") or "").strip() or raw_ai_text
memory_updates = parsed.get("memory_updates") if isinstance(parsed.get("memory_updates"), list) else []
prompt_question = (parsed.get("prompt_question") or "").strip()
print(f"AI 返回成功（报告 {len(report_text)} 字，记忆变更 {len(memory_updates)} 条，追问={'有' if prompt_question else '无'}）", flush=True)

# 11. 写入 daily_reports
rep_res = requests.post(
    f"{supabase_url}/rest/v1/daily_reports?on_conflict=date",
    json={"date": yesterday, "report_text": report_text},
    headers=upsert_headers,
)
rep_res.raise_for_status()
print("daily_reports 写入成功", flush=True)

# 12. 应用 ai_memories 增删更新（去重）
valid_mem_ids = {m["id"] for m in memories if m.get("id") is not None}
existing_descs = {(m.get("description") or "").strip() for m in memories}

for item in memory_updates:
    if not isinstance(item, dict):
        continue
    action = (item.get("action") or "").strip().lower()
    if action == "deactivate":
        mid = item.get("id")
        if mid in valid_mem_ids:
            r = requests.patch(
                f"{supabase_url}/rest/v1/ai_memories?id=eq.{mid}",
                json={"active": False},
                headers=headers,
            )
            print(f"停用记忆 id={mid} 状态码: {r.status_code}", flush=True)
    elif action == "add":
        desc = (item.get("description") or "").strip()
        if not desc or desc in existing_descs:
            continue
        mtype = (item.get("memory_type") or "profile").strip().lower()
        if mtype not in ("profile", "routine", "exception"):
            mtype = "profile"
        payload = {
            "memory_type": mtype,
            "time_pattern": (item.get("time_pattern") or "").strip() or None,
            "description": desc,
            "active": True,
            "date": yesterday if mtype == "exception" else None,
        }
        r = requests.post(f"{supabase_url}/rest/v1/ai_memories", json=payload, headers=headers)
        if r.status_code in (200, 201):
            existing_descs.add(desc)
        print(f"新增记忆（{mtype}）状态码: {r.status_code}", flush=True)

# 13. 将今日最多 1 句追问写入今天的 daily_context（绝不覆盖你已写的随手记）
if prompt_question:
    today_res = requests.get(
        f"{supabase_url}/rest/v1/daily_context?date=eq.{today_str}&select=id",
        headers=headers,
    )
    today_rows = today_res.json() if today_res.status_code == 200 else []
    if today_rows:
        r = requests.patch(
            f"{supabase_url}/rest/v1/daily_context?id=eq.{today_rows[0]['id']}",
            json={"prompt_question": prompt_question},
            headers=headers,
        )
    else:
        r = requests.post(
            f"{supabase_url}/rest/v1/daily_context",
            json={
                "date": today_str,
                "source_status": "measured",
                "prompt_question": prompt_question,
            },
            headers=headers,
        )
    print(f"今日追问写入状态码: {r.status_code}", flush=True)

print("本轮巡检全部完成。", flush=True)
