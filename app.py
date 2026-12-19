import json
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

# --- 左側 AI 模型設定欄 ---
with st.sidebar:
    st.header("⚙️ AI 模型設定")
    model_choice = st.selectbox(
        "選擇 OpenRouter 模型",
        [
            "google/gemini-2.0-flash-exp:free",
            "google/gemini-2.5-flash",
            "qwen/qwen2.5-vl-72b-instruct:free",
            "自訂模型名稱",
        ],
        help="帶 :free 尾段為免費額度模型；如已於 OpenRouter 充值，建議揀 google/gemini-2.5-flash 最穩定。",
    )
    if model_choice == "自訂模型名稱":
        active_model = st.text_input("貼上 OpenRouter Model ID", value="google/gemini-2.5-flash")
    else:
        active_model = model_choice
    st.caption(f"目前使用：`{active_model}`")


# --- 2. 讀取賽日最新狀態 ---
@st.cache_data(ttl=60)
def load_state():
    gh_token = st.secrets.get("GITHUB_TOKEN", "")
    gh_repo = st.secrets.get("GITHUB_REPO", "")
    if gh_token and gh_repo:
        url = f"https://raw.githubusercontent.com/{gh_repo}/main/data/raceday_state.json"
        resp = requests.get(url, headers={"Authorization": f"token {gh_token}"}, timeout=10)
        if resp.status_code == 200:
            return resp.json()
    return json.loads(Path("data/raceday_state.json").read_text(encoding="utf-8"))


col_title, col_btn = st.columns([4, 1])
with col_btn:
    if st.button("🔄 立即刷新數據", use_container_width=True):
        st.cache_data.clear()
        st.rerun()

state = load_state()

if "live_races" not in st.session_state:
    st.session_state.live_races = {}

with col_title:
    st.title(f"🏇 賽馬日導航｜{state['date']}")
    st.caption(f"{state['venue']} ・ {state['course']} ・ 最後更新：{state.get('last_updated', '-')}")

# --- 3. 頂部實時形勢列 ---
m1, m2, m3, m4 = st.columns(4)
m1.metric("場地掛牌", state["weather"]["going"])
m2.metric("過去 1 小時雨量", f"{state['weather']['rainfall_1h_mm']} mm")
m3.metric("步速偏差", state["track_bias"]["pace_bias"])
m4.metric("跑線偏差", state["track_bias"]["lane_bias"])

if state["weather"].get("rain_alert"):
    st.warning("🌧️ 天文台錄得實時降雨，已觸發濕地修正機制。")
st.info(f"**場地偏差簡報（樣本：{state['track_bias']['sample_races']} 場）**：{state['track_bias']['notes']}")

st.divider()

# --- 4. 場次選擇（合併檔案資料同即時貼表生成嘅場次） ---
all_races = dict(state["races"])
all_races.update(st.session_state.live_races)
race_keys = list(all_races.keys())
selected = st.selectbox("選擇分析場次", race_keys)
race = all_races[selected]

tab1, tab2, tab3 = st.tabs(["🎯 心水與多彩池注碼", "🐎 晨操與歷史數據庫", "🎬 試閘睇片 / 亮相圈 AI 分析"])

