import os
import sys
import datetime
from collections import defaultdict
import requests
from garminconnect import Garmin
from google import genai

# 1. 读取环境变量
email = os.environ["GARMIN_EMAIL"]
password = os.environ["GARMIN_PASSWORD"]
supabase_url = os.environ["SUPABASE_URL"].rstrip("/")
supabase_key = os.environ["SUPABASE_KEY"]
gemini_api_key = os.environ["GEMINI_API_KEY"]

today = datetime.date.today()
yesterday = (today - datetime.timedelta(days=1)).isoformat()
day_before = (today - datetime.timedelta(days=2)).isoformat()

headers = {
    "apikey": supabase_key,
    "Authorization": f"Bearer {supabase_key}",
    "Content-Type": "application/json",
    "Prefer": "return=representation"
}
upsert_headers = {**headers, "Prefer": "resolution=merge-duplicates,return=minimal"}

# 2. 防重复锁：先查 Supabase 是否已抓到昨天的睡眠分数，有了就直接退出不登录 Garmin
check_res = requests.get(
    f"{supabase_url}/rest/v1/daily_vitals?date=eq.{yesterday}&source=eq.garmin&select=id,sleep_score",
    headers=headers
)
existing_rows = check_res.json() if check_res.status_code == 200 else []
if existing_rows and existing_rows[0].get("sleep_score") is not None:
    print(f"昨天 ({yesterday}) 的睡眠数据已抓取完毕（sleep_score={existing_rows[0]['sleep_score']}），本次巡检直接退出，不登录 Garmin。")
    sys.exit(0)

print(f"尚未抓到 {yesterday} 的睡眠数据，正在登录 Garmin 抓取...")
client = Garmin(email, password)
client.login()

# 3. 抓取昨天基础生理数据
stats = client.get_stats(yesterday)
sleep_data = client.get_sleep_data(yesterday)

sleep_score = None
if sleep_data and "dailySleepDTO" in sleep_data:
    sleep_score = sleep_data["dailySleepDTO"].get("sleepScores", {}).get("overall", {}).get("value")

resting_hr = stats.get("restingHeartRate")
body_battery = stats.get("bodyBatteryMostRecentValue") or stats.get("bodyBatteryHighestValue")

hrv_status = "UNKNOWN"
try:
    hrv_data = client.get_hrv_data(yesterday)
    if hrv_data and "hrvSummary" in hrv_data:
        hrv_status = hrv_data["hrvSummary"].get("status", "UNKNOWN")
except Exception as e:
    print("获取 HRV 失败:", e)

# 4. 抓取昨天全天心率，按小时聚合 + 扫描飙升段
hourly_buckets = defaultdict(list)
anomalies = []
try:
    hr_data = client.get_heart_rates(yesterday)
    hr_values = hr_data.get("heartRateValues") or []

    HR_THRESHOLD = 110
    MIN_DURATION_MIN = 15
    in_spike = False
    spike_start_ts = None
    spike_hrs = []

    for item in hr_values:
        ts_ms, hr = item[0], item[1]
        if hr is None:
            continue
        dt = datetime.datetime.fromtimestamp(ts_ms / 1000)
        hourly_buckets[dt.hour].append(hr)

        if hr >= HR_THRESHOLD:
            if not in_spike:
                in_spike = True
                spike_start_ts = ts_ms
                spike_hrs = [hr]
            else:
                spike_hrs.append(hr)
        else:
            if in_spike:
                duration_min = (ts_ms - spike_start_ts) / 60000
                if duration_min >= MIN_DURATION_MIN:
                    start_str = datetime.datetime.fromtimestamp(spike_start_ts / 1000).strftime("%H:%M")
                    end_str = datetime.datetime.fromtimestamp(ts_ms / 1000).strftime("%H:%M")
                    anomalies.append({
                        "time_range": f"{start_str}-{end_str}",
                        "duration_min": round(duration_min),
                        "avg_hr": round(sum(spike_hrs) / len(spike_hrs)),
                        "max_hr": max(spike_hrs)
                    })
                in_spike = False
                spike_start_ts = None
                spike_hrs = []
except Exception as e:
    print("处理心率曲线失败:", e)

# 5. 写入 daily_vitals
vitals_payload = {
    "date": yesterday,
    "source": "garmin",
    "sleep_score": sleep_score,
    "hrv_status": hrv_status,
    "body_battery": body_battery,
    "resting_hr": resting_hr,
    "anomalies": anomalies
}
if existing_rows:
    row_id = existing_rows[0]["id"]
    requests.patch(f"{supabase_url}/rest/v1/daily_vitals?id=eq.{row_id}", json=vitals_payload, headers=headers).raise_for_status()
else:
    requests.post(f"{supabase_url}/rest/v1/daily_vitals", json=vitals_payload, headers=headers).raise_for_status()
print("daily_vitals 写入成功")

# 6. 写入 hourly_hr
hourly_rows = []
yesterday_hourly_summary = {}
for hour, hrs in sorted(hourly_buckets.items()):
    avg_hr = round(sum(hrs) / len(hrs))
    yesterday_hourly_summary[hour] = avg_hr
    hourly_rows.append({"date": yesterday, "hour": hour, "avg_hr": avg_hr, "max_hr": max(hrs)})

if hourly_rows:
    requests.post(f"{supabase_url}/rest/v1/hourly_hr?on_conflict=date,hour", json=hourly_rows, headers=upsert_headers)

