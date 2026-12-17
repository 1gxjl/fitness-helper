import os
import datetime
from collections import defaultdict
import requests
from garminconnect import Garmin
from google import genai

# 1. 从 GitHub Secrets 取钥匙
email = os.environ["GARMIN_EMAIL"]
password = os.environ["GARMIN_PASSWORD"]
supabase_url = os.environ["SUPABASE_URL"].rstrip("/")
supabase_key = os.environ["SUPABASE_KEY"]
gemini_api_key = os.environ["GEMINI_API_KEY"]

today = datetime.date.today()
yesterday = (today - datetime.timedelta(days=1)).isoformat()

headers = {
    "apikey": supabase_key,
    "Authorization": f"Bearer {supabase_key}",
    "Content-Type": "application/json",
    "Prefer": "return=representation"
}

print(f"正在登录 Garmin，准备抓取 {yesterday} 的完整数据...")
client = Garmin(email, password)
client.login()

# 2. 抓取基础生理数据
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
    print("获取 HRV 失败（不影响其他数据）:", e)

# 3. 抓取昨天全天心率，按小时聚合 + 扫描飙升段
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

# 4. 写入 daily_vitals（按 date 查重更新）
vitals_payload = {
    "date": yesterday,
    "source": "garmin",
    "sleep_score": sleep_score,
    "hrv_status": hrv_status,
    "body_battery": body_battery,
    "resting_hr": resting_hr,
    "anomalies": anomalies
}

check_res = requests.get(
    f"{supabase_url}/rest/v1/daily_vitals?date=eq.{yesterday}&source=eq.garmin",
    headers=headers
)
if check_res.status_code == 200 and len(check_res.json()) > 0:
    row_id = check_res.json()[0]["id"]
    res = requests.patch(f"{supabase_url}/rest/v1/daily_vitals?id=eq.{row_id}", json=vitals_payload, headers=headers)
else:
    res = requests.post(f"{supabase_url}/rest/v1/daily_vitals", json=vitals_payload, headers=headers)
res.raise_for_status()
print("daily_vitals 写入成功")

# 5. 写入 hourly_hr（24 小时心率分布，upsert 防重复）
hourly_rows = []
yesterday_hourly_summary = {}
for hour, hrs in sorted(hourly_buckets.items()):
    avg_hr = round(sum(hrs) / len(hrs))
    max_hr = max(hrs)
    yesterday_hourly_summary[hour] = avg_hr
    hourly_rows.append({
        "date": yesterday,
        "hour": hour,
        "avg_hr": avg_hr,
        "max_hr": max(hrs)
    })

if hourly_rows:
    upsert_headers = {**headers, "Prefer": "resolution=merge-duplicates,return=minimal"}
    hr_res = requests.post(
        f"{supabase_url}/rest/v1/hourly_hr?on_conflict=date,hour",
        json=hourly_rows,
        headers=upsert_headers
    )
    print("hourly_hr 写入状态码:", hr_res.status_code)

# 6. 拉取过去 30 天生理趋势 + 过去 14 天心率基线 + AI 记忆
start_30d = (today - datetime.timedelta(days=31)).isoformat()
vitals_hist_res = requests.get(
    f"{supabase_url}/rest/v1/daily_vitals?date=gte.{start_30d}&date=lt.{yesterday}&order=date.asc&select=date,sleep_score,body_battery,resting_hr,hrv_status,anomalies",
    headers=headers
)
vitals_history = vitals_hist_res.json() if vitals_hist_res.status_code == 200 else []

start_14d = (today - datetime.timedelta(days=15)).isoformat()
hist_res = requests.get(
    f"{supabase_url}/rest/v1/hourly_hr?date=gte.{start_14d}&date=lt.{yesterday}&select=hour,avg_hr",
    headers=headers
)
hist_rows = hist_res.json() if hist_res.status_code == 200 else []

hour_hist_map = defaultdict(list)
for r in hist_rows:
    if r.get("avg_hr") is not None:
        hour_hist_map[r["hour"]].append(r["avg_hr"])

