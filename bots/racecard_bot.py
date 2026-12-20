import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from openai import OpenAI
from playwright.sync_api import sync_playwright

from notify import send_push

STATE_PATH = Path("data/raceday_state.json")
HKJC_RACECARD_URL = "https://racing.hkjc.com/racing/information/Chinese/Racing/Racecard.aspx"
HKJC_RESULTS_URL = "https://racing.hkjc.com/racing/information/Chinese/Racing/LocalResults.aspx"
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


def get_historical_course_baseline(venue: str, course: str) -> dict:
    """未開跑（0 場已跑）時，先提供馬會歷史跑道移欄與檔位基準。"""
    is_hv = "快活谷" in venue
    if "泥地" in course or "全天候" in course:
        return {
            "pace_bias": "賽前基準：偏利前置放頭",
            "lane_bias": "賽前基準：內疊至中疊較順",
            "draw_bias": "賽前基準：中內檔（1–6檔）易搶前佔優",
            "notes": "賽前歷史基準（暫未有今日賽果）：沙田全天候泥地歷史上偏利前領及貼欄馬匹，後上馬需防食泥沙。",
        }
    if is_hv:
        if "C" in course:
            return {
                "pace_bias": "賽前基準：強烈偏利前置放頭",
                "lane_bias": "賽前基準：極利貼內欄",
                "draw_bias": "賽前基準：內檔（1–4檔）優勢顯著",
                "notes": f"賽前歷史基準（暫未有今日賽果）：快活谷 {course} 移欄較窄，歷史數據明顯利內檔及前置守好位，大外檔極蝕腳程。",
            }
        return {
            "pace_bias": "賽前基準：偏利前置及守好位",
            "lane_bias": "賽前基準：利貼內欄及二疊",
            "draw_bias": "賽前基準：內檔（1–5檔）較著數",
            "notes": f"賽前歷史基準（暫未有今日賽果）：快活谷 {course} 彎急直路短，內檔貼欄及早段跟前馬歷史勝率較高。",
        }
    # 沙田草地
    if "C" in course:
        return {
            "pace_bias": "賽前基準：偏利前置放頭",
            "lane_bias": "賽前基準：利貼內欄及中內疊",
            "draw_bias": "賽前基準：內中檔（1–6檔）佔優（1000直路除外利外檔）",
            "notes": f"賽前歷史基準（暫未有今日賽果）：沙田 {course} 歷史上偏利前領及內中檔馬匹（1000米直路賽除外，偏利外欄高檔）。",
        }
    return {
        "pace_bias": "賽前基準：大致均勢",
        "lane_bias": "賽前基準：中內疊及外疊追趕皆宜",
        "draw_bias": "賽前基準：中內檔略佔先機（視乎步速）",
        "notes": f"賽前歷史基準（暫未有今日賽果）：沙田 {course} 跑道較闊，大致均勢，開跑後會按今日實際賽果自動覆寫。",
    }


def extract_race_urls(html: str, current_url: str, race_date: str, venue: str) -> dict[int, str]:
    """強制使用帶齊 RaceDate 同 Racecourse 嘅官方網址，避免馬會重導向返第 1 場。"""
    soup = BeautifulSoup(html, "html.parser")
    date_slash = race_date.replace("-", "/")
    rc_code = "HV" if "快活谷" in venue else "ST"

    found_nums: set[int] = {1}
    explicit_urls: dict[int, str] = {}

    for a in soup.find_all("a", href=True):
        href = a["href"]
        m = re.search(r"RaceNo=(\d{1,2})\b", href, flags=re.IGNORECASE)
        if m:
            rno = int(m.group(1))
            if 1 <= rno <= 12:
                found_nums.add(rno)
                if "RaceDate=" in href and "Racecourse=" in href:
                    explicit_urls[rno] = urljoin(current_url, href)

    # 同時掃描頁面所有「RaceNo=X」字串（防止連結藏喺 onclick 腳本內）
    for m in re.findall(r"RaceNo=(\d{1,2})\b", html, flags=re.IGNORECASE):
        rno = int(m)
        if 1 <= rno <= 12:
            found_nums.add(rno)

    max_race = max(found_nums) if max(found_nums) > 1 else 11

    race_urls: dict[int, str] = {}
    for rno in range(1, max_race + 1):
        if rno in explicit_urls:
            race_urls[rno] = explicit_urls[rno]
        else:
            race_urls[rno] = (
                f"{HKJC_RACECARD_URL}?RaceDate={date_slash}&Racecourse={rc_code}&RaceNo={rno}"
            )
    return race_urls


