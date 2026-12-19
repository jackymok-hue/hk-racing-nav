import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import streamlit as st

from bots.ai_analyzer import (
    analyze_horse_media,
    generate_full_race_plan,
    parse_hkjc_racecard,
)
from bots.github_sync import load_state_from_github, save_state_to_github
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
            return load_state_from_github(gh_token, gh_repo)
        except Exception:
            pass
    return json.loads(Path("data/raceday_state.json").read_text(encoding="utf-8"))


def persist_state(new_state: dict, commit_msg: str) -> bool:
    """更新時間並永久同步寫回 GitHub。"""
    new_state["last_updated"] = datetime.now(HKT).strftime("%Y-%m-%d %H:%M HKT")
    gh_token, gh_repo = get_gh_creds()
    if gh_token and gh_repo:
        save_state_to_github(gh_token, gh_repo, new_state, commit_message=commit_msg)
        st.cache_data.clear()
        return True
    Path("data/raceday_state.json").write_text(
        json.dumps(new_state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    st.cache_data.clear()
    return False


def remove_sample_races(races_dict: dict) -> dict:
    """只要貼入真實馬會排位，即刻自動洗走舊有嘅示範馬匹。"""
    cleaned = {}
    for k, v in races_dict.items():
        title = str(v.get("title", ""))
        runner_names = "".join(str(x) for x in v.get("runners", {}).values())
        if "示範" in title or "示範馬匹" in runner_names:
            continue
        cleaned[k] = v
    return cleaned


state = load_state()

# --- 左側欄：AI 模型 ＋ 開新賽日（一鍵清空示範馬） ---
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
    )
    if model_choice == "自訂模型名稱":
        active_model = st.text_input("貼上 OpenRouter Model ID", value="google/gemini-2.5-flash")
    else:
        active_model = model_choice

    gh_token_check, gh_repo_check = get_gh_creds()
    if gh_token_check and gh_repo_check:
        st.success("✅ GitHub 永久存檔已連線")
    else:
        st.warning("⚠️ 未設 GITHUB_TOKEN（刷新後會還原）")

    st.divider()
    st.header("📅 開新賽日設定")
    with st.form("new_raceday_form"):
        nd_date = st.text_input("賽事日期", value=datetime.now(HKT).strftime("%Y-%m-%d"))
        nd_venue = st.selectbox("馬場", ["沙田 (ST)", "快活谷 (HV)"])
        nd_course = st.selectbox(
            "跑道移欄",
            ["草地 A 跑道", "草地 A+3 跑道", "草地 B 跑道", "草地 B+2 跑道", "草地 C 跑道", "草地 C+3 跑道", "全天候泥地跑道"],
        )
        nd_going = st.selectbox("賽前掛牌", ["好地", "好至快", "好至黏", "黏地", "軟地", "泥地好地"])
        clear_old = st.checkbox("同時清空舊場次及示範馬匹", value=True)
        if st.form_submit_button("💾 儲存賽日設定至 GitHub", use_container_width=True):
            state["date"] = nd_date.strip()
            state["venue"] = nd_venue
            state["course"] = nd_course
            state["weather"]["district"] = "灣仔" if "快活谷" in nd_venue else "沙田"
            state["weather"]["going"] = nd_going
            if clear_old:
                state["races"] = {}
                state["track_bias"] = {
                    "sample_races": 0,
                    "pace_bias": "待開跑觀察",
                    "lane_bias": "待開跑觀察",
                    "notes": f"賽前基準：{nd_venue} {nd_course}，開跑後隨實戰更新。",
                }
            try:
                persist_state(state, f"Init raceday {nd_date} {nd_venue}")
                st.success("已更新賽日並寫回 GitHub！")
                st.rerun()
            except Exception as e:
                st.error(f"儲存失敗：{e}")

# --- 2. 頂部標題與實時形勢列 ---
col_title, col_btn = st.columns([4, 1])
with col_btn:
    if st.button("🔄 立即刷新數據", use_container_width=True):
        st.cache_data.clear()
        st.rerun()

with col_title:
    st.title(f"🏇 賽馬日導航｜{state['date']}")
    st.caption(f"{state['venue']} ・ {state['course']} ・ 最後更新：{state.get('last_updated', '-')}")

m1, m2, m3, m4 = st.columns(4)
m1.metric("場地掛牌", state["weather"]["going"])
m2.metric("過去 1 小時雨量", f"{state['weather']['rainfall_1h_mm']} mm")
m3.metric("步速偏差", state["track_bias"]["pace_bias"])
m4.metric("跑線偏差", state["track_bias"]["lane_bias"])

if state["weather"].get("rain_alert"):
    st.warning("🌧️ 天文台錄得實時降雨，已觸發濕地修正機制。")
st.info(f"**場地偏差簡報（樣本：{state['track_bias']['sample_races']} 場）**：{state['track_bias']['notes']}")

# --- 3. 賽日即時更新場地偏差面板（永久寫回 GitHub） ---
with st.expander("📈 每場跑完更新當日場地偏差（自動永久同步 GitHub）", expanded=False):
    with st.form("bias_update_form"):
        b1, b2, b3, b4 = st.columns(4)
        new_going = b1.selectbox(
            "最新掛牌",
            ["好地", "好至快", "好至黏", "黏地", "軟地", "泥地好地"],
            index=0,
        )
        new_samples = b2.number_input("已觀察場數", min_value=0, max_value=11, value=int(state["track_bias"].get("sample_races", 0)))
        new_pace = b3.selectbox("步速偏差", ["待開跑觀察", "利前置放頭", "均勢（正常）", "利後上追趕"])
        new_lane = b4.selectbox("跑線偏差", ["待開跑觀察", "利貼內欄", "中疊較順", "外疊場地較快", "全場均勻"])
        new_notes = st.text_input("實戰偏差簡評", value=state["track_bias"].get("notes", ""))
        if st.form_submit_button("💾 更新偏差並永久存檔", type="primary"):
            state["weather"]["going"] = new_going
            state["track_bias"] = {
                "sample_races": int(new_samples),
                "pace_bias": new_pace,
                "lane_bias": new_lane,
                "notes": new_notes.strip(),
            }
            try:
                persist_state(state, f"Update track bias after {new_samples} races")
                st.success("已更新當日場地偏差並同步 GitHub！")
                st.rerun()
            except Exception as e:
                st.error(f"儲存失敗：{e}")

st.divider()

# --- 4. 場次選擇與三大功能分頁 ---
all_races = state.get("races", {})
race_keys = sorted(all_races.keys(), key=lambda x: int(x[1:]) if x.startswith("R") and x[1:].isdigit() else 99)

selected = st.selectbox("選擇已載入場次", race_keys) if race_keys else None
race = all_races[selected] if selected else None

tab1, tab2, tab3 = st.tabs(["🎯 心水與多彩池注碼", "🐎 晨操與歷史數據庫", "🎬 試閘睇片 / 亮相圈 AI 分析"])

with tab1:
    # 沒有真實場次或仲有示範馬時，自動展開貼表框方便即刻輸入真實馬會排位
    has_only_sample = (not race) or ("示範" in str(race.get("title", "")))
    with st.expander("📋 貼上馬會官方排位表 → 自動鎖定真實馬名並永久存檔至 GitHub", expanded=has_only_sample):
        st.caption(
            "直接喺香港賽馬會網站排位表全選複製該場資料並貼入下面；按下生成後會永久存返 GitHub，"
            "並自動清除示範馬匹，確保版面全數顯示馬會真實馬名。"
        )
        rc_c1, rc_c2 = st.columns([1, 3])
        default_code = f"R{len(race_keys) + 1}" if (race_keys and not has_only_sample) else "R1"
        new_race_code = rc_c1.text_input("場次代號", value=default_code, placeholder="R1 / R2 / R3")
        new_race_title = rc_c2.text_input("場次資料", placeholder="例如：第1場｜第四班 1400米 沙田草地")
        raw_rc = st.text_area(
            "貼上馬會排位表原文",
            height=150,
            placeholder="直接複製馬會官網排位表貼喺呢度...",
        )
        extra_rc_note = st.text_input("額外晨操／賠率／亮相圈備註（可留空）", placeholder="例：6號試泥閘好，臨場落飛至2.5倍")

        parsed_runners = parse_hkjc_racecard(raw_rc) if raw_rc.strip() else {}
        if parsed_runners:
            preview_str = " ｜ ".join(f"#{k} {v}" for k, v in sorted(parsed_runners.items(), key=lambda x: int(x[0])))
            st.success(f"✅ 已鎖定 {len(parsed_runners)} 匹真實馬匹：{preview_str}")
        elif raw_rc.strip():
            st.warning("未識別到「馬號＋中文馬名」，請確認每行以馬號（1–14）開頭並包含中文馬名。")

        if st.button("🚀 生成真實馬名心水＋全套彩池並永久存檔", type="primary", use_container_width=True):
            api_key = st.secrets.get("OPENROUTER_API_KEY", "").strip()
            if not api_key:
                st.error("未搵到 OPENROUTER_API_KEY，請檢查 Streamlit Secrets。")
            elif not parsed_runners:
                st.error("請先貼上馬會排位表，待上面綠色核對清單出現後再按生成。")
            else:
                code_key = new_race_code.strip().upper() or "R1"
                race_ctx = (
                    f"{state['date']}｜{state['venue']} {state['course']}\n"
                    f"掛牌：{state['weather']['going']}｜過去1小時雨量：{state['weather']['rainfall_1h_mm']}mm\n"
                    f"當日偏差：{state['track_bias']['pace_bias']} / {state['track_bias']['lane_bias']}（{state['track_bias']['notes']}）"
                )
                with st.spinner("正在核對真實馬名、分析步速、配搭多彩池並寫回 GitHub..."):
                    try:
                        new_plan = generate_full_race_plan(
                            api_key=api_key,
                            model_name=active_model,
                            race_title=new_race_title.strip() or f"{code_key} 馬會官方排位分析",
                            race_context=race_ctx,
                            raw_racecard_text=raw_rc,
                            runners=parsed_runners,
                            extra_notes=extra_rc_note,
                        )
                        cleaned_races = remove_sample_races(state.get("races", {}))
                        cleaned_races[code_key] = new_plan
                        state["races"] = cleaned_races
                        synced = persist_state(state, f"Save real race {code_key} picks & pools")
                        if synced:
                            st.success(f"✅ {code_key} 真實心水同多彩池已永久存檔至 GitHub！")
                        else:
                            st.warning(f"已生成 {code_key}，但尚未設定 GITHUB_TOKEN，請盡快補填以啟用永久同步。")
                        st.rerun()
                    except Exception as e:
                        st.error(f"生成或存檔失敗：{e}")

    if race:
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

        st.markdown("### 💰 多彩池投注組合參考（已鎖定真實馬號＋馬名）")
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
        if race.get("betting_ref"):
            st.success(f"📌 **本場總策略**：{race['betting_ref']}")
    else:
        st.info("目前未載入任何場次，請喺上方貼上馬會官方排位表即可開始生成真實心水。")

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
            f_date = c2.text_input("賽事日期", value=state["date"])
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

    race_runner_options = (
        [f"#{k} {v}" for k, v in sorted(race.get("runners", {}).items(), key=lambda x: int(x[0]))]
        if race
        else []
    )
    known_horses = race_runner_options + [h for h in get_all_horses() if h not in race_runner_options]

    h_col1, h_col2 = st.columns([2, 2])
    picked_horse = h_col1.selectbox("揀分析對象（附馬號及真實馬名）", ["（手動輸入新馬名）"] + known_horses)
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
            pure_name = target_horse.split(" ", 1)[1] if target_horse.startswith("#") and " " in target_horse else target_horse
            race_title_str = race["title"] if race else "賽日待定場次"
            race_context = (
                f"{state['date']}｜{state['venue']} {state['course']}｜{race_title_str}\n"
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
                        st.error("呢個免費模型暫時繁忙或已下架：請喺左邊側欄轉另一個模型，或去 openrouter.ai/models 複製最新免費視覺模型 ID。")
                    else:
                        st.error(f"AI 分析出錯：{err_msg}")
                           
