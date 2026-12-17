import os
import datetime
from collections import defaultdict
import requests
from garminconnect import Garmin
from google import genai

# 1. 读取密钥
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

print(f"正在登录 Garmin，全量抓取 {yesterday} 健康数据...")
client = Garmin(email, password)
client.login()

# 2. 抓取基础与全量健康数据
stats = client.get_stats(yesterday) or {}
sleep_data = client.get_sleep_data(yesterday) or {}

daily_sleep = sleep_data.get("dailySleepDTO") or {}
sleep_score = daily_sleep.get("sleepScores", {}).get("overall", {}).get("value")
resting_hr = stats.get("restingHeartRate")
body_battery = stats.get("bodyBatteryMostRecentValue") or stats.get("bodyBatteryHighestValue")

hrv_status = "UNKNOWN"
hrv_avg = None
try:
    hrv_data = client.get_hrv_data(yesterday) or {}
    if "hrvSummary" in hrv_data:
        hrv_status = hrv_data["hrvSummary"].get("status", "UNKNOWN")
        hrv_avg = hrv_data["hrvSummary"].get("lastNightAvg")
except Exception as e:
    print("获取 HRV 失败:", e)

# 组装全量健康指标抽屉 full_metrics
full_metrics = {
    "sleep": {
        "total_min": round((daily_sleep.get("sleepTimeSeconds") or 0) / 60),
        "deep_min": round((daily_sleep.get("deepSleepSeconds") or 0) / 60),
        "light_min": round((daily_sleep.get("lightSleepSeconds") or 0) / 60),
        "rem_min": round((daily_sleep.get("remSleepSeconds") or 0) / 60),
        "awake_min": round((daily_sleep.get("awakeSleepSeconds") or 0) / 60),
        "avg_respiration": daily_sleep.get("averageRespirationValue"),
        "avg_spo2": daily_sleep.get("averageSpO2Value"),
        "lowest_spo2": daily_sleep.get("lowestSpO2Value"),
        "sleep_quality": daily_sleep.get("sleepScores", {}).get("overall", {}).get("qualifierKey"),
    },
    "stress_and_battery": {
        "avg_stress": stats.get("averageStressLevel"),
        "max_stress": stats.get("maxStressLevel"),
        "rest_stress_min": round((stats.get("restStressDuration") or 0) / 60),
        "low_stress_min": round((stats.get("lowStressDuration") or 0) / 60),
        "med_stress_min": round((stats.get("mediumStressDuration") or 0) / 60),
        "high_stress_min": round((stats.get("highStressDuration") or 0) / 60),
        "bb_charged": stats.get("bodyBatteryChargedValue"),
        "bb_drained": stats.get("bodyBatteryDrainedValue"),
        "bb_highest": stats.get("bodyBatteryHighestValue"),
        "bb_lowest": stats.get("bodyBatteryLowestValue"),
    },
    "activity_load": {
        "steps": stats.get("totalSteps"),
        "distance_km": round((stats.get("totalDistanceMeters") or 0) / 1000, 2),
        "active_kcal": stats.get("activeKilocalories"),
        "moderate_intensity_min": stats.get("moderateIntensityMinutes"),
        "vigorous_intensity_min": stats.get("vigorousIntensityMinutes"),
        "floors_ascended": stats.get("floorsAscended"),
    },
    "heart_and_hrv": {
        "min_hr": stats.get("minHeartRate"),
        "max_hr": stats.get("maxHeartRate"),
        "resting_hr_7d_avg": stats.get("lastSevenDaysAvgRestingHeartRate"),
        "hrv_last_night_avg": hrv_avg,
        "hrv_status": hrv_status,
    }
}

# 3. 抓取昨天全天心率，按小时聚合 + 扫描飙升段
hourly_buckets = defaultdict(list)
anomalies = []
try:
    hr_data = client.get_heart_rates(yesterday) or {}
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

