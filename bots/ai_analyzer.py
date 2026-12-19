import base64
import os
import tempfile
import cv2
from openai import OpenAI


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

            # 縮放至寬度不超過 768px，節省 Token 同時保持馬匹姿態清晰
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
            "請以精煉地道廣東話書面語作答，切忌空泛套話。如果提供咗多張影片連續截圖，"
            "請當作時間順序動作分解嚟觀察，並嚴格按以下 5 點輸出：\n"
            "1. **步幅與翻步**：出腳爽唔爽、步幅開揚度、有冇內閃／外閃或動作僵硬。\n"
            "2. **神色與火氣**：耳仔擺動、專注度、有冇搶口昂頭或神色呆滯。\n"
            "3. **直路轉腳與加速反應**：推騎反應、轉腳順唔順、係按實定要大力催策。\n"
            "4. **歷史數據對照**：對比佢嘅歷史贏馬操練模式同末段 400 米段速，今課反映狀態係向上、持平定回落。\n"
            "5. **晨操評級（A+ 至 D）與投注定位**：直接講值唔值得做膽、配腳定要避開。"
        )
    else:
        system_prompt = (
            "你係一位駐守沙田及跑馬地亮相圈 20 年嘅專業香港臨場評馬師。"
            "請以精煉地道廣東話書面語作答，結合當日場地偏差同馬匹歷史檔案，按以下 4 點評估：\n"
            "1. **神態與情緒**：有冇出大汗、躁動、起腳、頻頻擺尾，定係淡定專注有暗火。\n"
            "2. **馬身與毛色**：收身程度（肥／恰到好處／抽乾）、毛色光澤、肌肉線條。\n"
            "3. **步態與場地適應**：行圈步頭爽唔爽，配合今日實時天氣與跑道偏差係咪著數。\n"
            "4. **臨場評分修正（例如 +6 分 / 0 分 / -10 分）與最終注碼建議**：明確指出升格、維持定降級避開。"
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