def parse_hkjc_race_page(html: str, race_no: int) -> dict | None:
    """精準抽出每一場真實馬號、馬名、檔位、負磅、騎練同近績。"""
    soup = BeautifulSoup(html, "html.parser")
    full_text = soup.get_text("\n", strip=True)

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


def parse_local_result_page(html: str, race_no: int) -> dict | None:
    """從馬會賽果頁（LocalResults.aspx）抽取今日已跑場次嘅頭三名檔位、沿途走位及實戰掛牌。"""
    soup = BeautifulSoup(html, "html.parser")
    full_text = soup.get_text("\n", strip=True)

    if "沒有相關資料" in full_text or "沒有賽事結果" in full_text:
        return None

    going_match = re.search(r"場地狀況\s*[:：]\s*([^\n]+)", full_text)
    going = going_match.group(1).strip() if going_match else ""

    target_table = None
    col_map: dict[str, int] = {}

    for table in soup.find_all("table"):
        for row in table.find_all("tr"):
            direct_cells = row.find_all(["th", "td"], recursive=False)
            if len(direct_cells) < 6:
                continue
            texts = [re.sub(r"\s+", "", c.get_text("", strip=True)) for c in direct_cells]
            if any(t == "名次" for t in texts) and any(t == "檔位" for t in texts):
                target_table = table
                col_map = {}
                for idx, txt in enumerate(texts):
                    if txt == "名次" and "pos" not in col_map:
                        col_map["pos"] = idx
                    elif txt in {"馬號", "馬匹編號"} and "no" not in col_map:
                        col_map["no"] = idx
                    elif txt == "馬名" and "name" not in col_map:
                        col_map["name"] = idx
                    elif txt == "檔位" and "draw" not in col_map:
                        col_map["draw"] = idx
                    elif "沿途走位" in txt and "run" not in col_map:
                        col_map["run"] = idx
                break
        if target_table:
            break

    if not target_table or "pos" not in col_map or "draw" not in col_map:
        return None

    top3 = []
    for row in target_table.find_all("tr"):
        direct_cells = row.find_all("td", recursive=False)
        if len(direct_cells) <= max(col_map.values()):
            continue
        pos_str = re.sub(r"\s+", "", direct_cells[col_map["pos"]].get_text("", strip=True))
        if pos_str not in {"1", "2", "3"}:
            continue

        no_str = re.sub(r"\s+", "", direct_cells[col_map["no"]].get_text("", strip=True)) if "no" in col_map else "?"
        name_raw = re.sub(r"\s+", "", direct_cells[col_map["name"]].get_text("", strip=True)) if "name" in col_map else ""
        # 移除馬名後括號烙號如 (H123)
        name_clean = re.sub(r"\([A-Z]\d+\)", "", name_raw)
        draw_str = re.sub(r"\s+", "", direct_cells[col_map["draw"]].get_text("", strip=True))
        run_raw = direct_cells[col_map["run"]].get_text(" ", strip=True) if "run" in col_map else ""
        run_nums = [int(x) for x in re.findall(r"\d+", run_raw)]

        if not draw_str.isdigit():
            continue

        top3.append(
            {
                "pos": int(pos_str),
                "horse_no": no_str,
                "name": name_clean,
                "draw": int(draw_str),
                "running_pos": "-".join(str(x) for x in run_nums) if run_nums else "-",
                "early_pos": run_nums[0] if run_nums else None,
            }
        )

    if not top3:
        return None

    top3.sort(key=lambda x: x["pos"])
    return {
        "race": f"R{race_no}",
        "going": going,
        "top3": top3,
    }


