import os
import datetime
import requests
from garminconnect import Garmin

# 1. 从 GitHub Secrets 取钥匙
email = os.environ["GARMIN_EMAIL"]
password = os.environ["GARMIN_PASSWORD"]
supabase_url = os.environ["SUPABASE_URL"].rstrip("/")
supabase_key = os.environ["SUPABASE_KEY"]

today = datetime.date.today()
yesterday = (today - datetime.timedelta(days=1)).isoformat()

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

# 3. 抓取真实 HRV 状态
hrv_status = "UNKNOWN"
try:
    hrv_data = client.get_hrv_data(yesterday)
    if hrv_data and "hrvSummary" in hrv_data:
        hrv_status = hrv_data["hrvSummary"].get("status", "UNKNOWN")
except Exception as e:
    print("获取 HRV 失败（不影响其他数据）:", e)

# 4. 扫描昨天“心率异常飙升段”
anomalies = []
try:
    hr_data = client.get_heart_rates(yesterday)
    hr_values = hr_data.get("heartRateValues") or []
    # 阈值：心率 > 110 且持续 >= 15 分钟
    HR_THRESHOLD = 110
    MIN_DURATION_MIN = 15

    # 佳明返回的是 [毫秒时间戳, 心率值]
    in_spike = False
    spike_start_ts = None
    spike_hrs = []

    for item in hr_values:
        ts_ms, hr = item[0], item[1]
        if hr is None:
            continue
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
                    avg_hr = round(sum(spike_hrs) / len(spike_hrs))
                    anomalies.append({
                        "time_range": f"{start_str}-{end_str}",
                        "duration_min": round(duration_min),
                        "avg_hr": avg_hr,
                        "max_hr": max(spike_hrs)
                    })
                in_spike = False
                spike_start_ts = None
                spike_hrs = []
except Exception as e:
    print("扫描心率异常段失败:", e)

# 5. 打包成“通用插座”格式
payload = {
    "date": yesterday,
    "source": "garmin",
    "sleep_score": sleep_score,
    "hrv_status": hrv_status,
    "body_battery": body_battery,
    "resting_hr": resting_hr,
    "anomalies": anomalies
}

print("升级版抓到的数据：", payload)

# 6. 写入 Supabase（先按 date 查重更新，避免同一天重复插多行）
headers = {
    "apikey": supabase_key,
    "Authorization": f"Bearer {supabase_key}",
    "Content-Type": "application/json",
    "Prefer": "return=representation"
}

check_res = requests.get(
    f"{supabase_url}/rest/v1/daily_vitals?date=eq.{yesterday}&source=eq.garmin",
    headers=headers
)

if check_res.status_code == 200 and len(check_res.json()) > 0:
    row_id = check_res.json()[0]["id"]
    res = requests.patch(
        f"{supabase_url}/rest/v1/daily_vitals?id=eq.{row_id}",
        json=payload,
        headers=headers
    )
    print(f"已更新现有记录 id={row_id}")
else:
    res = requests.post(
        f"{supabase_url}/rest/v1/daily_vitals",
        json=payload,
        headers=headers
    )
    print("已新增记录")

print("Supabase 返回状态码：", res.status_code)
print("Supabase 返回内容：", res.text)
res.raise_for_status()
