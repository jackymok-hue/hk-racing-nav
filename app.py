import base64
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import requests
import streamlit as st

from bots.ai_analyzer import (
    analyze_horse_media,
    generate_full_race_plan,
    parse_hkjc_racecard,
)
from bots.history_db import (
    add_race_record,
    format_profile_for_ai,
    get_all_horses,
    get_horse_profile,
    init_db,
    save_trackwork_log,
)

st.set_page_config(page_title="香港賽馬日導航", page_icon="🏇", layout="wide")
init_db()
HKT = timezone(timedelta(hours=8))

# --- 1. 登入密碼保護 ---
if "authenticated" not in st.session_state:
    st.session_state.authenticated = False

app_pwd = st.secrets.get("APP_PASSWORD", "")
if app_pwd and not st.session_state.authenticated:
    st.title("🏇 香港賽馬分析導航")
    pwd = st.text_input("請輸入存取密碼", type="password")
    if st.button("登入", type="primary"):
        if pwd == app_pwd:
            st.session_state.authenticated = True
            st.rerun()
        else:
            st.error("密碼唔啱，請再試一次。")
    st.stop()


def get_gh_creds() -> tuple[str, str]:
    return st.secrets.get("GITHUB_TOKEN", "").strip(), st.secrets.get("GITHUB_REPO", "").strip()


@st.cache_data(ttl=60)
def load_state() -> dict:
    gh_token, gh_repo = get_gh_creds()
    if gh_token and gh_repo:
        try:
            api_url = f"https://api.github.com/repos/{gh_repo}/contents/data/raceday_state.json"
            resp = requests.get(
                api_url,
                headers={"Authorization": f"Bearer {gh_token}", "Accept": "application/vnd.github+json"},
                params={"ref": "main"},
                timeout=15,
            )
            if resp.status_code == 200:
                return json.loads(base64.b64decode(resp.json()["content"]).decode("utf-8"))
        except Exception:
            pass
    return json.loads(Path("data/raceday_state.json").read_text(encoding="utf-8"))


