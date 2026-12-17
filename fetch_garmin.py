import os
import datetime
import requests
from garminconnect import Garmin

# 1. 从 GitHub Secrets 保险箱里取钥匙
email = os.environ["GARMIN_EMAIL"]
password = os.environ["GARMIN_PASSWORD"]
supabase_url = os.environ["SUPABASE_URL"].rstrip("/")
supabase_key = os.environ["SUPABASE_KEY"]

# 2. 登录 Garmin 国际区并抓昨天的数据
today = datetime.date.today()
yesterday = (today - datetime.timedelta(days=1)).isoformat()

print(f"正在登录 Garmin，准备抓取 {yesterday} 的数据...")
client = Garmin(email, password)
client.login()

# 抓取基础生理数据（睡眠、静息心率、身体电量）
stats = client.get_stats(yesterday)
sleep_data = client.get_sleep_data(yesterday)

sleep_score = None
if sleep_data and "dailySleepDTO" in sleep_data:
    sleep_score = sleep_data["dailySleepDTO"].get("sleepScores", {}).get("overall", {}).get("value")

resting_hr = stats.get("restingHeartRate")
body_battery = stats.get("bodyBatteryMostRecentValue") or stats.get("bodyBatteryHighestValue")

# 3. 打包成我们定的“通用插座”格式
payload = {
    "date": yesterday,
    "source": "garmin",
    "sleep_score": sleep_score,
    "hrv_status": "PENDING", # 1.0 先占位，跑通后再接 HRV 细项
    "body_battery": body_battery,
    "resting_hr": resting_hr,
    "anomalies": []
}

print("抓到的数据：", payload)

# 4. 塞进 Supabase 的 daily_vitals 表
headers = {
    "apikey": supabase_key,
    "Authorization": f"Bearer {supabase_key}",
    "Content-Type": "application/json",
    "Prefer": "return=representation"
}

res = requests.post(
    f"{supabase_url}/rest/v1/daily_vitals",
    json=payload,
    headers=headers
)

print("Supabase 返回状态码：", res.status_code)
print("Supabase 返回内容：", res.text)
res.raise_for_status()
