import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import requests
from notify import send_push

STATE_PATH = Path("data/raceday_state.json")
HKO_URL = "https://data.weather.gov.hk/weatherAPI/opendata/weather.php?dataType=rhrread&lang=tc"
HKT = timezone(timedelta(hours=8))

def get_target_district(venue: str) -> str:
    if "快活谷" in venue or "HV" in venue.upper() or "跑馬地" in venue:
        return "灣仔"
    return "沙田"

def fetch_hko_rainfall(district: str) -> float:
    resp = requests.get(HKO_URL, timeout=15)
    resp.raise_for_status()
    data = resp.json()

    for item in data.get("rainfall", {}).get("data", []):
        if item.get("place") == district:
            return float(item.get("max", 0.0))
    return 0.0

def main():
    state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    venue = state.get("venue", "沙田 (ST)")
    district = get_target_district(venue)

    prev_rain = float(state.get("weather", {}).get("rainfall_1h_mm", 0.0))
    prev_alert = bool(state.get("weather", {}).get("rain_alert", False))

    rainfall_mm = fetch_hko_rainfall(district)
    rain_alert = rainfall_mm > 0.0
    now_str = datetime.now(HKT).strftime("%Y-%m-%d %H:%M HKT")

    state["last_updated"] = now_str
    state["weather"]["district"] = district
    state["weather"]["rainfall_1h_mm"] = rainfall_mm
    state["weather"]["rain_alert"] = rain_alert

    if rainfall_mm >= 10.0:
        state["weather"]["going"] = "大雨，留意場地轉軟／濕滑"
    elif rainfall_mm > 0.0:
        state["weather"]["going"] = "有雨，留意最新掛牌變化"

    STATE_PATH.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"[{now_str}] {district} 過去 1 小時雨量：{rainfall_mm} mm")

    force_push = os.environ.get("FORCE_PUSH", "false").lower() == "true"
    rain_started = rain_alert and not prev_alert
    rain_heavier = rainfall_mm >= prev_rain + 5.0

    if rain_started or rain_heavier:
        send_push(
            title=f"🌧️ {district}錄得降雨 ({rainfall_mm}mm)",
            message=f"{venue}場地可能有變，點擊打開賽馬導航查看形勢。",
            priority=4,
        )
    elif force_push:
        status = f"有雨 ({rainfall_mm}mm)" if rain_alert else "無雨 (0mm)"
        send_push(
            title="🏇 賽馬天氣監察連線成功",
            message=f"{district}實時雨量：{status}｜更新：{now_str}",
            priority=3,
        )

if __name__ == "__main__":
    main()
