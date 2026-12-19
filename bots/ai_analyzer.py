import base64
import json
import os
import re
import tempfile
import cv2
from openai import OpenAI


def parse_hkjc_racecard(raw_text: str) -> dict[str, str]:
    """
    從用戶直接複製自香港賽馬會排位表（或手動輸入）嘅文字中，
    精準抽出 {馬號: 馬名} 官方對照表，防止馬號與馬名對錯。
    支援格式例如：
    - 1  1  精算無雙  L438  135  蔡明紹 ...（直接複製馬會網頁）
    - 1 精算無雙
    """
    runners: dict[str, str] = {}
    for line in raw_text.splitlines():
        line = line.strip()
        if not line:
            continue
        # 匹配行首 1~14 號馬匹編號，並跳過近績數字/橫線，擷取第一個中文馬名
        m = re.match(r"^(\d{1,2})\b[^\u4e00-\u9fff]*([\u4e00-\u9fff]{2,6})", line)
        if not m:
            continue
        no_str, name = m.group(1), m.group(2).strip()
        no_int = int(no_str)
        if 1 <= no_int <= 14 and name not in {"馬匹編號", "馬名", "後備", "退出"}:
            runners[str(no_int)] = name
    return runners


def format_horse_tag(horse_no: int | str, runners: dict[str, str], fallback_name: str = "") -> str:
    """強制輸出 '#馬號 馬名' 格式，並優先以馬會官方排位對照表為準。"""
    key = str(horse_no).strip()
    official_name = runners.get(key) or fallback_name or "待核對馬名"
    return f"#{key} {official_name}"


def verify_and_format_race_plan(plan: dict, runners: dict[str, str]) -> dict:
    """用官方排位表強制覆寫 AI 輸出嘅馬名，確保每隻馬同每個彩池零誤差。"""
    # 1. 核對 top_picks
    clean_picks = []
    for p in plan.get("top_picks", []):
        no_str = str(p.get("horse_no", "")).strip()
        if not no_str.isdigit():
            continue
        official_name = runners.get(no_str, p.get("name", "未知馬名"))
        p["horse_no"] = int(no_str)
        p["name"] = official_name
        clean_picks.append(p)
    plan["top_picks"] = clean_picks

    # 2. 核對並重建所有彩池嘅「#馬號 馬名」顯示字串
    flexi_map = {
        "獨贏 / 位置": "每注最低 $10",
        "連贏 (Q)": "每注最低 $10",
        "位置Q (QP)": "每注最低 $10（頭三名任中兩隻即派彩）",
        "二重彩": "正常 $10；滿 $100 可靈活玩低至 $1",
        "單T": "正常 $10；滿 $100 可靈活玩低至 $1",
        "三重彩": "正常 $10；滿 $100 可靈活玩低至 $1",
        "四連環": "正常 $10；滿 $100 可靈活玩低至 $1",
        "四重彩": "正常 $10；滿 $24 即可靈活玩低至 $1",
    }

    clean_pools = []
    for item in plan.get("betting_pools", []):
        bankers = [str(x).strip() for x in item.get("bankers", []) if str(x).strip().isdigit()]
        legs = [str(x).strip() for x in item.get("legs", []) if str(x).strip().isdigit()]

        b_tags = [format_horse_tag(n, runners) for n in bankers]
        l_tags = [format_horse_tag(n, runners) for n in legs]

        if b_tags and l_tags:
            sel_text = f"膽：{'、'.join(b_tags)}  拖  {'、'.join(l_tags)}"
        elif b_tags:
            sel_text = f"主力：{'、'.join(b_tags)}"
        elif l_tags:
            sel_text = f"複式互串：{'、'.join(l_tags)}"
        else:
            sel_text = item.get("selection_display", "暫無建議組合")

        pool_name = item.get("pool", "其他彩池")
        item["bankers"] = [int(x) for x in bankers]
        item["legs"] = [int(x) for x in legs]
        item["selection_display"] = sel_text
        if not item.get("flexi_tip"):
            item["flexi_tip"] = flexi_map.get(pool_name, "請按馬會最新注額規則投注")
        clean_pools.append(item)

    plan["betting_pools"] = clean_pools
    plan["runners"] = runners
    return plan


