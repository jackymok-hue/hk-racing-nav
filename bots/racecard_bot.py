import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup
from openai import OpenAI

from notify import send_push

STATE_PATH = Path("data/raceday_state.json")
HKJC_RACECARD_URL = "https://racing.hkjc.com/racing/information/Chinese/Racing/Racecard.aspx"
HKT = timezone(timedelta(hours=8))

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-HK,zh;q=0.9,en;q=0.8",
}

FLEXI_MAP = {
    "獨贏 / 位置": "每注最低 $10",
    "連贏 (Q)": "每注最低 $10",
    "位置Q (QP)": "每注最低 $10（頭三名任中兩隻即派彩）",
    "二重彩": "正常 $10；滿 $100 可靈活玩低至 $1",
    "單T": "正常 $10；滿 $100 可靈活玩低至 $1",
    "三重彩": "正常 $10；滿 $100 可靈活玩低至 $1",
    "四連環": "正常 $10；滿 $100 可靈活玩低至 $1",
    "四重彩": "正常 $10；滿 $24 即可靈活玩低至 $1",
}


def fetch_race_html(race_no: int) -> str:
    resp = requests.get(
        HKJC_RACECARD_URL,
        params={"RaceNo": race_no},
        headers=HEADERS,
        timeout=20,
    )
    resp.raise_for_status()
    resp.encoding = "utf-8"
    return resp.text


def parse_hkjc_race_page(html: str, race_no: int) -> dict | None:
    """從香港賽馬會中文排位表 HTML 擷取真實馬號、馬名、檔位、負磅、騎練同近績。"""
    soup = BeautifulSoup(html, "html.parser")
    full_text = soup.get_text("\n", strip=True)

    # 1. 擷取賽日、馬場、跑道移欄
    date_match = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", full_text)
    race_date = (
        f"{date_match.group(1)}-{int(date_match.group(2)):02d}-{int(date_match.group(3)):02d}"
        if date_match
        else datetime.now(HKT).strftime("%Y-%m-%d")
    )

    if "跑馬地" in full_text:
        venue = "快活谷 (HV)"
    else:
        venue = "沙田 (ST)"

    course_match = re.search(r'草地\s*["「]?([A-Z](?:\+\d)?)["」]?\s*賽道', full_text)
    if course_match:
        course = f"草地 {course_match.group(1)} 跑道"
    elif "全天候跑道" in full_text:
        course = "全天候泥地跑道"
    else:
        course = "草地跑道"

    # 2. 擷取場次標題（班次及路程）
    cls_match = re.search(r"(第[一二三四五]班|新馬賽|香港[一二三]級賽|國際[一二三]級賽|四歲馬經典賽事)", full_text)
    dist_match = re.search(r"(\d{4}米)", full_text)
    race_cls = cls_match.group(1) if cls_match else ""
    race_dist = dist_match.group(1) if dist_match else ""
    surface = "泥地" if "全天候跑道" in full_text else "草地"
    title_parts = [p for p in [race_cls, race_dist, surface] if p]
    race_title = f"第{race_no}場｜{' '.join(title_parts)}" if title_parts else f"第{race_no}場"

    # 3. 動態定位馬會排位表欄位（避免因網站加減欄位而讀錯位）
    target_table = None
    col_map: dict[str, int] = {}

    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        for row in rows[:3]:
            cells = [c.get_text(" ", strip=True) for c in row.find_all(["th", "td"])]
            joined = " ".join(cells)
            if "馬匹編號" in joined and "馬名" in joined:
                target_table = table
                for idx, txt in enumerate(cells):
                    if "馬匹編號" in txt:
                        col_map["no"] = idx
                    elif txt == "馬名" or "馬名" in txt:
                        col_map["name"] = idx
                    elif "近績" in txt:
                        col_map["form"] = idx
                    elif "負磅" in txt:
                        col_map["weight"] = idx
                    elif "騎師" in txt:
                        col_map["jockey"] = idx
                    elif "檔位" in txt:
                        col_map["draw"] = idx
                    elif "練馬師" in txt:
                        col_map["trainer"] = idx
                    elif "評分" in txt and "+/-" not in txt and "rating" not in col_map:
                        col_map["rating"] = idx
                break
        if target_table:
            break

    if not target_table or "no" not in col_map or "name" not in col_map:
        return None

    runners: dict[str, str] = {}
    runner_lines: list[str] = []

    for row in target_table.find_all("tr"):
        cells = [c.get_text(" ", strip=True) for c in row.find_all("td")]
        if len(cells) <= max(col_map["no"], col_map["name"]):
            continue

        no_str = cells[col_map["no"]].strip()
        if not no_str.isdigit():
            continue
        no_int = int(no_str)
        if not (1 <= no_int <= 14):
            continue

        raw_name = cells[col_map["name"]].strip()
        # 跳過已退出馬匹，並抽出乾淨中文馬名
        if "退出" in raw_name:
            continue
        clean_name = re.sub(r"\s+", "", raw_name)
        if not clean_name:
            continue

        runners[str(no_int)] = clean_name

        def pick_col(key: str) -> str:
            idx = col_map.get(key)
            return cells[idx].strip() if idx is not None and idx < len(cells) else "-"

        runner_lines.append(
            f"#{no_int} {clean_name}｜檔位:{pick_col('draw')}｜負磅:{pick_col('weight')}｜"
            f"騎師:{pick_col('jockey')}｜練馬師:{pick_col('trainer')}｜"
            f"評分:{pick_col('rating')}｜近績:{pick_col('form')}"
        )

    if not runners:
        return None

    return {
        "date": race_date,
        "venue": venue,
        "course": course,
        "title": race_title,
        "runners": runners,
        "summary_text": "\n".join(runner_lines),
    }