# 4. 写入 daily_vitals（含 full_metrics）
vitals_payload = {
    "date": yesterday,
    "source": "garmin",
    "sleep_score": sleep_score,
    "hrv_status": hrv_status,
    "body_battery": body_battery,
    "resting_hr": resting_hr,
    "anomalies": anomalies,
    "full_metrics": full_metrics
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
print("daily_vitals 全量数据写入成功")

# 5. 写入 hourly_hr
hourly_rows = []
yesterday_hourly_summary = {}
for hour, hrs in sorted(hourly_buckets.items()):
    avg_hr = round(sum(hrs) / len(hrs))
    yesterday_hourly_summary[hour] = avg_hr
    hourly_rows.append({"date": yesterday, "hour": hour, "avg_hr": avg_hr, "max_hr": max(hrs)})

if hourly_rows:
    upsert_headers = {**headers, "Prefer": "resolution=merge-duplicates,return=minimal"}
    requests.post(f"{supabase_url}/rest/v1/hourly_hr?on_conflict=date,hour", json=hourly_rows, headers=upsert_headers)

# 6. 拉取 30 天历史 + 14 天心率基线 + 用户自己输入的记忆/上下文
start_30d = (today - datetime.timedelta(days=31)).isoformat()
vitals_hist_res = requests.get(
    f"{supabase_url}/rest/v1/daily_vitals?date=gte.{start_30d}&date=lt.{yesterday}&order=date.asc&select=date,sleep_score,body_battery,resting_hr,hrv_status,anomalies,full_metrics",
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
            deviations.append(f"{hour:02d}:00 常规 {baseline_avg} bpm，昨天 {y_hr} bpm（{'高' if diff > 0 else '低'} {abs(diff)}）")

mem_res = requests.get(
    f"{supabase_url}/rest/v1/ai_memories?active=eq.true&order=created_at.desc&limit=30&select=memory_type,time_pattern,description,date",
    headers=headers
)
memories = mem_res.json() if mem_res.status_code == 200 else []

# 7. 调用 Gemini 4 Hydrogen：把全量客观数据 + 用户主观生活上下文彻底揉在一起
prompt = f"""
你是一位懂运动生理学、说话直接且洞察力极强的 AI 私人医生。
用户背景：古，男，23岁，176cm/73kg，体脂约16%（长期低压力慢降至13%）；胸肩背+弹跳力量为主，每周2-3次篮球，有氧从爬坡向户外跑过渡；不吃早餐、不算热量。

核心任务：把【Garmin 全量客观生理数据】和【用户自己记录的真实生活上下文/惯例】结合起来交叉推理。绝不干巴巴报数字，绝不敷衍。

【昨天 {yesterday} 全量客观数据】
- 综合概览：睡眠分数 {sleep_score} | 身体电量剩余 {body_battery} | 静息心率 {resting_hr} | HRV {hrv_status}
- 全量细项：{full_metrics}
- 心率飙升段（>=110bpm 持续>=15分钟）：{anomalies if anomalies else '无明显飙升段'}
- 对比过去14天每小时心率偏差：{deviations if deviations else '样本积累中或无显著偏差'}

【用户自己输入的生活情境、习惯与临时例外（非常重要，必须结合分析）】
{memories if memories else '用户暂未记录补充情境'}

【过去最多 30 天历史数据】
{vitals_history if vitals_history else '暂无足够历史'}

请按以下 4 个清晰模块输出深度私人医生报告（语气直接、专业、有温度但不打鸡血）：
1. **核心诊断（客观数据 × 你的生活情境）**：把你昨天的睡眠结构（深睡/REM/呼吸/血氧）、压力分布、身体电量充放电和心率曲线，直接对应到你记录的生活事件或训练上——解释为什么身体会呈现出今天的数字。
2. **长周期趋势观察**：放进最近几天/几周的曲线里看，静息心率（对比7日均值）、恢复效率和压力负荷有没有隐性累积疲劳或好转迹象？
3. **Garmin App 不会告诉你的细节**：从细项里挖出 1-2 个容易被忽略的信号（比如充放电失衡、夜间高压力或浅睡偏多、呼吸频率变化、活动强度与恢复是否匹配）。
4. **今日行动处方（训练 + 日常恢复）**：结合他的胸肩背/弹跳/篮球/有氧节奏和慢降体脂目标，直接给出今天练什么强度、怎么控制日常压力与晚间恢复。
"""

ai_client = genai.Client(api_key=gemini_api_key)
ai_response = ai_client.models.generate_content(
    model="gemini-4-hydrogen",
    contents=prompt,
)
report_text = ai_response.text

# 8. 写入 daily_reports
report_payload = {"date": yesterday, "report_text": report_text}
upsert_headers = {**headers, "Prefer": "resolution=merge-duplicates,return=minimal"}
rep_res = requests.post(
    f"{supabase_url}/rest/v1/daily_reports?on_conflict=date",
    json=report_payload,
    headers=upsert_headers
)
print("daily_reports 写入状态码:", rep_res.status_code)