def generate_full_race_plan(
    api_key: str,
    model_name: str,
    race_title: str,
    race_context: str,
    raw_racecard_text: str,
    runners: dict[str, str],
    extra_notes: str = "",
) -> dict:
    """根據馬會官方排位表生成全場心水＋多款投注彩池，並強制核對馬號與馬名。"""
    client = OpenAI(
        base_url="https://openrouter.ai/api/v1",
        api_key=api_key,
        default_headers={
            "HTTP-Referer": "https://hk-racing-nav.streamlit.app",
            "X-Title": "HK Racing Navigator",
        },
    )

    official_list_txt = "\n".join(f"#{k} {v}" for k, v in sorted(runners.items(), key=lambda x: int(x[0])))

    system_prompt = (
        "你係一位專業香港賽馬分析師。請根據用戶貼上嘅香港賽馬會官方排位表、當日場地偏差同天氣，"
        "提供嚴謹嘅步速推演、核心心水及多款香港賽馬會彩池投注參考。\n\n"
        "【嚴格防錯規則】\n"
        "1. 只能從官方核對清單揀馬，嚴禁自創馬名、嚴禁調亂馬號與馬名。\n"
        "2. 喺 reason 同 betting_ref 等任何文字中，每次提及馬匹必須同時寫出「#馬號 馬名」（例如 #6 逍遙），絕唔可以只寫馬號。\n"
        "3. 必須輸出純 JSON（唔好加任何解說文字），結構如下：\n"
        "{\n"
        '  "expected_pace": "快 / 正常 / 偏慢",\n'
        '  "top_picks": [\n'
        '    {"horse_no": 6, "name": "逍遙", "role": "重心膽 / 主要配腳 / 半冷配腳 / 冷腳伏兵", "score": 85, "trackwork_grade": "待補", "reason": "簡明原因（內含 #馬號 馬名）"}\n'
        "  ],\n"
        '  "betting_pools": [\n'
        '    {"pool": "獨贏 / 位置", "strategy": "主力單投", "bankers": [6], "legs": [], "reason": "..."},\n'
        '    {"pool": "連贏 (Q)", "strategy": "單膽拖腳", "bankers": [6], "legs": [2, 10], "reason": "..."},\n'
        '    {"pool": "位置Q (QP)", "strategy": "單膽拖腳", "bankers": [6], "legs": [2, 10, 11], "reason": "..."},\n'
        '    {"pool": "單T", "strategy": "單膽拖腳", "bankers": [6], "legs": [2, 10, 11], "reason": "..."},\n'
        '    {"pool": "三重彩", "strategy": "單膽複式拖", "bankers": [6], "legs": [2, 10, 11], "reason": "..."},\n'
        '    {"pool": "四連環", "strategy": "單膽拖腳", "bankers": [6], "legs": [2, 10, 11, 13], "reason": "..."},\n'
        '    {"pool": "四重彩", "strategy": "雙膽拖冷腳", "bankers": [6, 2], "legs": [10, 11, 13], "reason": "..."}\n'
        "  ],\n"
        '  "betting_ref": "一句總結全場策略（必須全數帶 #馬號 馬名；如屬大混戰可建議小注或跳過）"\n'
        "}"
    )

    user_prompt = (
        f"【場次】{race_title}\n"
        f"【當日形勢與天氣】\n{race_context}\n\n"
        f"【官方核對馬號與馬名清單（必須嚴格遵守）】\n{official_list_txt}\n\n"
        f"【完整排位表原文】\n{raw_racecard_text}\n\n"
        f"【用戶額外備註（賠率異動／晨操／亮相圈）】\n{extra_notes.strip() or '無'}"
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
    # 移除可能出現嘅 ```json ... ``` 包裝
    raw_out = re.sub(r"^```(?:json)?\s*", "", raw_out)
    raw_out = re.sub(r"\s*```$", "", raw_out)
    start_idx = raw_out.find("{")
    end_idx = raw_out.rfind("}")
    if start_idx == -1 or end_idx == -1:
        raise ValueError("AI 回覆格式並非有效 JSON，請再試一次或切換另一個模型。")

    parsed = json.loads(raw_out[start_idx : end_idx + 1])
    parsed["title"] = race_title
    return verify_and_format_race_plan(parsed, runners)


def extract_video_frames_b64(video_bytes: bytes, suffix: str = ".mp4", num_frames: int = 6) -> list[str]:
    """從晨操或試閘短片平均抽取關鍵動作畫面並轉為 Base64 JPEG。"""
    tmp_path = None
    frames_b64 = []
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            tmp.write(video_bytes)
            tmp_path = tmp.name

        cap = cv2.VideoCapture(tmp_path)
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))

        if total_frames <= 0:
            raise ValueError("無法讀取影片影格，請確認影片格式為常見 MP4 或 MOV。")

        start_f = int(total_frames * 0.08)
        end_f = max(start_f + 1, int(total_frames * 0.92))
        step = max(1, (end_f - start_f) // max(1, num_frames - 1))
        target_indices = [min(total_frames - 1, start_f + i * step) for i in range(num_frames)]

        for idx in sorted(set(target_indices)):
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue

            h, w = frame.shape[:2]
            if w > 768:
                new_h = int(h * (768 / w))
                frame = cv2.resize(frame, (768, new_h), interpolation=cv2.INTER_AREA)

            ok_enc, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
            if ok_enc:
                frames_b64.append(base64.b64encode(buf.tobytes()).decode("utf-8"))

        cap.release()
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)

    return frames_b64


