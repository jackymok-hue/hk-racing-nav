import json
from pathlib import Path
import requests
import streamlit as st

st.set_page_config(page_title="香港賽馬日導航", page_icon="🏇", layout="wide")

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

# --- 2. 讀取賽日最新狀態（優先由 GitHub 拉最新檔，否則讀本地檔） ---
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

# --- 4. 場次導航與三大功能分頁 ---
race_keys = list(state["races"].keys())
selected = st.selectbox("選擇分析場次", race_keys)
race = state["races"][selected]

tab1, tab2, tab3 = st.tabs(["🎯 今場心水與注碼", "🐎 晨操與歷史數據", "👀 臨場亮相圈 / 試閘睇片"])

with tab1:
    st.subheader(f"{race['title']}｜預計步速：{race['expected_pace']}")
    for p in race["top_picks"]:
        with st.container(border=True):
            st.markdown(
                f"### #{p['horse_no']} {p['name']} "
                f"`{p['role']}` ｜ 綜合評分：**{p['score']}** ｜ 晨操：**{p.get('trackwork_grade', '-')}**"
            )
            st.write(p["reason"])
    st.success(f"💰 **投注參考**：{race['betting_ref']}")

with tab2:
    st.subheader(f"{selected} 重點馬匹晨操及歷史推敲")
    for p in race["top_picks"]:
        with st.expander(f"#{p['horse_no']} {p['name']}（晨操評級：{p.get('trackwork_grade', '-')}）", expanded=True):
            st.markdown(f"**晨操與試閘狀態**：{p.get('trackwork_note', '暫無記錄')}")
            st.markdown(f"**歷史往績與段速推敲**：{p.get('history_note', '暫無記錄')}")

with tab3:
    st.subheader("臨場輸入觀察或上傳短片／截圖")
    st.caption("階段三同四接駁 AI 後，呢度撳掣就會即時重算本場心水並同步存檔。")
    note = st.text_area("輸入亮相圈觀察（例：5號步頭爽朗毛色光澤，2號出大汗躁動）")
    media = st.file_uploader("上傳亮相圈截圖 或 晨操／試閘短片", type=["jpg", "jpeg", "png", "mp4", "mov"])
    if st.button("🤖 送交 AI 即時重算本場", type="primary", use_container_width=True):
        st.info("介面已就緒！下個階段會幫你寫好呢個按鈕背後嘅 AI 多模態分析程式。")