def persist_state(new_state: dict, commit_msg: str) -> bool:
    new_state["last_updated"] = datetime.now(HKT).strftime("%Y-%m-%d %H:%M HKT")
    gh_token, gh_repo = get_gh_creds()
    if gh_token and gh_repo:
        api_url = f"https://api.github.com/repos/{gh_repo}/contents/data/raceday_state.json"
        headers = {"Authorization": f"Bearer {gh_token}", "Accept": "application/vnd.github+json"}
        get_resp = requests.get(api_url, headers=headers, params={"ref": "main"}, timeout=15)
        sha = get_resp.json().get("sha") if get_resp.status_code == 200 else None
        content_b64 = base64.b64encode(
            (json.dumps(new_state, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        ).decode("utf-8")
        payload = {"message": commit_msg, "content": content_b64, "branch": "main"}
        if sha:
            payload["sha"] = sha
        put_resp = requests.put(api_url, headers=headers, json=payload, timeout=20)
        if put_resp.status_code not in (200, 201):
            raise RuntimeError(f"寫入 GitHub 失敗 ({put_resp.status_code})")
        st.cache_data.clear()
        return True
    Path("data/raceday_state.json").write_text(
        json.dumps(new_state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    st.cache_data.clear()
    return False


state = load_state()

# --- 左側欄設定 ---
with st.sidebar:
    st.header("⚙️ AI 模型設定")
    model_choice = st.selectbox(
        "選擇 OpenRouter 模型",
        [
            "google/gemini-2.0-flash-exp:free",
            "google/gemini-2.5-flash",
            "openrouter/free",
            "自訂模型名稱",
        ],
    )
    active_model = (
        st.text_input("貼上 OpenRouter Model ID", value="google/gemini-2.5-flash")
        if model_choice == "自訂模型名稱"
        else model_choice
    )
    gh_token_check, gh_repo_check = get_gh_creds()
    if gh_token_check and gh_repo_check:
        st.success("✅ GitHub 永久存檔已連線")
    else:
        st.info("ℹ️ 提示：GitHub Actions 會自動更新全部場次到網頁。")

# --- 2. 頂部標題與實時場地偏差列 ---
all_races = state.get("races", {})
race_keys = sorted(
    all_races.keys(),
    key=lambda x: int(x[1:]) if x.startswith("R") and x[1:].isdigit() else 99,
)

col_title, col_btn = st.columns([4, 1])
with col_btn:
    if st.button("🔄 立即刷新數據", use_container_width=True):
        st.cache_data.clear()
        st.rerun()

with col_title:
    st.title(f"🏇 賽馬日導航｜{state['date']}（共 {len(race_keys)} 場）")
    st.caption(f"{state['venue']} ・ {state['course']} ・ 最後更新：{state.get('last_updated', '-')}")

tb = state.get("track_bias", {})
m1, m2, m3, m4 = st.columns(4)
m1.metric("場地掛牌", state["weather"]["going"])
m2.metric("過去 1 小時雨量", f"{state['weather']['rainfall_1h_mm']} mm")
m3.metric("已統計今日實戰", f"{tb.get('sample_races', 0)} 場")
m4.metric("跑線傾向", tb.get("lane_bias", "待觀察"))

if state["weather"].get("rain_alert"):
    st.warning("🌧️ 天文台錄得實時降雨，已觸發濕地修正機制。")

st.info(
    f"**🧭 場地偏差與檔位優勢總覽（樣本：{tb.get('sample_races', 0)} 場）**\n\n"
    f"- **檔位優勢**：{tb.get('draw_bias', '待統計')}\n"
    f"- **步速跑法**：{tb.get('pace_bias', '待觀察')}\n"
    f"- **簡報**：{tb.get('notes', '-')}"
)

# 透明展示今日已跑場次嘅真實賽果、檔位同走位，讓你一眼驗證 AI 嘅分析依據
completed_races = tb.get("completed_races", [])
if completed_races:
    with st.expander(f"📊 查看今日已跑 {len(completed_races)} 場實戰賽果（檔位與沿途走位依據）", expanded=False):
        for cr in completed_races:
            st.markdown(f"- **{cr['race']}**（{cr['going']}）：{cr['result']}")

with st.expander("📈 手動補充／微調當日場地偏差", expanded=False):
    with st.form("bias_update_form"):
        b1, b2, b3, b4 = st.columns(4)
        new_going = b1.selectbox("最新掛牌", ["好地", "好至快", "好至黏", "黏地", "軟地", "泥地好地"])
        new_samples = b2.number_input("已觀察場數", min_value=0, max_value=11, value=int(tb.get("sample_races", 0)))
        new_pace = b3.selectbox("步速偏差", ["待開跑觀察", "利前置放頭", "均勢（正常）", "利後上追趕"])
        new_lane = b4.selectbox("跑線偏差", ["待開跑觀察", "利貼內欄", "中疊較順", "外疊場地較快", "全場均勻"])
        new_draw = st.text_input("檔位優勢補充", value=tb.get("draw_bias", ""))
        new_notes = st.text_input("實戰偏差簡評", value=tb.get("notes", ""))
        if st.form_submit_button("💾 更新偏差", type="primary"):
            state["weather"]["going"] = new_going
            state["track_bias"].update(
                {
                    "sample_races": int(new_samples),
                    "pace_bias": new_pace,
                    "lane_bias": new_lane,
                    "draw_bias": new_draw.strip(),
                    "notes": new_notes.strip(),
                }
            )
            try:
                persist_state(state, f"Update track bias after {new_samples} races")
                st.success("已更新當日場地偏差！")
                st.rerun()
            except Exception as e:
                st.error(f"儲存失敗：{e}")

st.divider()

# --- 3. 四大分頁 ---
tab_all, tab_single, tab_hist, tab_media = st.tabs(
    ["📋 全日所有場次總覽", "🎯 單場心水與多彩池", "🐎 晨操與歷史數據庫", "🎬 試閘睇片 / 亮相圈 AI 分析"]
)

# === 分頁一：全日每一場一覽 ===
with tab_all:
    st.subheader(f"📋 {state['date']} {state['venue']} 全日 {len(race_keys)} 場心水總覽")
    if not race_keys:
        st.warning("暫時未有場次資料，請先去 GitHub Actions 執行「HKJC Real Racecard & Picks Auto Fetch」。")
    else:
        for rk in race_keys:
            r_data = all_races[rk]
            r_map = r_data.get("runners", {})
            with st.container(border=True):
                st.markdown(f"### {rk}｜{r_data.get('title', rk)} `預計步速：{r_data.get('expected_pace', '-')}`")
                if r_data.get("bias_draw_analysis"):
                    st.caption(f"🧭 偏差與檔位分析：{r_data['bias_draw_analysis']}")
                picks = r_data.get("top_picks", [])
                if picks:
                    pick_badges = " ｜ ".join(
                        f"**#{p['horse_no']} {r_map.get(str(p['horse_no']), p.get('name', ''))}** ({p.get('role', '')})"
                        for p in picks
                    )
                    st.markdown(f"🎯 心水：{pick_badges}")
                if r_data.get("betting_ref"):
                    st.caption(f"💰 策略：{r_data['betting_ref']}")

                details = r_data.get("runner_details", [])
                if details:
                    with st.expander(f"查看 {rk} 全部 {len(details)} 匹官方出賽馬名單"):
                        rows_md = [
                            f"- **#{d['horse_no']} {d['name']}**｜檔位 {d['draw']}｜負磅 {d['weight']}｜騎師：{d['jockey']}｜練馬師：{d['trainer']}｜近績：{d['form']}"
                            for d in details
                        ]
                        st.markdown("\n".join(rows_md))

# === 分頁二：單場詳細心水與 7 大彩池 ===
with tab_single:
    if race_keys:
        selected = st.radio("快速切換場次（點擊查看該場詳細彩池）", race_keys, horizontal=True)
        race = all_races[selected]
        runners_map = race.get("runners", {})

        h_left, h_right = st.columns([3, 1])
        h_left.subheader(f"{selected}｜{race.get('title', selected)}（預計步速：{race.get('expected_pace', '-')}）")

        if race.get("summary_text") and h_right.button("🤖 結合最新偏差重算今場", use_container_width=True):
            api_key = st.secrets.get("OPENROUTER_API_KEY", "").strip()
            if not api_key:
                st.error("未搵到 OPENROUTER_API_KEY。")
            else:
                completed_str = "；".join(f"{c['race']}:{c['result']}" for c in completed_races)
                race_ctx = (
                    f"{state['date']}｜{state['venue']} {state['course']}\n"
                    f"掛牌：{state['weather']['going']}｜雨量：{state['weather']['rainfall_1h_mm']}mm\n"
                    f"當日場地偏差（已跑{tb.get('sample_races', 0)}場）：步速 {tb.get('pace_bias')}｜跑線 {tb.get('lane_bias')}｜檔位 {tb.get('draw_bias')}\n"
                    f"詳細簡報：{tb.get('notes', '')}\n"
                    f"今日已跑賽果：{completed_str or '暫無'}"
                )
                with st.spinner(f"正在結合最新實戰偏差同檔位優勢重算 {selected}..."):
                    try:
                        updated = generate_full_race_plan(
                            api_key=api_key,
                            model_name=active_model,
                            race_title=race.get("title", selected),
                            race_context=race_ctx,
                            raw_racecard_text=race["summary_text"],
                            runners=runners_map,
                            extra_notes="請喺每隻馬嘅原因中明確交代檔位優勢同今日實戰場地偏差對佢嘅影響。",
                        )
                        updated["runner_details"] = race.get("runner_details", [])
                        updated["summary_text"] = race["summary_text"]
                        updated["bias_draw_analysis"] = (
                            f"已於 {datetime.now(HKT).strftime('%H:%M')} 結合最新實戰偏差重算（{tb.get('draw_bias', tb.get('notes', ''))}）。"
                        )
                        state["races"][selected] = updated
                        persist_state(state, f"Re-analyze {selected} with live bias")
                        st.success(f"{selected} 已結合最新場地偏差重算並更新！")
                        st.rerun()
                    except Exception as e:
                        st.error(f"重算失敗：{e}")

        if race.get("bias_draw_analysis"):
            st.warning(f"🧭 **今場場地偏差與檔位優勢拆解**：{race['bias_draw_analysis']}")

        for p in race.get("top_picks", []):
            official_name = runners_map.get(str(p["horse_no"]), p.get("name", "未核對馬名"))
            with st.container(border=True):
                st.markdown(
                    f"### #{p['horse_no']} {official_name} "
                    f"`{p['role']}` ｜ 綜合評分：**{p['score']}** ｜ 晨操：**{p.get('trackwork_grade', '-')}**"
                )
                st.write(p["reason"])

        st.markdown("### 💰 多彩池投注組合（全部鎖定真實馬號＋馬名）")
        pools = race.get("betting_pools", [])
        if pools:
            p_col1, p_col2 = st.columns(2)
            for idx, bp in enumerate(pools):
                target_col = p_col1 if idx % 2 == 0 else p_col2
                with target_col:
                    with st.container(border=True):
                        st.markdown(f"**{bp['pool']}** `{bp.get('strategy', '')}`")
                        st.markdown(f"👉 **{bp['selection_display']}**")
                        st.caption(f"思路：{bp.get('reason', '-')}")
                        if bp.get("flexi_tip"):
                            st.caption(f"💡 門檻／靈活玩：{bp['flexi_tip']}")
        else:
            st.info("呢一場未有彩池細項，可按右上角「🤖 結合最新偏差重算今場」即時生成。")

        if race.get("betting_ref"):
            st.success(f"📌 **本場總策略**：{race['betting_ref']}")

        if race.get("runner_details"):
            with st.expander(f"📋 查看 {selected} 完整出賽馬排位表（共 {len(race['runner_details'])} 匹）"):
                st.table(race["runner_details"])
    else:
        selected, race = None, None
        st.info("尚未載入任何場次。")

    with st.expander("🛠️ 後備工具：手動貼上馬會排位表補充／覆蓋場次", expanded=False):
        rc_c1, rc_c2 = st.columns([1, 3])
        new_race_code = rc_c1.text_input("場次代號", value=selected or "R1")
        new_race_title = rc_c2.text_input("場次資料", placeholder="例如：第1場｜第四班 1400米 沙田草地")
        raw_rc = st.text_area("貼上馬會排位表原文", height=120)
        parsed_runners = parse_hkjc_racecard(raw_rc) if raw_rc.strip() else {}
        if parsed_runners:
            st.success("已鎖定：" + " ｜ ".join(f"#{k} {v}" for k, v in sorted(parsed_runners.items(), key=lambda x: int(x[0]))))
        if st.button("🚀 生成並覆蓋該場", type="primary"):
            api_key = st.secrets.get("OPENROUTER_API_KEY", "").strip()
            if api_key and parsed_runners:
                code_key = new_race_code.strip().upper() or "R1"
                race_ctx = f"{state['date']}｜{state['venue']} {state['course']}｜{state['weather']['going']}｜{tb.get('notes', '')}"
                with st.spinner("正在生成..."):
                    new_plan = generate_full_race_plan(
                        api_key=api_key,
                        model_name=active_model,
                        race_title=new_race_title.strip() or code_key,
                        race_context=race_ctx,
                        raw_racecard_text=raw_rc,
                        runners=parsed_runners,
                    )
                    state["races"][code_key] = new_plan
                    persist_state(state, f"Manual update {code_key}")
                    st.rerun()

# === 分頁三：歷史數據庫 ===
with tab_hist:
    st.subheader("📊 SQLite 歷史數據庫查詢")
    horses = get_all_horses()
    query_horse = st.selectbox("揀一匹馬查看歷史統計與 AI 睇片記錄", horses) if horses else ""
    if query_horse:
        prof = get_horse_profile(query_horse)
        k1, k2, k3 = st.columns(3)
        k1.metric("數據庫出賽 / 勝出", f"{prof['total_starts']} 戰 {prof['wins']} 冠")
        k2.metric("入三甲率", f"{prof['top3_rate']}%")
        k3.metric("最近班次與路程", f"{prof['recent_class']}・{prof['recent_distance']}")
        st.markdown(f"**練馬師參考**：{prof['trainer_stat']}")
        if prof["last3_splits"]:
            st.markdown("**近三仗末段 400 米對比標準時間**：")
            for sp in prof["last3_splits"]:
                st.write(f"- {sp}")
        if prof["logs"]:
            st.markdown("#### 🧠 已保存嘅 AI 晨操／亮相圈分析記錄")
            for lg in prof["logs"]:
                tag = "🎬 晨操/試閘" if lg["mode"] == "trackwork" else "👀 亮相圈"
                with st.expander(f"{lg['log_time']}｜{tag}", expanded=False):
                    if lg["user_notes"]:
                        st.caption(f"備註：{lg['user_notes']}")
                    st.markdown(lg["ai_analysis"])

# === 分頁四：試閘睇片 / 亮相圈 AI 分析 ===
with tab_media:
    st.subheader("🎬 晨操／試閘短片 或 👀 臨場亮相圈 AI 分析")
    mode_label = st.radio(
        "揀分析模式",
        ["🎬 晨操 / 試閘狀態分析（支援短片或截圖）", "👀 臨場亮相圈狀態評估（支援截圖或現場筆記）"],
        horizontal=True,
    )
    mode_key = "trackwork" if mode_label.startswith("🎬") else "paddock"

    media_race_key = st.selectbox("所屬場次", race_keys) if race_keys else None
    media_race = all_races[media_race_key] if media_race_key else None
    race_runner_options = (
        [f"#{k} {v}" for k, v in sorted(media_race.get("runners", {}).items(), key=lambda x: int(x[0]))]
        if media_race
        else []
    )
    known_horses = race_runner_options + [h for h in get_all_horses() if h not in race_runner_options]

    h_col1, h_col2 = st.columns([2, 2])
    picked_horse = h_col1.selectbox("揀分析對象（附馬號及真實馬名）", ["（手動輸入新馬名）"] + known_horses)
    custom_horse = h_col2.text_input("或手動輸入馬號及馬名", placeholder="例如：#6 逍遙")
    target_horse = custom_horse.strip() if picked_horse == "（手動輸入新馬名）" else picked_horse

    note = st.text_area("輸入補充線索（晨操時間、試閘評語或亮相圈現場觀察）")
    media = st.file_uploader("上傳短片（MP4/MOV）或截圖（JPG/PNG）", type=["jpg", "jpeg", "png", "mp4", "mov"])

    if st.button("🤖 交俾 AI 專業拆解並記錄", type="primary", use_container_width=True):
        api_key = st.secrets.get("OPENROUTER_API_KEY", "").strip()
        if not api_key:
            st.error("未搵到 OPENROUTER_API_KEY。")
        elif not target_horse:
            st.error("請先揀馬或輸入馬名。")
        else:
            pure_name = target_horse.split(" ", 1)[1] if target_horse.startswith("#") and " " in target_horse else target_horse
            race_title_str = media_race["title"] if media_race else "賽日待定場次"
            race_context = (
                f"{state['date']}｜{state['venue']} {state['course']}｜{race_title_str}\n"
                f"掛牌：{state['weather']['going']}｜雨量：{state['weather']['rainfall_1h_mm']}mm\n"
                f"當日偏差：{tb.get('pace_bias')} / {tb.get('lane_bias')} / {tb.get('draw_bias')}"
            )
            hist_text = format_profile_for_ai(get_horse_profile(pure_name))
            with st.spinner("正在抽幀並交由 AI 分析..."):
                try:
                    result_md, img_cnt = analyze_horse_media(
                        api_key=api_key,
                        model_name=active_model,
                        mode=mode_key,
                        horse_name=target_horse,
                        race_context=race_context,
                        text_notes=note,
                        history_text=hist_text,
                        media_bytes=media.getvalue() if media else None,
                        media_filename=media.name if media else None,
                    )
                    save_trackwork_log(pure_name, mode_key, note, result_md)
                    st.success(f"分析完成！（已處理 {img_cnt} 張影像／關鍵格）")
                    st.markdown(result_md)
                except Exception as e:
                    st.error(f"AI 分析出錯：{e}")