def format_horse_tag(horse_no: int | str, runners: dict[str, str]) -> str:
    key = str(horse_no).strip()
    return f"#{key} {runners.get(key, '待核對馬名')}"


def verify_plan(plan: dict, race_info: dict) -> dict:
    """用馬會官方真實馬名強制核對 AI 輸出，保證 100% 冇錯號、冇示範馬名。"""
    runners = race_info["runners"]

    clean_picks = []
    for p in plan.get("top_picks", []):
        no_str = str(p.get("horse_no", "")).strip()
        if no_str not in runners:
            continue
        p["horse_no"] = int(no_str)
        p["name"] = runners[no_str]
        clean_picks.append(p)
    plan["top_picks"] = clean_picks

    clean_pools = []
    for item in plan.get("betting_pools", []):
        bankers = [str(x).strip() for x in item.get("bankers", []) if str(x).strip() in runners]
        legs = [str(x).strip() for x in item.get("legs", []) if str(x).strip() in runners]

        b_tags = [format_horse_tag(n, runners) for n in bankers]
        l_tags = [format_horse_tag(n, runners) for n in legs]

        if b_tags and l_tags:
            sel_text = f"膽：{'、'.join(b_tags)}  拖  {'、'.join(l_tags)}"
        elif b_tags:
            sel_text = f"主力：{'、'.join(b_tags)}"
        elif l_tags:
            sel_text = f"複式互串：{'、'.join(l_tags)}"
        else:
            continue

        pool_name = item.get("pool", "其他彩池")
        item["bankers"] = [int(x) for x in bankers]
        item["legs"] = [int(x) for x in legs]
        item["selection_display"] = sel_text
        item["flexi_tip"] = FLEXI_MAP.get(pool_name, "請按馬會最新注額規則投注")
        clean_pools.append(item)

    plan["betting_pools"] = clean_pools
    plan["runners"] = runners
    plan["title"] = race_info["title"]
    return plan