def analyze_horse_media(
    api_key: str,
    model_name: str,
    mode: str,
    horse_name: str,
    race_context: str,
    text_notes: str,
    history_text: str,
    media_bytes: bytes | None = None,
    media_filename: str | None = None,
) -> tuple[str, int]:
    """呼叫 OpenRouter 視覺模型分析晨操短片、試閘片或亮相圈截圖。"""
    client = OpenAI(
        base_url="https://openrouter.ai/api/v1",
        api_key=api_key,
        default_headers={
            "HTTP-Referer": "https://hk-racing-nav.streamlit.app",
            "X-Title": "HK Racing Navigator",
        },
    )

    if mode == "trackwork":
        system_prompt = (
            "你係一位擁有 20 年香港賽馬會實戰經驗嘅專業晨操觀察員兼數據評馬師。"
            "每次提及任何馬匹必須同時標明「#馬號 馬名」（如有馬號），切忌只寫馬號。"
            "請以精煉地道廣東話書面語按以下 5 點輸出：\n"
            "1. **步幅與翻步**：出腳爽唔爽、步幅開揚度、有冇內閃／外閃或動作僵硬。\n"
            "2. **神色與火氣**：耳仔擺動、專注度、有冇搶口昂頭或神色呆滯。\n"
            "3. **直路轉腳與加速反應**：推騎反應、轉腳順唔順、係按實定要大力催策。\n"
            "4. **歷史數據對照**：對比佢嘅歷史贏馬操練模式同末段 400 米段速，今課反映狀態係向上、持平定回落。\n"
            "5. **晨操評級（A+ 至 D）與彩池定位**：明確指出適合做獨贏／連贏／位置Q 膽，定係三重彩／四重彩拖腳或避開。"
        )
    else:
        system_prompt = (
            "你係一位駐守沙田及跑馬地亮相圈 20 年嘅專業香港臨場評馬師。"
            "每次提及任何馬匹必須同時標明「#馬號 馬名」（如有馬號），切忌只寫馬號。"
            "請以精煉地道廣東話書面語結合當日場地偏差同歷史檔案，按以下 4 點評估：\n"
            "1. **神態與情緒**：有冇出大汗、躁動、起腳、頻頻擺尾，定係淡定專注有暗火。\n"
            "2. **馬身與毛色**：收身程度（肥／恰到好處／抽乾）、毛色光澤、肌肉線條。\n"
            "3. **步態與場地適應**：行圈步頭爽唔爽，配合今日實時天氣與跑道偏差係咪著數。\n"
            "4. **臨場評分修正（如 +6 分 / -10 分）與彩池調整**：明確指出喺位置Q、連贏、三重彩、四重彩中應升格做膽、留作配腳定剔走。"
        )

    user_text = (
        f"【分析目標】{horse_name}\n"
        f"【賽事及當日形勢】\n{race_context}\n\n"
        f"【SQLite 歷史數據庫檔案】\n{history_text}\n\n"
        f"【用戶補充文字觀察（晨操時間／試閘評語／亮相圈現場筆記）】\n"
        f"{text_notes.strip() if text_notes.strip() else '（無額外文字補充）'}"
    )

    content_parts = [{"type": "text", "text": user_text}]
    image_count = 0

    if media_bytes and media_filename:
        lower_name = media_filename.lower()
        if lower_name.endswith((".mp4", ".mov", ".m4v", ".avi")):
            suffix = os.path.splitext(lower_name)[1] or ".mp4"
            frames = extract_video_frames_b64(media_bytes, suffix=suffix, num_frames=6)
            for b64 in frames:
                content_parts.append(
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}
                )
            image_count = len(frames)
        else:
            mime = "image/png" if lower_name.endswith(".png") else "image/jpeg"
            b64 = base64.b64encode(media_bytes).decode("utf-8")
            content_parts.append(
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}
            )
            image_count = 1

    resp = client.chat.completions.create(
        model=model_name,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": content_parts},
        ],
        temperature=0.3,
    )
    return resp.choices[0].message.content, image_count
