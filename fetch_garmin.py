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
day_before = (today - datetime.timedelta(days=2)).isoformat()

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

# 3. 抓取昨天全天心率：按小时聚合 + 扫描飙升段 + 扫描佩戴空白断档
hourly_buckets = defaultdict(list)
anomalies = []
gaps = []
try:
    hr_data = client.get_heart_rates(yesterday)
    hr_values = hr_data.get("heartRateValues") or []

    HR_THRESHOLD = 110
    MIN_DURATION_MIN = 15
    GAP_MIN_MINUTES = 60

    in_spike = False
    spike_start_ts = None
    spike_hrs = []
    last_valid_ts = None

    for item in hr_values:
        ts_ms, hr = item[0], item[1]
        if hr is None:
            continue
        dt = datetime.datetime.fromtimestamp(ts_ms / 1000)
        hourly_buckets[dt.hour].append(hr)

        # 检测白天清醒时段的佩戴断档（超过60分钟无心率）
        if last_valid_ts is not None:
            gap_min = (ts_ms - last_valid_ts) / 60000
            if gap_min >= GAP_MIN_MINUTES and 7 <= dt.hour <= 23:
                g_start = datetime.datetime.fromtimestamp(last_valid_ts / 1000).strftime("%H:%M")
                g_end = dt.strftime("%H:%M")
                gaps.append({"time_range": f"{g_start}-{g_end}", "duration_min": round(gap_min)})
        last_valid_ts = ts_ms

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

# 5. 写入 hourly_hr（24 小时心率分布）
hourly_rows = []
yesterday_hourly_summary = {}
for hour, hrs in sorted(hourly_buckets.items()):
    avg_hr = round(sum(hrs) / len(hrs))
    max_hr = max(hrs)
    yesterday_hourly_summary[hour] = avg_hr
    hourly_rows.append({"date": yesterday, "hour": hour, "avg_hr": avg_hr, "max_hr": max_hr})

if hourly_rows:
    upsert_headers = {**headers, "Prefer": "resolution=merge-duplicates,return=minimal"}
    requests.post(f"{supabase_url}/rest/v1/hourly_hr?on_conflict=date,hour", json=hourly_rows, headers=upsert_headers)

# 6. 读取用户极简冷启动规律（user_routine）+ 历史趋势 + 当日/近期情境（daily_context）
rt_res = requests.get(f"{supabase_url}/rest/v1/user_routine?order=updated_at.desc&limit=1", headers=headers)
routine = rt_res.json()[0] if (rt_res.status_code == 200 and rt_res.json()) else {}

start_30d = (today - datetime.timedelta(days=31)).isoformat()
vitals_hist_res = requests.get(
    f"{supabase_url}/rest/v1/daily_vitals?date=gte.{start_30d}&order=date.asc&select=date,sleep_score,body_battery,resting_hr,hrv_status,anomalies",
    headers=headers
)
vitals_history = vitals_hist_res.json() if vitals_hist_res.status_code == 200 else []

ctx_res = requests.get(f"{supabase_url}/rest/v1/daily_context?order=date.desc&limit=14", headers=headers)
context_history = ctx_res.json() if ctx_res.status_code == 200 else []
context_map = {c["date"]: c for c in context_history}

# 7. 处理 4 态逻辑（含第 4 种：前后夹击双向推断）
upsert_headers = {**headers, "Prefer": "resolution=merge-duplicates,return=minimal"}
y_ctx = context_map.get(yesterday, {})

# 生成朋友式主动搭话问题（如果用户还没回）
prompt_question = None
if sleep_score is None and not hourly_rows:
    prompt_question = f"昨天（{yesterday}）没抓到手表数据，是忘戴表打球了，还是放着充电休息了？"
elif gaps:
    prompt_question = f"昨天 {gaps[0]['time_range']} 有段心率空白（约 {gaps[0]['duration_min']} 分钟），是不是摘表打球或充电去了？"
elif anomalies:
    prompt_question = f"昨天 {anomalies[0]['time_range']} 心率飙到 {anomalies[0]['avg_hr']} 左右，这是去练胸肩背、打球，还是别的什么事？"