def fetch_today_results_bias(page, race_date: str, venue: str, course: str, total_races: int) -> tuple[dict, str]:
    """自動抓取今日已跑場次，量化計算真實「檔位優勢」與「步速／跑法偏差」。"""
    date_slash = race_date.replace("-", "/")
    rc_code = "HV" if "快活谷" in venue else "ST"

    completed = []
    seen_signatures = set()
    latest_going = ""

    for rno in range(1, total_races + 1):
        url = f"{HKJC_RESULTS_URL}?RaceDate={date_slash}&Racecourse={rc_code}&RaceNo={rno}"
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=25000)
            try:
                page.wait_for_selector("table", timeout=5000)
            except Exception:
                pass
            page.wait_for_timeout(800)
            res = parse_local_result_page(page.content(), rno)
        except Exception as e:
            print(f"檢查第 {rno} 場賽果略過：{e}")
            break

        if not res:
            break

        sig = tuple((x["horse_no"], x["name"], x["draw"]) for x in res["top3"])
        if sig in seen_signatures:
            break
        seen_signatures.add(sig)

        if res["going"]:
            latest_going = res["going"]
        completed.append(res)
        w = res["top3"][0]
        print(f"  已讀取今日賽果 {res['race']}：冠軍 #{w['horse_no']} {w['name']}（{w['draw']}檔，走位 {w['running_pos']}）")

    if not completed:
        base = get_historical_course_baseline(venue, course)
        return (
            {
                "sample_races": 0,
                "pace_bias": base["pace_bias"],
                "lane_bias": base["lane_bias"],
                "draw_bias": base["draw_bias"],
                "notes": base["notes"],
                "draw_stats": {},
                "pace_stats": {},
                "completed_races": [],
            },
            latest_going,
        )

    draw_wins = {"內檔(1-4)": 0, "中檔(5-8)": 0, "外檔(9-14)": 0}
    draw_top3 = {"內檔(1-4)": 0, "中檔(5-8)": 0, "外檔(9-14)": 0}
    pace_wins = {"前置放頭(早段1-4位)": 0, "中置守位(早段5-8位)": 0, "後上追趕(早段9位後)": 0}
    summary_list = []

    def bucket_draw(d: int) -> str:
        if d <= 4:
            return "內檔(1-4)"
        if d <= 8:
            return "中檔(5-8)"
        return "外檔(9-14)"

    for c in completed:
        w = c["top3"][0]
        draw_wins[bucket_draw(w["draw"])] += 1
        for item in c["top3"]:
            draw_top3[bucket_draw(item["draw"])] += 1

        ep = w.get("early_pos")
        if ep is not None:
            if ep <= 4:
                pace_wins["前置放頭(早段1-4位)"] += 1
            elif ep <= 8:
                pace_wins["中置守位(早段5-8位)"] += 1
            else:
                pace_wins["後上追趕(早段9位後)"] += 1

        top3_desc = " / ".join(
            f"第{x['pos']}名 #{x['horse_no']} {x['name']}({x['draw']}檔,走位{x['running_pos']})"
            for x in c["top3"]
        )
        summary_list.append({"race": c["race"], "going": c["going"] or "-", "result": top3_desc})

    n = len(completed)
    front_w = pace_wins["前置放頭(早段1-4位)"]
    closer_w = pace_wins["後上追趕(早段9位後)"]
    if front_w >= max(2, n * 0.55):
        pace_label = f"明顯利前置放頭（{n}場有{front_w}場頭馬早段守前4）"
    elif closer_w >= max(2, n * 0.45):
        pace_label = f"利後上追趕（{n}場有{closer_w}場頭馬自9位後追上）"
    else:
        pace_label = f"步速大致均勢（前置{front_w}勝／中置{pace_wins['中置守位(早段5-8位)']}勝／後上{closer_w}勝）"

    in_t3, mid_t3, out_t3 = draw_top3["內檔(1-4)"], draw_top3["中檔(5-8)"], draw_top3["外檔(9-14)"]
    if in_t3 >= max(out_t3 + 2, mid_t3 + 1):
        draw_label = f"內檔佔優（頭三名：內{in_t3}次／中{mid_t3}次／外{out_t3}次）"
        lane_label = "偏利貼內欄及低檔"
    elif out_t3 >= max(in_t3 + 2, mid_t3 + 1):
        draw_label = f"外檔偏利（頭三名：內{in_t3}次／中{mid_t3}次／外{out_t3}次）"
        lane_label = "中疊至外疊較快"
    else:
        draw_label = f"檔位大致均衡（頭三名：內{in_t3}次／中{mid_t3}次／外{out_t3}次）"
        lane_label = "內外跑線均勻"

    notes = (
        f"今日實戰統計（已跑 {n} 場）：頭馬檔位分布 內檔{draw_wins['內檔(1-4)']}勝、"
        f"中檔{draw_wins['中檔(5-8)']}勝、外檔{draw_wins['外檔(9-14)']}勝；"
        f"三甲上名 內檔{in_t3}次、中檔{mid_t3}次、外檔{out_t3}次。"
        f"跑法方面：{pace_label}。"
    )

    return (
        {
            "sample_races": n,
            "pace_bias": pace_label,
            "lane_bias": lane_label,
            "draw_bias": draw_label,
            "notes": notes,
            "draw_stats": {"wins": draw_wins, "top3": draw_top3},
            "pace_stats": pace_wins,
            "completed_races": summary_list,
        },
        latest_going,
    )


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

    completed_lines = "\n".join(
        f"- {c['race']}（{c['going']}）：{c['result']}" for c in track_bias.get("completed_races", [])
    )
    bias_detail_txt = (
        f"- 已統計場數：{track_bias.get('sample_races', 0)} 場\n"
        f"- 步速／跑法偏差：{track_bias.get('pace_bias', '待觀察')}\n"
        f"- 跑線偏差：{track_bias.get('lane_bias', '待觀察')}\n"
        f"- 檔位優勢：{track_bias.get('draw_bias', '待觀察')}\n"
        f"- 詳細統計：{track_bias.get('notes', '')}\n"
        f"- 今日已跑頭三名走位與檔位明細：\n{completed_lines if completed_lines else '（今日未有已跑場次，請按上述賽前歷史跑道基準評估）'}"
    )

    system_prompt = (
        "你係專業香港賽馬數據分析師。請嚴格根據香港賽馬會真實排位表、檔位、負磅、騎練、近績，"
        "以及【今日已跑場次實戰場地偏差與檔位優勢統計】（如未開跑則按跑道歷史基準），"
        "推演步速、評估邊啲馬匹食正場地同檔位著數，並生成心水與 7 大馬會彩池組合。\n"
        "【嚴格規則】\n"
        "1. 只能從官方真實馬匹名單揀馬，嚴禁自創或寫錯馬名。\n"
        "2. 所有文字中每次提及馬匹都必須寫明「#馬號 馬名」（例如 #6 逍遙）。\n"
        "3. 必須填寫 bias_draw_analysis 欄位，清楚交代你點樣根據上述往場偏差同檔位統計為今場馬匹加分或減分。\n"
        "4. 只輸出純 JSON，格式如下：\n"
        "{\n"
        '  "expected_pace": "快 / 正常 / 偏慢",\n'
        '  "bias_draw_analysis": "具體交代今日場地偏差（或跑道基準）與檔位優勢點樣影響今場：邊隻 #馬號 馬名(X檔) 最著數、邊隻 #馬號 馬名(Y檔) 蝕檔位或跑法需要扣分。",\n'
        '  "top_picks": [\n'
        '    {"horse_no": 1, "name": "真實馬名", "role": "重心膽 / 主要配腳 / 半冷配腳 / 冷腳伏兵", "score": 85, "trackwork_grade": "待補", "reason": "簡明原因（必須含 #馬號 馬名、檔位與偏差評估）"}\n'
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
        f"【天氣與掛牌】掛牌：{weather.get('going', '好地')}｜雨量：{weather.get('rainfall_1h_mm', 0.0)}mm\n\n"
        f"【場地偏差與檔位優勢數據（分析核心依據）】\n{bias_detail_txt}\n\n"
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
            time.sleep(2)

    raise RuntimeError(str(last_err))


def build_fallback_race(race_info: dict, error_note: str) -> dict:
    """即使某場 AI 限速，仍然保留當場全部真實出賽馬名，可於網頁一鍵重算。"""
    runners = race_info["runners"]
    top4 = race_info["runner_details"][:4]
    return {
        "title": race_info["title"],
        "expected_pace": "待 AI 重算",
        "bias_draw_analysis": "自動分析暫時遇限速，請於網頁按「🤖 結合最新偏差重算今場」即時生成場地偏差與檔位拆解。",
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


def fetch_all_races_and_bias_with_browser() -> tuple[list[dict], dict, str]:
    """用無頭 Chrome 抓齊由第 1 場到當日尾場全部排位，並同步抓取今日已跑賽果計算真實場地偏差。"""
    all_infos: list[dict] = []
    seen_runner_sigs: set[tuple] = set()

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
            page.wait_for_selector("a[href*='Horse.aspx'], a[href*='HorseId=']", timeout=15000)
        except Exception:
            pass
        page.wait_for_timeout(1500)

        first_url = page.url
        html1 = page.content()
        info1 = parse_hkjc_race_page(html1, 1)

        if not info1:
            browser.close()
            raise RuntimeError("第 1 場未能解析排位，請檢查馬會當下有否公佈排位。")

        race_urls = extract_race_urls(html1, first_url, info1["date"], info1["venue"])
        print(
            f"第 1 場成功（{len(info1['runners'])} 匹馬）！準備抓取全日共 {len(race_urls)} 場："
            f"{info1['date']} {info1['venue']} {info1['course']}"
        )
        seen_runner_sigs.add(tuple(sorted(info1["runners"].items())))
        all_infos.append(info1)

        for race_no, race_url in race_urls.items():
            if race_no == 1:
                continue
            print(f"正在抓取第 {race_no} 場：{race_url}")
            try:
                page.goto(race_url, wait_until="domcontentloaded", timeout=45000)
                try:
                    page.wait_for_selector("a[href*='Horse.aspx'], a[href*='HorseId=']", timeout=12000)
                except Exception:
                    pass
                page.wait_for_timeout(1200)
                html_n = page.content()
                info_n = parse_hkjc_race_page(html_n, race_no)
            except Exception as e:
                print(f"  -> 第 {race_no} 場讀取失敗：{e}")
                continue

            if not info_n:
                print(f"  -> 第 {race_no} 場無排位表格，已到達全日尾場。")
                break

            sig_n = tuple(sorted(info_n["runners"].items()))
            if sig_n in seen_runner_sigs:
                print(f"  -> 第 {race_no} 場馬匹與前場重複，已到達全日尾場。")
                break

            seen_runner_sigs.add(sig_n)
            print(f"  -> 第 {race_no} 場成功：{info_n['title']}（{len(info_n['runners'])} 匹真實馬）")
            all_infos.append(info_n)

        print("正在檢查今日已跑場次賽果以計算實戰場地偏差與檔位優勢...")
        track_bias, latest_going = fetch_today_results_bias(
            page=page,
            race_date=info1["date"],
            venue=info1["venue"],
            course=info1["course"],
            total_races=len(all_infos),
        )
        print(f"場地偏差計算完成（已統計 {track_bias['sample_races']} 場）：{track_bias['notes']}")

        browser.close()

    return all_infos, track_bias, latest_going


def main():
    api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    primary_model = os.environ.get("OPENROUTER_MODEL", "openrouter/free").strip()

    state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    client = (
        OpenAI(
            base_url="https://openrouter.ai/api/v1",
            api_key=api_key,
            timeout=30.0,
            max_retries=0,
            default_headers={
                "HTTP-Referer": "https://hk-racing-nav.streamlit.app",
                "X-Title": "HK Racing Navigator",
            },
        )
        if api_key
        else None
    )

    all_infos, live_bias, latest_going = fetch_all_races_and_bias_with_browser()
    meeting_meta = all_infos[0]

    if latest_going:
        state["weather"]["going"] = latest_going
    state["track_bias"] = live_bias

    fetched_races: dict[str, dict] = {}
    ai_start_ts = time.time()
    AI_TIME_BUDGET_SEC = 420  # 最多花 7 分鐘做 AI 分析，超時即先保存全部真實排位

    for idx, info in enumerate(all_infos, start=1):
        race_key = f"R{idx}"
        print(f"分析 {race_key}（{info['title']}｜共 {len(info['runners'])} 匹真實馬）...")
        if not client:
            fetched_races[race_key] = build_fallback_race(info, "未設定 OPENROUTER_API_KEY")
        elif time.time() - ai_start_ts > AI_TIME_BUDGET_SEC:
            print(f"  -> {race_key} 達到 7 分鐘保底時限，先保留真實馬名供網頁一鍵重算")
            fetched_races[race_key] = build_fallback_race(info, "已保留真實排位，請於網頁按一鍵重算")
        else:
            try:
                plan = analyze_race_with_ai(
                    client=client,
                    primary_model=primary_model,
                    race_info=info,
                    weather=state.get("weather", {}),
                    track_bias=live_bias,
                )
                fetched_races[race_key] = plan
                print(f"  -> {race_key} AI 心水、場地檔位分析同 7 大彩池生成完成")
            except Exception as e:
                print(f"  -> {race_key} AI 暫時限速：{e}")
                fetched_races[race_key] = build_fallback_race(info, str(e)[:80])
            time.sleep(1)

    now_str = datetime.now(HKT).strftime("%Y-%m-%d %H:%M HKT")
    state["date"] = meeting_meta["date"]
    state["venue"] = meeting_meta["venue"]
    state["course"] = meeting_meta["course"]
    state["last_updated"] = now_str
    state["weather"]["district"] = "灣仔" if "快活谷" in meeting_meta["venue"] else "沙田"
    state["races"] = fetched_races

    STATE_PATH.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"大功告成！已寫入全日 {len(fetched_races)} 場真實賽事、馬名及場地偏差分析。")

    send_push(
        title=f"🏇 {meeting_meta['date']} 全日 {len(fetched_races)} 場真實心水已更新",
        message=f"{meeting_meta['venue']}｜已統計 {live_bias['sample_races']} 場實戰偏差｜點擊查看全日 R1–R{len(fetched_races)}",
        priority=4,
    )


if __name__ == "__main__":
    main()
