import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from bs4 import BeautifulSoup
from openai import OpenAI
from playwright.sync_api import sync_playwright

from notify import send_push

STATE_PATH = Path("data/raceday_state.json")
HKJC_RACECARD_URL = "https://racing.hkjc.com/racing/information/Chinese/Racing/Racecard.aspx"
HKT = timezone(timedelta(hours=8))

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

FALLBACK_MODELS = [
    "google/gemini-2.0-flash-exp:free",
    "meta-llama/llama-3.3-70b-instruct:free",
    "openrouter/free",
]


def build_race_url(base_url: str, race_no: int) -> str:
    """保留第 1 場自動跳轉後嘅 RaceDate 同 Racecourse，只切換 RaceNo。"""
    parsed = urlparse(base_url)
    qs = parse_qs(parsed.query)
    qs["RaceNo"] = [str(race_no)]
    new_query = urlencode(qs, doseq=True)
    return urlunparse(parsed._replace(query=new_query))


def detect_total_races(html: str) -> int:
    """由第 1 場頁面嘅場次按鈕自動偵測全日總場數（8至11場）。"""
    nums = [int(m) for m in re.findall(r"RaceNo=(\d{1,2})", html, flags=re.IGNORECASE)]
    valid = [n for n in nums if 1 <= n <= 12]
    return max(valid) if valid else 11


def parse_hkjc_race_page(html: str, race_no: int) -> dict | None:
    """修正斷行空格問題，精準抽出當日每一場嘅真實馬號、馬名、檔位、負磅、騎練同近績。"""
    soup = BeautifulSoup(html, "html.parser")
    full_text = soup.get_text("\n", strip=True)

    # 1. 賽日、馬場、移欄
    date_match = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", full_text)
    race_date = (
        f"{date_match.group(1)}-{int(date_match.group(2)):02d}-{int(date_match.group(3)):02d}"
        if date_match
        else datetime.now(HKT).strftime("%Y-%m-%d")
    )

    venue = "快活谷 (HV)" if "跑馬地" in full_text else "沙田 (ST)"

    course_match = re.search(r'草地\s*["「]?([A-Z](?:\+\d)?)["」]?\s*賽道', full_text)
    if course_match:
        course = f"草地 {course_match.group(1)} 跑道"
    elif "全天候跑道" in full_text:
        course = "全天候泥地跑道"
    else:
        course = "草地跑道"

    # 2. 場次標題（班次及路程）
    cls_match = re.search(r"(第[一二三四五]班|新馬賽|香港[一二三]級賽|國際[一二三]級賽|四歲馬經典賽事)", full_text)
    dist_match = re.search(r"(\d{4}米)", full_text)
    race_cls = cls_match.group(1) if cls_match else ""
    race_dist = dist_match.group(1) if dist_match else ""
    surface = "泥地" if "全天候跑道" in full_text else "草地"
    title_parts = [p for p in [race_cls, race_dist, surface] if p]
    race_title = f"第{race_no}場｜{' '.join(title_parts)}" if title_parts else f"第{race_no}場"

    # 3. 清除表頭斷行同空格後定位欄位（修正「馬匹 編號」讀唔到嘅問題）
    target_table = None
    col_map: dict[str, int] = {}

    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        for row in rows[:5]:
            cells = [re.sub(r"\s+", "", c.get_text("", strip=True)) for c in row.find_all(["th", "td"])]
            if not cells:
                continue
            has_name = any("馬名" in c for c in cells)
            has_no = any(("馬匹編號" in c or c in {"編號", "馬號"}) for c in cells)
            if has_name and has_no:
                target_table = table
                for idx, txt in enumerate(cells):
                    if ("馬匹編號" in txt or txt in {"編號", "馬號"}) and "no" not in col_map:
                        col_map["no"] = idx
                    elif "馬名" in txt and "name" not in col_map:
                        col_map["name"] = idx
                    elif "近績" in txt and "form" not in col_map:
                        col_map["form"] = idx
                    elif "負磅" in txt and "weight" not in col_map:
                        col_map["weight"] = idx
                    elif "騎師" in txt and "jockey" not in col_map:
                        col_map["jockey"] = idx
                    elif "檔位" in txt and "draw" not in col_map:
                        col_map["draw"] = idx
                    elif "練馬師" in txt and "trainer" not in col_map:
                        col_map["trainer"] = idx
                    elif "評分" in txt and "+/-" not in txt and "rating" not in col_map:
                        col_map["rating"] = idx
                break
        if target_table:
            break

    if not target_table or "no" not in col_map or "name" not in col_map:
        return None

    runners: dict[str, str] = {}
    runner_details: list[dict] = []
    runner_lines: list[str] = []

    for row in target_table.find_all("tr"):
        cells = [c.get_text(" ", strip=True) for c in row.find_all("td")]
        if len(cells) <= max(col_map["no"], col_map["name"]):
            continue

        no_str = re.sub(r"\s+", "", cells[col_map["no"]])
        if not no_str.isdigit():
            continue
        no_int = int(no_str)
        if not (1 <= no_int <= 14):
            continue

        raw_name = re.sub(r"\s+", "", cells[col_map["name"]])
        if not raw_name or "退出" in raw_name:
            continue

        runners[str(no_int)] = raw_name

        def pick_col(key: str) -> str:
            idx = col_map.get(key)
            return cells[idx].strip() if idx is not None and idx < len(cells) else "-"

        detail = {
            "horse_no": no_int,
            "name": raw_name,
            "draw": pick_col("draw"),
            "weight": pick_col("weight"),
            "jockey": pick_col("jockey"),
            "trainer": pick_col("trainer"),
            "rating": pick_col("rating"),
            "form": pick_col("form"),
        }
        runner_details.append(detail)
        runner_lines.append(
            f"#{no_int} {raw_name}｜檔位:{detail['draw']}｜負磅:{detail['weight']}｜"
            f"騎師:{detail['jockey']}｜練馬師:{detail['trainer']}｜"
            f"評分:{detail['rating']}｜近績:{detail['form']}"
        )

    if not runners:
        return None

    return {
        "date": race_date,
        "venue": venue,
        "course": course,
        "title": race_title,
        "runners": runners,
        "runner_details": runner_details,
        "summary_text": "\n".join(runner_lines),
    }


