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
        "max_hr": max_hr
    })

if hourly_rows:
    upsert_headers = {**headers, "Prefer": "resolution=merge-duplicates,return=minimal"}
    hr_res = requests.post(
        f"{supabase_url}/rest/v1/hourly_hr?on_conflict=date,hour",
        json=hourly_rows,
        headers=upsert_headers
    )
    print("hourly_hr 写入状态码:", hr_res.status_code)

# 6. 拉取过去 14 天心率基线 + AI 记忆，找规律偏差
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
    if len(past_vals) >= 3:  # 至少攒够 3 天才开始算规律偏差
        baseline_avg = round(sum(past_vals) / len(past_vals))
        diff = y_hr - baseline_avg
        if abs(diff) >= 15:  # 偏差超过 15 bpm 视为打破常规
            deviations.append(f"{hour:02d}:00 常规均值 {baseline_avg} bpm，昨天 {y_hr} bpm（{'高' if diff > 0 else '低'} {abs(diff)}）")

mem_res = requests.get(
    f"{supabase_url}/rest/v1/ai_memories?active=eq.true&select=memory_type,time_pattern,description,date",
    headers=headers
)
memories = mem_res.json() if mem_res.status_code == 200 else []

# 7. 调用 Gemini AI 大脑生成每日建议与主动追问
prompt = f"""
你是用户的 AI 私人医生与健身小助手。核心原则：零废话、只给结论和可执行建议、不要重复堆砌用户自己能看到的手表数字。

【昨天 {yesterday} 客观数据】
- 睡眠分数：{sleep_score}
- 身体电量：{body_battery}
- 静息心率：{resting_hr}
- HRV 状态：{hrv_status}（若为 UNKNOWN 代表新账号基线建立中，不用提醒用户）
- 心率飙升段（>=110bpm 持续>=15分钟）：{anomalies if anomalies else '无'}
- 对比过去14天每小时心率的规律偏差：{deviations if deviations else '基线积累中或无明显偏差'}

【已记住的用户惯例/例外】
{memories if memories else '暂无历史记忆'}

请输出两段极其简短的内容（总字数不超过 120 字）：
1. 【今日建议】：结合数据直接给出今天该练什么/该怎么休整的结论。
2. 【主动追问】：如果有心率飙升段或规律偏差，问一句具体发生了什么（比如“昨天 X 点心率比平时高/低，是不是临时换了安排？”）；如果一切平稳，就写“今日无需追问”。
"""

ai_client = genai.Client(api_key=gemini_api_key)
ai_response = ai_client.models.generate_content(
    model="gemini-2.5-flash",
    contents=prompt,
)
print("\n========== AI 私人医生今日输出 ==========")
print(ai_response.text)
print("=========================================\n")