def analyze_race_with_ai(client: OpenAI, model_name: str, race_info: dict, weather: dict, track_bias: dict) -> dict:
    official_list = "\n".join(
        f"#{k} {v}" for k, v in sorted(race_info["runners"].items(), key=lambda x: int(x[0]))
    )

    system_prompt = (
        "你係專業香港賽馬分析師。請按香港賽馬會真實排位表、檔位、負磅、騎練、近績及當日天氣偏差，"
        "生成步速推演、核心心水同多款馬會彩池組合。\n"
        "【嚴格規則】\n"
        "1. 只能從官方真實馬匹名單揀馬，嚴禁自創或寫錯馬名。\n"
        "2. reason 同 betting_ref 中每次提及馬匹都必須寫明「#馬號 馬名」（例如 #6 逍遙）。\n"
        "3. 只輸出純 JSON，格式如下：\n"
        "{\n"
        '  "expected_pace": "快 / 正常 / 偏慢",\n'
        '  "top_picks": [\n'
        '    {"horse_no": 1, "name": "真實馬名", "role": "重心膽 / 主要配腳 / 半冷配腳 / 冷腳伏兵", "score": 85, "trackwork_grade": "待補", "reason": "簡明原因（附 #馬號 馬名）"}\n'
        "  ],\n"
        '  "betting_pools": [\n'
        '    {"pool": "獨贏 / 位置", "strategy": "主力單投", "bankers": [1], "legs": [], "reason": "..."},\n'
        '    {"pool": "連贏 (Q)", "strategy": "單膽拖腳", "bankers": [1], "legs": [2, 3], "reason": "..."},\n'
        '    {"pool": "位置Q (QP)", "strategy": "單膽拖腳", "bankers": [1], "legs": [2, 3, 4], "reason": "..."},\n'
        '    {"pool": "單T", "strategy": "單膽拖腳", "bankers": [1], "legs": [2, 3, 4], "reason": "..."},\n'
        '    {"pool": "三重彩", "strategy": "單膽複式拖", "bankers": [1], "legs": [2, 3, 4], "reason": "..."},\n'
        '    {"pool": "四連環", "strategy": "單膽拖腳", "bankers": [1], "legs": [2, 3, 4, 5], "reason": "..."},\n'
        '    {"pool": "四重彩", "strategy": "雙膽拖冷腳", "bankers": [1, 2], "legs": [3, 4, 5], "reason": "..."}\n'
        "  ],\n"
        '  "betting_ref": "一句總結全場策略（必須帶齊 #馬號 馬名）"\n'
        "}"
    )

    user_prompt = (
        f"【場次】{race_info['date']}｜{race_info['venue']} {race_info['course']}｜{race_info['title']}\n"
        f"【天氣與掛牌】掛牌：{weather.get('going', '好地')}｜雨量：{weather.get('rainfall_1h_mm', 0.0)}mm\n"
        f"【當日偏差】{track_bias.get('pace_bias', '待觀察')} / {track_bias.get('lane_bias', '待觀察')}（{track_bias.get('notes', '')}）\n\n"
        f"【官方真實馬匹核對表】\n{official_list}\n\n"
        f"【排位詳細資料】\n{race_info['summary_text']}"
    )

    resp = client.chat.completions.create(
        model=model_name,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        temperature=0.2,
    )

    raw_out = resp.choices[0].message.content.strip()
    raw_out = re.sub(r"^```(?:json)?\s*", "", raw_out)
    raw_out = re.sub(r"\s*```$", "", raw_out)
    start_idx = raw_out.find("{")
    end_idx = raw_out.rfind("}")
    if start_idx == -1 or end_idx == -1:
        raise ValueError("AI 回覆並非有效 JSON")

    parsed = json.loads(raw_out[start_idx : end_idx + 1])
    return verify_plan(parsed, race_info)


def build_fallback_race(race_info: dict, error_note: str) -> dict:
    """即使 AI 暫時限速，都先放晒真實馬號同馬名上網頁，絕不退回示範馬匹。"""
    runners = race_info["runners"]
    first_four = sorted(runners.items(), key=lambda x: int(x[0]))[:4]
    return {
        "title": race_info["title"],
        "expected_pace": "待 AI 重算",
        "runners": runners,
        "top_picks": [
            {
                "horse_no": int(k),
                "name": v,
                "role": "已載入真實出賽馬",
                "score": 0,
                "trackwork_grade": "-",
                "reason": f"官方真實出賽馬匹（{error_note}）。",
            }
            for k, v in first_four
        ],
        "betting_pools": [],
        "betting_ref": f"已載入馬會官方真實馬名，但自動 AI 分析遇到限制（{error_note}），請於網頁手動重算或稍後再跑排程。",
    }