def format_horse_tag(horse_no: int | str, runners: dict[str, str]) -> str:
    key = str(horse_no).strip()
    return f"#{key} {runners.get(key, '待核對馬名')}"


def verify_plan(plan: dict, race_info: dict) -> dict:
    """強制用官方真實馬名核對所有心水同彩池，確保零錯號。"""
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
    plan["runner_details"] = race_info["runner_details"]
    plan["summary_text"] = race_info["summary_text"]
    plan["title"] = race_info["title"]
    return plan


def analyze_race_with_ai(client: OpenAI, primary_model: str, race_info: dict, weather: dict, track_bias: dict) -> dict:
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

    models_to_try = [primary_model] + [m for m in FALLBACK_MODELS if m != primary_model]
    last_err = None

    for model_name in models_to_try:
        try:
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
                raise ValueError(f"模型 {model_name} 未輸出有效 JSON")
            parsed = json.loads(raw_out[start_idx : end_idx + 1])
            return verify_plan(parsed, race_info)
        except Exception as e:
            last_err = e
            print(f"    模型 {model_name} 暫時失敗：{str(e)[:120]}，切換後備模型重試...")
            time.sleep(3)

    raise RuntimeError(str(last_err))


def build_fallback_race(race_info: dict, error_note: str) -> dict:
    """即使某場 AI 暫時繁忙，仍然保留當場全部真實出賽馬名，可於網頁一鍵重算。"""
    runners = race_info["runners"]
    top4 = race_info["runner_details"][:4]
    return {
        "title": race_info["title"],
        "expected_pace": "待 AI 重算",
        "runners": runners,
        "runner_details": race_info["runner_details"],
        "summary_text": race_info["summary_text"],
        "top_picks": [
            {
                "horse_no": d["horse_no"],
                "name": d["name"],
                "role": "真實出賽馬（待重算）",
                "score": 0,
                "trackwork_grade": "-",
                "reason": f"檔位:{d['draw']}｜負磅:{d['weight']}｜騎師:{d['jockey']}｜近績:{d['form']}",
            }
            for d in top4
        ],
        "betting_pools": [],
        "betting_ref": f"已載入全部 {len(runners)} 匹真實馬名；自動分析遇限速（{error_note}），請於網頁按「一鍵 AI 重算今場」。",
    }