# 如果还没出睡眠分数（说明可能还没睡醒或手表没同步完），先不生成 AI 报告，等下一小时巡检再跑
if sleep_score is None:
    print(f"{yesterday} 尚未同步到睡眠分数，暂不生成日报，等待下一小时巡检。")
    sys.exit(0)

# 7. 读取三段式闭环所需的全部上下文
start_30d = (today - datetime.timedelta(days=31)).isoformat()
vitals_hist_res = requests.get(
    f"{supabase_url}/rest/v1/daily_vitals?date=gte.{start_30d}&date=lt.{yesterday}&order=date.asc&select=date,sleep_score,body_battery,resting_hr,hrv_status,anomalies",
    headers=headers
)
vitals_history = vitals_hist_res.json() if vitals_hist_res.status_code == 200 else []
prev_day_vital = next((r for r in reversed(vitals_history) if r["date"] == day_before), None)

ctx_res = requests.get(
    f"{supabase_url}/rest/v1/daily_context?date=eq.{yesterday}",
    headers=headers
)
ctx_rows = ctx_res.json() if ctx_res.status_code == 200 else []
y_ctx = ctx_rows[0] if ctx_rows else {}
user_reply = (y_ctx.get("user_reply") or "").strip()
subjective_feel = (y_ctx.get("subjective_feel") or "").strip()

rt_res = requests.get(
    f"{supabase_url}/rest/v1/user_routine?order=updated_at.desc&limit=1",
    headers=headers
)
routine_rows = rt_res.json() if rt_res.status_code == 200 else []
routine = routine_rows[0] if routine_rows else {}

# 8. 判断 4 态数据状态并回写 daily_context
has_watch_data = sleep_score is not None or resting_hr is not None or body_battery is not None
has_user_input = bool(user_reply or subjective_feel)

if has_watch_data and has_user_input:
    source_status = "measured"
    inferred_note = None
elif has_watch_data and not has_user_input:
    source_status = "inferred_routine"
    win = routine.get("workout_window") or "常规时段"
    inferred_note = f"未手动记录，结合平时规律（{win}）与心率曲线推断。"
elif not has_watch_data and has_user_input:
    source_status = "manual_estimated"
    inferred_note = "未检测到完整手表数据，按你的记录估算负荷。"
else:
    source_status = "context_imputed"
    inferred_note = "未戴表且未记录，结合前后两天的恢复变化做双向推断。"

if not y_ctx or y_ctx.get("source_status") != source_status:
    requests.post(
        f"{supabase_url}/rest/v1/daily_context?on_conflict=date",
        json={
            "date": yesterday,
            "source_status": source_status,
            "subjective_feel": subjective_feel or None,
            "user_reply": user_reply or None,
            "inferred_note": inferred_note
        },
        headers=upsert_headers
    )

# 9. 对比过去 14 天每小时心率基线
start_14d = (today - datetime.timedelta(days=15)).isoformat()
hist_res = requests.get(
    f"{supabase_url}/rest/v1/hourly_hr?date=gte.{start_14d}&date=lt.{yesterday}&select=hour,avg_hr",
    headers=headers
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

# 10. 调用 Gemini 生成三段式闭环判断
prompt = f"""
你是用户的私人健康与训练搭档。用户是男，23岁，176cm/73kg，体脂约16%（目标慢降至13%）；训练以胸肩背+弹跳力量为主，每周2-3次篮球，有氧从爬坡向户外跑过渡；习惯不吃早餐、不算热量。

写作硬性要求：
- 禁止使用“手表看到的客观数据”“现实里发生的主观情景”“交叉验证”“置信度”等生硬的内部术语。
- 说话直白、自然、像熟悉他的朋友，不要客套，不要打鸡血，不要干巴巴地复述数字。
- 必须把【昨早底子】→【昨天发生的事】→【今早结果】串成一条完整的因果链。如果用户填了体感但和手表数据打架，直接点出原因。

【昨天 {yesterday} 的三段式素材】
1. 前一天底子（{day_before}）：{prev_day_vital if prev_day_vital else '新账号刚开始记录，暂无前一天数据'}
2. 昨天现实情况（状态：{source_status}）：
   - 体感：{subjective_feel or '未填'}
   - 随手记：{user_reply or '未记录'}
   - 平时规律：{routine if routine else '未设置'}
   - 心率飙升段：{anomalies if anomalies else '无明显飙升'}
   - 与过去14天同时段心率偏差：{deviations if deviations else '基线积累中或无明显偏差'}
3. 今早结算结果：睡眠 {sleep_score}、电量 {body_battery}、静息心率 {resting_hr}、HRV {hrv_status}

【过去最多30天历史记录】
{vitals_history if vitals_history else '刚开始积累'}

请输出一份清爽、耐看的判断（不要超过 450 字）：
1. **第一段（核心因果结论）**：直接用 2-3 句话把昨天从底子、事件到今早恢复串起来讲清楚。
2. **值得留意的点**：结合长周期趋势或心率细节，点出 1-2 个容易忽略的信号。
3. **今天怎么安排**：结合他的训练结构，直接给今天具体的强度和恢复建议。
"""

ai_client = genai.Client(api_key=gemini_api_key)
ai_response = ai_client.models.generate_content(
    model="gemini-4-hydrogen",
    contents=prompt,
)
report_text = ai_response.text

# 11. 存入 daily_reports
requests.post(
    f"{supabase_url}/rest/v1/daily_reports?on_conflict=date",
    json={"date": yesterday, "report_text": report_text},
    headers=upsert_headers
)
print("daily_reports 写入成功")
