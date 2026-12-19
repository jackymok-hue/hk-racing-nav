import os
import requests

def send_push(title: str, message: str, priority: int = 4):
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    dashboard_url = os.environ.get("DASHBOARD_URL", "").strip()

    if not topic:
        print("未設定 NTFY_TOPIC，跳過手機推送。")
        return

    # 使用 JSON 格式發送，避免中文標題出現編碼錯誤
    payload = {
        "topic": topic,
        "title": title,
        "message": message,
        "priority": priority,  # 3=一般, 4=高, 5=緊急
        "tags": ["horse_racing"],
    }
    if dashboard_url:
        payload["click"] = dashboard_url

    resp = requests.post("https://ntfy.sh", json=payload, timeout=15)
    resp.raise_for_status()
    print(f"已發送手機通知：{title}")