with tab1:
    # --- A. 貼上馬會官方排位表即時生成（防資料出錯核心入口） ---
    with st.expander("📋 貼上馬會官方排位表 → AI 即時核對馬名並生成全套彩池心水", expanded=False):
        st.caption(
            "直接喺香港賽馬會排位表全選複製該場資料並貼入下面；系統會先鎖定「馬號 ⇄ 馬名」，"
            "確保心水同位置Q、三重彩、四重彩絕唔會對錯馬名或馬號。"
        )
        rc_c1, rc_c2 = st.columns([1, 3])
        new_race_code = rc_c1.text_input("場次代號", value=selected, placeholder="例如：R1 / R2")
        new_race_title = rc_c2.text_input("場次資料", value=race["title"], placeholder="例如：第1場｜第四班 1400米 沙田草地")
        raw_rc = st.text_area(
            "貼上馬會排位表原文",
            height=150,
            placeholder="直接複製馬會排位表貼喺呢度（例如：\n1  1  精算無雙  L438  135  蔡明紹  14  蔡約翰 ...\n2  2/5/2  星系之錶  L509  129  麥文堅  5  文家良 ...）",
        )
        extra_rc_note = st.text_input("額外臨場／賠率備註（可留空）", placeholder="例：6號臨場落飛至2.5倍，2號試泥閘好")

        parsed_runners = parse_hkjc_racecard(raw_rc) if raw_rc.strip() else {}
        if parsed_runners:
            preview_str = " ｜ ".join(f"#{k} {v}" for k, v in sorted(parsed_runners.items(), key=lambda x: int(x[0])))
            st.success(f"✅ 已成功核對 {len(parsed_runners)} 匹官方出賽馬：{preview_str}")
        elif raw_rc.strip():
            st.warning("暫時未識別到「馬號＋中文馬名」，請確認每行開頭係馬匹編號（1–14）並包含中文馬名。")

        if st.button("🚀 按官方排位生成心水＋全套彩池", type="primary", use_container_width=True):
            api_key = st.secrets.get("OPENROUTER_API_KEY", "").strip()
            if not api_key:
                st.error("未搵到 OPENROUTER_API_KEY，請檢查 Streamlit Secrets。")
            elif not parsed_runners:
                st.error("請先貼上包含馬號同中文馬名嘅馬會排位表，待核對清單出現後再按生成。")
            else:
                race_ctx = (
                    f"{state['date']}｜{state['venue']} {state['course']}\n"
                    f"掛牌：{state['weather']['going']}｜過去1小時雨量：{state['weather']['rainfall_1h_mm']}mm\n"
                    f"當日偏差：{state['track_bias']['pace_bias']} / {state['track_bias']['lane_bias']}（{state['track_bias']['notes']}）"
                )
                with st.spinner("正在按馬會官方排位推演步速、核對馬名及配搭多彩池組合..."):
                    try:
                        new_plan = generate_full_race_plan(
                            api_key=api_key,
                            model_name=active_model,
                            race_title=new_race_title.strip() or new_race_code,
                            race_context=race_ctx,
                            raw_racecard_text=raw_rc,
                            runners=parsed_runners,
                            extra_notes=extra_rc_note,
                        )
                        code_key = new_race_code.strip().upper() or selected
                        st.session_state.live_races[code_key] = new_plan
                        st.success(f"已完成 {code_key} 官方核對及全彩池分析！")
                        st.rerun()
                    except Exception as e:
                        st.error(f"生成失敗：{e}")

    # --- B. 核心心水馬匹（強制顯示 #馬號 馬名） ---
    st.subheader(f"{race['title']}｜預計步速：{race['expected_pace']}")
    runners_map = race.get("runners", {})

    for p in race.get("top_picks", []):
        official_name = runners_map.get(str(p["horse_no"]), p.get("name", "未核對馬名"))
        with st.container(border=True):
            st.markdown(
                f"### #{p['horse_no']} {official_name} "
                f"`{p['role']}` ｜ 綜合評分：**{p['score']}** ｜ 晨操：**{p.get('trackwork_grade', '-')}**"
            )
            st.write(p["reason"])

    # --- C. 多彩池投注組合（全部強制帶齊 #馬號 馬名） ---
    st.markdown("### 💰 多彩池投注組合參考（已鎖定馬號＋馬名）")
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
        st.info("呢一場未有細分彩池結構，請用上方「貼上馬會官方排位表」即時生成完整彩池組合。")

    if race.get("betting_ref"):
        st.success(f"📌 **本場總策略**：{race['betting_ref']}")

with tab2:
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
            st.markdown("**近三仗末段 400 米對比標準時間**（負數代表尾段快過標準）：")
            for sp in prof["last3_splits"]:
                st.write(f"- {sp}")
        if prof["win_patterns"]:
            st.markdown(f"**過往贏馬前操練模式**：{' ／ '.join(prof['win_patterns'])}")

        if prof["logs"]:
            st.markdown("#### 🧠 已保存嘅 AI 晨操／亮相圈分析記錄")
            for lg in prof["logs"]:
                tag = "🎬 晨操/試閘" if lg["mode"] == "trackwork" else "👀 亮相圈"
                with st.expander(f"{lg['log_time']}｜{tag}", expanded=False):
                    if lg["user_notes"]:
                        st.caption(f"備註：{lg['user_notes']}")
                    st.markdown(lg["ai_analysis"])

    st.divider()
    with st.expander("➕ 手動錄入新嘅馬匹歷史往績", expanded=False):
        with st.form("add_record_form", clear_on_submit=True):
            c1, c2, c3 = st.columns(3)
            f_horse = c1.text_input("馬名", placeholder="例如：精算無雙")
            f_date = c2.text_input("賽事日期", value="2026-12-20")
            f_venue = c3.selectbox("馬場", ["沙田", "快活谷"])

            c4, c5, c6 = st.columns(3)
            f_course = c4.text_input("跑道移欄", value="C+3")
            f_dist = c5.number_input("路程（米）", min_value=1000, max_value=2400, value=1400, step=100)
            f_class = c6.text_input("班次", value="第四班")

            c7, c8, c9 = st.columns(3)
            f_pos = c7.number_input("名次", min_value=1, max_value=14, value=1)
            f_draw = c8.number_input("檔位", min_value=1, max_value=14, value=5)
            f_wt = c9.number_input("負磅", min_value=105, max_value=138, value=126)

            c10, c11, c12 = st.columns(3)
            f_jockey = c10.text_input("騎師", placeholder="例如：潘頓")
            f_trainer = c11.text_input("練馬師", placeholder="例如：蔡約翰")
            f_going = c12.selectbox("場地掛牌", ["好地", "好至快", "好至黏", "黏地", "軟地", "泥地好地"])

            c13, c14 = st.columns(2)
            f_400 = c13.number_input("末段 400 米時間（秒）", value=22.90, step=0.05, format="%.2f")
            f_std400 = c14.number_input("標準末段時間（秒）", value=23.20, step=0.05, format="%.2f")

            f_run = st.text_input("沿途走位", placeholder="例如：4-4-3-1")
            f_tw = st.text_input("賽前操練模式", placeholder="例如：賽前快跳3課＋試泥閘1次＋騎師親操")

            if st.form_submit_button("💾 寫入歷史數據庫", type="primary"):
                if not f_horse.strip():
                    st.error("請先填寫馬名。")
                else:
                    add_race_record(
                        {
                            "race_date": f_date, "venue": f_venue, "course": f_course,
                            "distance": f_dist, "race_class": f_class, "horse_name": f_horse,
                            "draw": f_draw, "weight": f_wt, "jockey": f_jockey,
                            "trainer": f_trainer, "finish_pos": f_pos,
                            "final_400m_sec": f_400, "std_final_400m_sec": f_std400,
                            "running_pos": f_run, "going": f_going, "trackwork_pattern": f_tw,
                        }
                    )
                    st.success(f"已將「{f_horse}」往績寫入數據庫！")
                    st.rerun()

