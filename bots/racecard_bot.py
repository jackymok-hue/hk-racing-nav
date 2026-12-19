import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse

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
    "openrouter/free",
    "meta-llama/llama-3.3-70b-instruct:free",
]


def extract_race_urls(html: str, current_url: str) -> dict[int, str]:
    """從第 1 場頁面自動找出當日全部場次（R1 至尾場）嘅官方連結。"""
    soup = BeautifulSoup(html, "html.parser")
    race_urls: dict[int, str] = {}

    for a in soup.find_all("a", href=True):
        href = a["href"]
        m = re.search(r"RaceNo=(\d{1,2})\b", href, flags=re.IGNORECASE)
        if m:
            rno = int(m.group(1))
            if 1 <= rno <= 12 and rno not in race_urls:
                race_urls[rno] = urljoin(current_url, href)

    # 確保第 1 場存在；若未搵到分場連結，改用預設參數遞增
    race_urls.setdefault(1, current_url)
    max_race = max(race_urls.keys())
    if max_race == 1:
        max_race = 11

    parsed = urlparse(current_url)
    for rno in range(2, max_race + 1):
        if rno not in race_urls:
            qs = parse_qs(parsed.query)
            qs["RaceNo"] = [str(rno)]
            race_urls[rno] = urlunparse(parsed._replace(query=urlencode(qs, doseq=True)))

    return dict(sorted(race_urls.items()))


def parse_hkjc_race_page(html: str, race_no: int) -> dict | None:
    """修正外框嵌套表格問題：先精準定位內層排位表，再配 HorseId 連結作雙重後備。"""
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
    cls_match = re.search(
        r"(第[一二三四五]班|新馬賽|香港[一二三]級賽|國際[一二三]級賽|四歲馬經典賽事)",
        full_text,
    )
    dist_match = re.search(r"(\d{4}米)", full_text)
    race_cls = cls_match.group(1) if cls_match else ""
    race_dist = dist_match.group(1) if dist_match else ""
    surface = "泥地" if "全天候跑道" in full_text else "草地"
    title_parts = [p for p in [race_cls, race_dist, surface] if p]
    race_title = f"第{race_no}場｜{' '.join(title_parts)}" if title_parts else f"第{race_no}場"

    runners: dict[str, str] = {}
    runner_details: list[dict] = []
    runner_lines: list[str] = []

    # 3A. 主解析：只檢查「直接子格 (recursive=False)」同短標題文字，徹底避開外框大表格
    target_table = None
    col_map: dict[str, int] = {}

    for table in soup.find_all("table"):
        for row in table.find_all("tr"):
            direct_cells = row.find_all(["th", "td"], recursive=False)
            if len(direct_cells) < 5:
                continue
            texts = [re.sub(r"\s+", "", c.get_text("", strip=True)) for c in direct_cells]
            has_name = any(t == "馬名" for t in texts)
            has_no = any(t in {"馬匹編號", "編號", "馬號"} for t in texts)
            if has_name and has_no:
                target_table = table
                col_map = {}
                for idx, txt in enumerate(texts):
                    if txt in {"馬匹編號", "編號", "馬號"} and "no" not in col_map:
                        col_map["no"] = idx
                    elif txt == "馬名" and "name" not in col_map:
                        col_map["name"] = idx
                    elif "近績" in txt and len(txt) <= 8 and "form" not in col_map:
                        col_map["form"] = idx
                    elif "負磅" in txt and len(txt) <= 6 and "weight" not in col_map:
                        col_map["weight"] = idx
                    elif "騎師" in txt and len(txt) <= 6 and "jockey" not in col_map:
                        col_map["jockey"] = idx
                    elif "檔位" in txt and len(txt) <= 6 and "draw" not in col_map:
                        col_map["draw"] = idx
                    elif "練馬師" in txt and len(txt) <= 6 and "trainer" not in col_map:
                        col_map["trainer"] = idx
                    elif "評分" in txt and "+/-" not in txt and len(txt) <= 6 and "rating" not in col_map:
                        col_map["rating"] = idx
                break
        if target_table:
            break

    if target_table and "no" in col_map and "name" in col_map:
        for row in target_table.find_all("tr"):
            direct_cells = row.find_all("td", recursive=False)
            if len(direct_cells) <= max(col_map["no"], col_map["name"]):
                continue

            no_str = re.sub(r"\s+", "", direct_cells[col_map["no"]].get_text("", strip=True))
            if not no_str.isdigit():
                continue
            no_int = int(no_str)
            if not (1 <= no_int <= 14):
                continue

            name_cell = direct_cells[col_map["name"]]
            horse_a = name_cell.find("a")
            raw_name = horse_a.get_text("", strip=True) if horse_a else name_cell.get_text("", strip=True)
            clean_name = re.sub(r"\s+", "", raw_name)
            if not clean_name or "退出" in clean_name:
                continue

            runners[str(no_int)] = clean_name

            def pick_col(key: str) -> str:
                idx = col_map.get(key)
                if idx is None or idx >= len(direct_cells):
                    return "-"
                return re.sub(r"\s+", " ", direct_cells[idx].get_text(" ", strip=True)) or "-"

            detail = {
                "horse_no": no_int,
                "name": clean_name,
                "draw": pick_col("draw"),
                "weight": pick_col("weight"),
                "jockey": pick_col("jockey"),
                "trainer": pick_col("trainer"),
                "rating": pick_col("rating"),
                "form": pick_col("form"),
            }
            runner_details.append(detail)
            runner_lines.append(
                f"#{no_int} {clean_name}｜檔位:{detail['draw']}｜負磅:{detail['weight']}｜"
                f"騎師:{detail['jockey']}｜練馬師:{detail['trainer']}｜"
                f"評分:{detail['rating']}｜近績:{detail['form']}"
            )

    # 3B. 雙重保險：如果表格標題格式有變，直接掃描包含馬會 HorseId 連結嘅資料列
    if not runners:
        for row in soup.find_all("tr"):
            horse_link = row.find("a", href=re.compile(r"Horse\.aspx|HorseId=", re.IGNORECASE))
            if not horse_link:
                continue
            direct_cells = row.find_all("td", recursive=False)
            if len(direct_cells) < 4:
                continue
            no_str = re.sub(r"\s+", "", direct_cells[0].get_text("", strip=True))
            if not no_str.isdigit():
                continue
            no_int = int(no_str)
            if not (1 <= no_int <= 14) or str(no_int) in runners:
                continue

            clean_name = re.sub(r"\s+", "", horse_link.get_text("", strip=True))
            if not clean_name or "退出" in clean_name:
                continue

            jockey_a = row.find("a", href=re.compile(r"JockeyProfile", re.IGNORECASE))
            trainer_a = row.find("a", href=re.compile(r"TrainerProfile", re.IGNORECASE))
            jockey = jockey_a.get_text("", strip=True) if jockey_a else "-"
            trainer = trainer_a.get_text("", strip=True) if trainer_a else "-"

            runners[str(no_int)] = clean_name
            detail = {
                "horse_no": no_int,
                "name": clean_name,
                "draw": direct_cells[8].get_text("", strip=True) if len(direct_cells) > 8 else "-",
                "weight": direct_cells[5].get_text("", strip=True) if len(direct_cells) > 5 else "-",
                "jockey": jockey,
                "trainer": trainer,
                "rating": direct_cells[10].get_text("", strip=True) if len(direct_cells) > 10 else "-",
                "form": direct_cells[1].get_text("", strip=True) if len(direct_cells) > 1 else "-",
            }
            runner_details.append(detail)
            runner_lines.append(
                f"#{no_int} {clean_name}｜檔位:{detail['draw']}｜負磅:{detail['weight']}｜"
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
    """即使某場 AI 限速，仍然保留當場全部真實出賽馬名，可於網頁一鍵重算。"""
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
        "betting_ref": f"已載入全部 {len(runners)} 匹真實馬名；自動分析遇限速（{error_note}），請於網頁按「🤖 結合最新偏差重算今場」。",
    }


