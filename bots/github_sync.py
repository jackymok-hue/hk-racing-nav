import base64
import json
import requests


def load_state_from_github(
    token: str,
    repo: str,
    file_path: str = "data/raceday_state.json",
    branch: str = "main",
) -> dict:
    """透過 GitHub API 即時讀取最新賽日狀態（無 CDN 延遲快取）。"""
    api_url = f"https://api.github.com/repos/{repo}/contents/{file_path}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    resp = requests.get(api_url, headers=headers, params={"ref": branch}, timeout=15)
    resp.raise_for_status()
    content_b64 = resp.json()["content"]
    raw_str = base64.b64decode(content_b64).decode("utf-8")
    return json.loads(raw_str)


def save_state_to_github(
    token: str,
    repo: str,
    state: dict,
    commit_message: str = "Update raceday state from dashboard",
    file_path: str = "data/raceday_state.json",
    branch: str = "main",
) -> None:
    """將最新賽日資料永久寫回 GitHub Repo。"""
    api_url = f"https://api.github.com/repos/{repo}/contents/{file_path}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }

    get_resp = requests.get(api_url, headers=headers, params={"ref": branch}, timeout=15)
    sha = get_resp.json().get("sha") if get_resp.status_code == 200 else None

    content_str = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
    content_b64 = base64.b64encode(content_str.encode("utf-8")).decode("utf-8")

    payload = {
        "message": commit_message,
        "content": content_b64,
        "branch": branch,
    }
    if sha:
        payload["sha"] = sha

    put_resp = requests.put(api_url, headers=headers, json=payload, timeout=20)
    if put_resp.status_code not in (200, 201):
        raise RuntimeError(f"寫入 GitHub 失敗 ({put_resp.status_code})：{put_resp.text[:200]}")