with tab3:
    st.subheader("🎬 晨操／試閘短片 或 👀 臨場亮相圈 AI 分析")
    mode_label = st.radio(
        "揀分析模式",
        ["🎬 晨操 / 試閘狀態分析（支援短片或截圖）", "👀 臨場亮相圈狀態評估（支援截圖或現場筆記）"],
        horizontal=True,
    )
    mode_key = "trackwork" if mode_label.startswith("🎬") else "paddock"

    # 優先提供今場官方排位馬號＋馬名揀選
    race_runner_options = [
        f"#{k} {v}" for k, v in sorted(race.get("runners", {}).items(), key=lambda x: int(x[0]))
    ]
    known_horses = race_runner_options + [h for h in get_all_horses() if h not in race_runner_options]

    h_col1, h_col2 = st.columns([2, 2])
    picked_horse = h_col1.selectbox("揀分析對象（附馬號及馬名）", ["（手動輸入新馬名）"] + known_horses)
    custom_horse = h_col2.text_input("或手動輸入馬號及馬名", placeholder="例如：#6 逍遙")
    target_horse = custom_horse.strip() if picked_horse == "（手動輸入新馬名）" else picked_horse

    note = st.text_area(
        "輸入補充線索（可貼上馬會晨操分段時間、試閘評語，或你嘅亮相圈觀察）",
        placeholder="例：12月15日快跳最後400米22.4秒，潘頓親操，試泥閘全程捉實走第2。",
    )
    media = st.file_uploader(
        "上傳試閘／晨操短片（建議 30 秒內 MP4/MOV）或 亮相圈截圖（JPG/PNG）",
        type=["jpg", "jpeg", "png", "mp4", "mov"],
    )

    if st.button("🤖 交俾 AI 專業拆解並記錄", type="primary", use_container_width=True):
        api_key = st.secrets.get("OPENROUTER_API_KEY", "").strip()
        if not api_key:
            st.error("未搵到 OPENROUTER_API_KEY，請檢查 Streamlit Secrets 設定。")
        elif not target_horse:
            st.error("請揀一匹馬或者輸入馬名。")
        else:
            # 抽純馬名去查歷史數據庫（移除前面 #6 ）
            pure_name = target_horse.split(" ", 1)[1] if target_horse.startswith("#") and " " in target_horse else target_horse
            race_context = (
                f"{state['date']}｜{state['venue']} {state['course']}｜{race['title']}\n"
                f"掛牌：{state['weather']['going']}｜過去1小時雨量：{state['weather']['rainfall_1h_mm']}mm\n"
                f"當日偏差：{state['track_bias']['pace_bias']} / {state['track_bias']['lane_bias']}（{state['track_bias']['notes']}）"
            )
            hist_text = format_profile_for_ai(get_horse_profile(pure_name))
            media_bytes = media.getvalue() if media else None
            media_name = media.name if media else None

            with st.spinner("正在抽幀並交由專業評馬 AI 分析，約需 10 至 20 秒..."):
                try:
                    result_md, img_cnt = analyze_horse_media(
                        api_key=api_key,
                        model_name=active_model,
                        mode=mode_key,
                        horse_name=target_horse,
                        race_context=race_context,
                        text_notes=note,
                        history_text=hist_text,
                        media_bytes=media_bytes,
                        media_filename=media_name,
                    )
                    save_trackwork_log(pure_name, mode_key, note, result_md)
                    st.success(f"分析完成！（已處理 {img_cnt} 張影像／影片關鍵格，並同步寫入歷史記錄）")
                    st.markdown(result_md)
                except Exception as e:
                    err_msg = str(e)
                    if "402" in err_msg:
                        st.error("OpenRouter 帳戶餘額不足：請喺左邊側欄改揀帶 `:free` 嘅免費模型，或於 OpenRouter 充值。")
                    elif "429" in err_msg or "404" in err_msg:
                        st.error("呢個免費模型暫時繁忙或已下架：請喺左邊側欄轉另一個模型，或去 openrouter.ai/models 複製一個最新免費視覺模型 ID 貼入「自訂模型名稱」。")
                    else:
                        st.error(f"AI 分析出錯：{err_msg}")