def main():
    api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    model_name = os.environ.get("OPENROUTER_MODEL", "google/gemini-2.0-flash-exp:free").strip()

    state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    client = (
        OpenAI(
            base_url="https://openrouter.ai/api/v1",
            api_key=api_key,
            default_headers={
                "HTTP-Referer": "https://hk-racing-nav.streamlit.app",
                "X-Title": "HK Racing Navigator",
            },
        )
        if api_key
        else None
    )

    fetched_races: dict[str, dict] = {}
    first_race_runners = None
    meeting_meta = None

    for race_no in range(1, 12):
        try:
            html = fetch_race_html(race_no)
            info = parse_hkjc_race_page(html, race_no)
        except Exception as e:
            print(f"第 {race_no} 場抓取失敗：{e}")
            break

        if not info:
            print(f"第 {race_no} 場未搵到排位表，結束抓取。")
            break

        # 防止賽日得 8/9/10 場時，超出場次被馬會重導向回第 1 場
        if race_no == 1:
            first_race_runners = info["runners"]
            meeting_meta = info
        elif info["runners"] == first_race_runners:
            print(f"第 {race_no} 場與第 1 場重複，已到達最後一場。")
            break

        race_key = f"R{race_no}"
        print(f"已抓取 {race_key}（{info['title']}）：共 {len(info['runners'])} 匹真實馬")

        if client:
            try:
                plan = analyze_race_with_ai(
                    client=client,
                    model_name=model_name,
                    race_info=info,
                    weather=state.get("weather", {}),
                    track_bias=state.get("track_bias", {}),
                )
                fetched_races[race_key] = plan
                print(f"  -> {race_key} AI 心水及多彩池生成完成")
            except Exception as e:
                print(f"  -> {race_key} AI 分析失敗：{e}")
                fetched_races[race_key] = build_fallback_race(info, str(e)[:80])
        else:
            fetched_races[race_key] = build_fallback_race(info, "未設定 OPENROUTER_API_KEY")

        time.sleep(2)

    if not fetched_races or not meeting_meta:
        raise RuntimeError(
            "未能由馬會官網擷取到排位表（可能當下未公佈排位，或馬會網站暫時封鎖雲端伺服器 IP）。"
        )

    now_str = datetime.now(HKT).strftime("%Y-%m-%d %H:%M HKT")
    is_new_day = state.get("date") != meeting_meta["date"]

    state["date"] = meeting_meta["date"]
    state["venue"] = meeting_meta["venue"]
    state["course"] = meeting_meta["course"]
    state["last_updated"] = now_str
    state["weather"]["district"] = "灣仔" if "快活谷" in meeting_meta["venue"] else "沙田"

    if is_new_day:
        state["track_bias"] = {
            "sample_races": 0,
            "pace_bias": "待開跑觀察",
            "lane_bias": "待開跑觀察",
            "notes": f"賽前基準：{meeting_meta['venue']} {meeting_meta['course']}，開跑後將隨實戰賽果修正。",
        }

    # 徹底換成真實場次同真實馬名，清除所有示範馬匹
    state["races"] = fetched_races

    STATE_PATH.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"完成！已寫入 {len(fetched_races)} 場真實賽事資料至 {STATE_PATH}")

    r1_picks = fetched_races.get("R1", {}).get("top_picks", [])
    r1_preview = "、".join(f"#{p['horse_no']} {p['name']}" for p in r1_picks[:2]) if r1_picks else "點擊查看詳情"
    send_push(
        title=f"🏇 {meeting_meta['date']} 真實排位及心水已就緒",
        message=f"{meeting_meta['venue']} 共 {len(fetched_races)} 場已更新（R1 焦點：{r1_preview}）",
        priority=4,
    )


if __name__ == "__main__":
    main()