def fetch_all_races_with_browser() -> list[dict]:
    """用無頭 Chrome 瀏覽器由第 1 場抓到當日尾場。"""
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
        page.goto(HKJC_RACECARD_URL, wait_until="networkidle", timeout=45000)
        try:
            page.wait_for_selector("a[href*='Horse.aspx'], a[href*='HorseId=']", timeout=15000)
        except Exception:
            pass
        page.wait_for_timeout(1500)

        first_url = page.url
        html1 = page.content()
        info1 = parse_hkjc_race_page(html1, 1)

        if not info1:
            soup_dbg = BeautifulSoup(html1, "html.parser")
            horse_links_cnt = len(soup_dbg.find_all("a", href=re.compile(r"Horse", re.IGNORECASE)))
            tables_cnt = len(soup_dbg.find_all("table"))
            body_tail = re.sub(r"\s+", " ", soup_dbg.get_text(" ", strip=True))[-350:]
            browser.close()
            raise RuntimeError(
                f"第 1 場解析失敗｜網址：{first_url}｜表格數：{tables_cnt}｜Horse連結數：{horse_links_cnt}｜頁面後半段：{body_tail}"
            )

        race_urls = extract_race_urls(html1, first_url)
        print(
            f"成功解析第 1 場（{len(info1['runners'])} 匹馬）！偵測到當日共 {len(race_urls)} 場："
            f"{info1['date']} {info1['venue']} {info1['course']}"
        )
        first_runners = info1["runners"]
        all_infos.append(info1)

        for race_no, race_url in race_urls.items():
            if race_no == 1:
                continue
            print(f"正在抓取第 {race_no} 場...")
            try:
                page.goto(race_url, wait_until="networkidle", timeout=45000)
                try:
                    page.wait_for_selector("a[href*='Horse.aspx'], a[href*='HorseId=']", timeout=12000)
                except Exception:
                    pass
                page.wait_for_timeout(1200)
                html_n = page.content()
                info_n = parse_hkjc_race_page(html_n, race_no)
            except Exception as e:
                print(f"第 {race_no} 場讀取失敗：{e}")
                break

            if not info_n or info_n["runners"] == first_runners:
                print(f"第 {race_no} 場無新資料或重複，結束抓取。")
                break

            print(f"  -> 第 {race_no} 場成功：{info_n['title']}（{len(info_n['runners'])} 匹真實馬）")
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
        print(f"分析 {race_key}（{info['title']}｜共 {len(info['runners'])} 匹真實馬）...")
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