def fetch_all_races_with_browser() -> list[dict]:
    """用無頭 Chrome 瀏覽器由第 1 場抓到當日最後一場。"""
    all_infos: list[dict] = []
    first_runners = None

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
        )
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/126.0.0.0 Safari/537.36"
            ),
            locale="zh-HK",
            timezone_id="Asia/Hong_Kong",
            viewport={"width": 1280, "height": 900},
        )
        page = context.new_page()
        page.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")

        print("正在用瀏覽器開啟馬會第 1 場排位表...")
        page.goto(HKJC_RACECARD_URL, wait_until="domcontentloaded", timeout=45000)
        try:
            page.wait_for_function(
                "() => document.body && document.body.innerText.includes('馬名')",
                timeout=15000,
            )
        except Exception:
            pass
        page.wait_for_timeout(2000)

        first_url = page.url
        html1 = page.content()
        info1 = parse_hkjc_race_page(html1, 1)

        if not info1:
            page_title = page.title()
            snippet = re.sub(r"\s+", " ", BeautifulSoup(html1, "html.parser").get_text(" ", strip=True))[:260]
            browser.close()
            raise RuntimeError(f"第 1 場仍未能解析排位｜標題：{page_title}｜頁面內容預覽：{snippet}")

        total_races = detect_total_races(html1)
        print(f"偵測到當日共 {total_races} 場賽事（{info1['date']} {info1['venue']} {info1['course']}）")
        first_runners = info1["runners"]
        all_infos.append(info1)

        for race_no in range(2, total_races + 1):
            race_url = build_race_url(first_url, race_no)
            print(f"正在抓取第 {race_no} 場...")
            try:
                page.goto(race_url, wait_until="domcontentloaded", timeout=45000)
                try:
                    page.wait_for_function(
                        "() => document.body && document.body.innerText.includes('馬名')",
                        timeout=12000,
                    )
                except Exception:
                    pass
                page.wait_for_timeout(1500)
                html_n = page.content()
                info_n = parse_hkjc_race_page(html_n, race_no)
            except Exception as e:
                print(f"第 {race_no} 場讀取失敗：{e}")
                break

            if not info_n or info_n["runners"] == first_runners:
                print(f"第 {race_no} 場無新資料或重複，結束抓取。")
                break

            all_infos.append(info_n)

        browser.close()

    return all_infos


def main():
    api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    primary_model = os.environ.get("OPENROUTER_MODEL", "google/gemini-2.0-flash-exp:free").strip()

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

    all_infos = fetch_all_races_with_browser()
    meeting_meta = all_infos[0]
    fetched_races: dict[str, dict] = {}

    for idx, info in enumerate(all_infos, start=1):
        race_key = f"R{idx}"
        print(f"處理 {race_key}（{info['title']}｜共 {len(info['runners'])} 匹真實馬）...")
        if client:
            try:
                plan = analyze_race_with_ai(
                    client=client,
                    primary_model=primary_model,
                    race_info=info,
                    weather=state.get("weather", {}),
                    track_bias=state.get("track_bias", {}),
                )
                fetched_races[race_key] = plan
                print(f"  -> {race_key} AI 心水同 7 大彩池生成完成")
            except Exception as e:
                print(f"  -> {race_key} AI 暫時限速：{e}")
                fetched_races[race_key] = build_fallback_race(info, str(e)[:80])
            time.sleep(3)
        else:
            fetched_races[race_key] = build_fallback_race(info, "未設定 OPENROUTER_API_KEY")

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
            "notes": f"賽前基準：{meeting_meta['venue']} {meeting_meta['course']}，開跑後將隨實戰修正。",
        }

    # 徹底覆寫成全日真實場次同真實馬名，清除所有示範馬匹
    state["races"] = fetched_races

    STATE_PATH.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"大功告成！已寫入全日 {len(fetched_races)} 場真實賽事及馬名。")

    r1_picks = fetched_races.get("R1", {}).get("top_picks", [])
    r1_preview = "、".join(f"#{p['horse_no']} {p['name']}" for p in r1_picks[:2]) if r1_picks else "點擊查看詳情"
    send_push(
        title=f"🏇 {meeting_meta['date']} 全日 {len(fetched_races)} 場真實心水已更新",
        message=f"{meeting_meta['venue']} {meeting_meta['course']}｜R1 焦點：{r1_preview}",
        priority=4,
    )


if __name__ == "__main__":
    main()