deviations = []
for hour, y_hr in yesterday_hourly_summary.items():
    past_vals = hour_hist_map.get(hour, [])
    if len(past_vals) >= 3:
        baseline_avg = round(sum(past_vals) / len(past_vals))
        diff = y_hr - baseline_avg
        if abs(diff) >= 12:
            deviations.append(f"{hour:02d}:00 常规均值 {baseline_avg} bpm，昨天 {y_hr} bpm（{'高' if diff > 0 else '低'} {abs(diff)}）")

mem_res = requests.get(
    f"{supabase_url}/rest/v1/ai_memories?active=eq.true&select=memory_type,time_pattern,description,date",
    headers=headers
)
memories = mem_res.json() if mem_res.status_code == 200 else []

# 7. 调用 Gemini 4 Hydrogen 生成长周期深度健康与训练报告
prompt = f"""
你是一位懂运动生理学、说话直接且有洞察力的 AI 私人医生。
用户背景：男，23岁，176cm/73kg，体脂约16%（长期低压力慢降至13%）；训练以胸肩背+弹跳力量为主，每周2-3次篮球，有氧从爬坡向户外跑过渡；习惯不吃早餐、不算热量。

严禁输出敷衍的极简结论，也严禁干巴巴地复述手表数字。你的核心价值在于“结合过去的长周期历史趋势，看透今天单日数据背后的真实状态”——即使昨天没有明显的单日异常，也要从连续几天的走向、累积疲劳、或作息惯例的变化里挖掘出有价值的观察。

【昨天 {yesterday} 数据】
- 睡眠分数：{sleep_score}
- 身体电量：{body_battery}
- 静息心率：{resting_hr}
- HRV 状态：{hrv_status}（若为 UNKNOWN 代表新迁国际区基线建立中，不用提醒用户）
- 心率飙升段（>=110bpm 持续>=15分钟）：{anomalies if anomalies else '无明显飙升段'}
- 对比过去14天每小时心率的规律偏差：{deviations if deviations else '历史样本积累中或无明显偏差'}

【过去最多 30 天的历史生理数据（按时间正序）】
{vitals_history if vitals_history else '刚开始积累，目前暂无足够历史天数'}

【已记住的用户惯例/例外】
{memories if memories else '暂无'}

请按以下 3 个部分写一份详实、耐看、有建设性的每日私人医生报告（语气像熟悉他身体的朋友兼教练，不要客套，不要打鸡血）：
1. **长周期视角下的今日状态**：把昨天放进过去几周/几天的曲线里看，分析睡眠、静息心率和身体电量的连贯变化（有没有隐性疲劳积累、恢复趋势是在变好还是滑坡，以及心率曲线反映出的作息节奏特征）。
2. **值得留意的细节与归因**：结合心率飙升段或与过去 14 天的时段偏差（若无偏差，就剖析“平稳本身”在近期趋势里意味着什么），点出 1-2 个 Garmin App 不会告诉他的观察或需要他自己留心的地方。
3. **今天的行动建议（训练 + 日常恢复）**：结合他的训练结构（胸肩背/弹跳/篮球/有氧）和体脂目标，给出今天具体的强度建议与日常恢复重点。
"""

ai_client = genai.Client(api_key=gemini_api_key)
ai_response = ai_client.models.generate_content(
    model="gemini-4-hydrogen",
    contents=prompt,
)
report_text = ai_response.text

print("\n========== AI 私人医生深度日报 ==========")
print(report_text)
print("=========================================\n")

# 8. 存入 daily_reports 表（upsert 按 date 覆盖）
report_payload = {
    "date": yesterday,
    "report_text": report_text
}
upsert_headers = {**headers, "Prefer": "resolution=merge-duplicates,return=minimal"}
rep_res = requests.post(
    f"{supabase_url}/rest/v1/daily_reports?on_conflict=date",
    json=report_payload,
    headers=upsert_headers
)
print("daily_reports 写入状态码:", rep_res.status_code)