elif sleep_score is not None:
    prompt_question = f"昨天手表给了睡眠 {sleep_score} 分，你自己感觉咋样？是睡了个美觉，还是确实有点累？"

if not y_ctx.get("user_reply"):
    y_status = "inferred_routine" if sleep_score is not None else "context_imputed"
    inferred_note = None
    if sleep_score is None and not hourly_rows:
        inferred_note = "昨日无手表数据，暂待结合前日与今日恢复指标进行双向推断。"
    requests.post(
        f"{supabase_url}/rest/v1/daily_context?on_conflict=date",
        json={
            "date": yesterday,
            "source_status": y_status,
            "prompt_question": prompt_question,
            "inferred_note": inferred_note
        },
        headers=upsert_headers
    )

# 双向推断补全：如果“前天”是缺失且用户没回的，用大前天和昨天的数据把它“夹”出来
vitals_map = {v["date"]: v for v in vitals_history}
db_vital = vitals_map.get(day_before)
db_ctx = context_map.get(day_before, {})
if db_vital and db_vital.get("sleep_score") is None and not db_ctx.get("user_reply"):
    day_before_2 = (today - datetime.timedelta(days=3)).isoformat()
    prev_v = vitals_map.get(day_before_2) or {}
    curr_v = vitals_map.get(yesterday) or {}
    note = f"前天（{day_before}）未戴表且未记录，对比大前天（静息心率 {prev_v.get('resting_hr')}）与昨天（静息心率 {curr_v.get('resting_hr')}、身体电量 {curr_v.get('body_battery')}）做双向推断："
    if prev_v.get("resting_hr") and curr_v.get("resting_hr") and (curr_v["resting_hr"] - prev_v["resting_hr"] >= 3):
        note += "次日静息心率明显抬高，推测前天大概率有高强度消耗或晚睡，已标记为隐性负荷日。"
    else:
        note += "前后恢复指标平稳，推测前天为常规作息或低中强度活动日。"
    requests.post(
        f"{supabase_url}/rest/v1/daily_context?on_conflict=date",
        json={
            "date": day_before,
            "source_status": "context_imputed",
            "inferred_note": note
        },
        headers=upsert_headers
    )

# 8. 调用 Gemini 4 Hydrogen 生成「生理 × 生活碰撞」深度报告
prompt = f"""
你是一位懂运动生理学、说话直接像朋友一样的 AI 私人医生。
用户背景：男，23岁，176cm/73kg，体脂约16%（长期慢降至13%）；训练以胸肩背+弹跳力量为主，每周2-3次篮球，有氧从爬坡向户外跑过渡；不吃早餐、不算热量。

【冷启动大概规律（user_routine）】
{routine if routine else '暂未设置'}

【昨天 {yesterday} 客观数据】
- 睡眠分数：{sleep_score}
- 身体电量：{body_battery}
- 静息心率：{resting_hr}
- HRV 状态：{hrv_status}
- 心率飙升段：{anomalies if anomalies else '无'}
- 佩戴空白断档：{gaps if gaps else '无'}

【用户现实回复与主观体感（daily_context）】
{y_ctx if y_ctx else '暂未补充'}

【过去最多 30 天的历史生理数据】
{vitals_history if vitals_history else '暂无'}

【近期现实情境记录（含估算/双向推断标记）】
{context_history if context_history else '暂无'}

请严格遵守以下原则写作（禁止干巴巴复述手表数字）：
1. 把「客观生理数据」与「真实生活情境/主观体感」交叉碰撞，降低单一视角的偏差。
2. 如果用户有回复主观体感且与客观数据打架（比如睡眠分低但感觉睡得不错），直接解释可能的原因；如果当天缺数据但有用户补录，按估算负荷处理并提示偏差边界。
3. 直接给出今天最值得留意的 1-2 个碰撞结论 + 具体的训练与日常恢复建议。
"""

ai_client = genai.Client(api_key=gemini_api_key)
ai_response = ai_client.models.generate_content(
    model="gemini-4-hydrogen",
    contents=prompt,
)
report_text = ai_response.text

requests.post(
    f"{supabase_url}/rest/v1/daily_reports?on_conflict=date",
    json={"date": yesterday, "report_text": report_text},
    headers=upsert_headers
)
print("daily_reports 写入完成")
