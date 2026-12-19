import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

DB_PATH = Path("data/history.db")
HKT = timezone(timedelta(hours=8))


def get_conn():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS race_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                race_date TEXT NOT NULL,
                venue TEXT NOT NULL,
                course TEXT DEFAULT '',
                distance INTEGER NOT NULL,
                race_class TEXT DEFAULT '',
                horse_name TEXT NOT NULL,
                draw INTEGER DEFAULT 0,
                weight INTEGER DEFAULT 0,
                jockey TEXT DEFAULT '',
                trainer TEXT DEFAULT '',
                finish_pos INTEGER NOT NULL,
                final_400m_sec REAL,
                std_final_400m_sec REAL,
                running_pos TEXT DEFAULT '',
                going TEXT DEFAULT '好地',
                trackwork_pattern TEXT DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS trackwork_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                log_time TEXT NOT NULL,
                horse_name TEXT NOT NULL,
                mode TEXT NOT NULL,
                user_notes TEXT DEFAULT '',
                ai_analysis TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS postrace_reviews (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                race_date TEXT NOT NULL,
                venue TEXT NOT NULL,
                course TEXT DEFAULT '',
                bias_summary TEXT DEFAULT '',
                lessons_learned TEXT DEFAULT ''
            );
            """
        )

        # 如果資料庫暫時係空，先插入示範往績方便即時試用
        count = conn.execute("SELECT COUNT(*) FROM race_records").fetchone()[0]
        if count == 0:
            sample_rows = [
                ("2026-11-29", "沙田", "C+3", 1400, "第四班", "示範馬匹A", 3, 126, "潘頓", "蔡約翰", 1, 22.85, 23.20, "4-4-3-1", "好地", "賽前快跳3課＋試泥閘1次＋騎師親操"),
                ("2026-11-08", "沙田", "A", 1400, "第四班", "示範馬匹A", 8, 125, "潘頓", "蔡約翰", 2, 22.92, 23.15, "7-6-5-2", "好地", "賽前快跳2課＋拍跳1次"),
                ("2026-10-18", "沙田", "C", 1200, "第四班", "示範馬匹A", 11, 124, "田泰安", "蔡約翰", 5, 22.60, 22.90, "10-9-5", "好至快", "賽前快跳2課"),
                ("2026-11-22", "沙田", "B+2", 1400, "第三班", "示範馬匹B", 6, 118, "布文", "呂健威", 6, 23.10, 23.05, "5-5-6-6", "好地", "賽前快跳2課＋草閘1次"),
                ("2026-10-25", "沙田", "C+3", 1400, "第四班", "示範馬匹B", 2, 132, "布文", "呂健威", 1, 22.78, 23.20, "3-3-2-1", "好地", "賽前快跳3課＋拍跳1次"),
            ]
            conn.executemany(
                """
                INSERT INTO race_records (
                    race_date, venue, course, distance, race_class, horse_name,
                    draw, weight, jockey, trainer, finish_pos, final_400m_sec,
                    std_final_400m_sec, running_pos, going, trackwork_pattern
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                sample_rows,
            )


def add_race_record(rec: dict):
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO race_records (
                race_date, venue, course, distance, race_class, horse_name,
                draw, weight, jockey, trainer, finish_pos, final_400m_sec,
                std_final_400m_sec, running_pos, going, trackwork_pattern
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rec["race_date"], rec["venue"], rec["course"], int(rec["distance"]),
                rec["race_class"], rec["horse_name"].strip(), int(rec["draw"]),
                int(rec["weight"]), rec["jockey"], rec["trainer"], int(rec["finish_pos"]),
                rec["final_400m_sec"], rec["std_final_400m_sec"],
                rec["running_pos"], rec["going"], rec["trackwork_pattern"],
            ),
        )


def save_trackwork_log(horse_name: str, mode: str, user_notes: str, ai_analysis: str):
    now_str = datetime.now(HKT).strftime("%Y-%m-%d %H:%M HKT")
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO trackwork_logs (log_time, horse_name, mode, user_notes, ai_analysis)
            VALUES (?, ?, ?, ?, ?)
            """,
            (now_str, horse_name.strip(), mode, user_notes, ai_analysis),
        )


def get_all_horses() -> list[str]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT horse_name FROM (
                SELECT horse_name FROM race_records
                UNION
                SELECT horse_name FROM trackwork_logs
            ) ORDER BY horse_name
            """
        ).fetchall()
    return [r["horse_name"] for r in rows]


def get_horse_profile(horse_name: str) -> dict:
    with get_conn() as conn:
        runs = conn.execute(
            "SELECT * FROM race_records WHERE horse_name = ? ORDER BY race_date DESC",
            (horse_name,),
        ).fetchall()
        logs = conn.execute(
            "SELECT * FROM trackwork_logs WHERE horse_name = ? ORDER BY id DESC LIMIT 5",
            (horse_name,),
        ).fetchall()

    total = len(runs)
    wins = sum(1 for r in runs if r["finish_pos"] == 1)
    top3 = sum(1 for r in runs if 1 <= r["finish_pos"] <= 3)

    # 計算近三仗末段 400 米對比標準時間（負數代表快過標準，尾段越強）
    last3_splits = []
    for r in runs[:3]:
        if r["final_400m_sec"] and r["std_final_400m_sec"]:
            diff = round(r["final_400m_sec"] - r["std_final_400m_sec"], 2)
            sign = "+" if diff > 0 else ""
            last3_splits.append(f"{r['race_date']}({r['distance']}m 第{r['finish_pos']}名): {sign}{diff:.2f}s")

    win_patterns = [r["trackwork_pattern"] for r in runs if r["finish_pos"] == 1 and r["trackwork_pattern"]]

    # 統計最新練馬師喺數據庫嘅勝率
    trainer_name = runs[0]["trainer"] if runs else ""
    trainer_stat = "未有足夠數據"
    if trainer_name:
        with get_conn() as conn:
            t_rows = conn.execute(
                "SELECT finish_pos FROM race_records WHERE trainer = ?",
                (trainer_name,),
            ).fetchall()
        t_total = len(t_rows)
        t_wins = sum(1 for x in t_rows if x["finish_pos"] == 1)
        if t_total > 0:
            trainer_stat = f"{trainer_name}（數據庫 {t_total} 戰 {t_wins} 勝，勝率 {t_wins/t_total*100:.0f}%）"

    return {
        "horse_name": horse_name,
        "total_starts": total,
        "wins": wins,
        "top3": top3,
        "win_rate": round(wins / total * 100, 1) if total else 0.0,
        "top3_rate": round(top3 / total * 100, 1) if total else 0.0,
        "recent_class": runs[0]["race_class"] if runs else "未有記錄",
        "recent_distance": f"{runs[0]['venue']} {runs[0]['distance']}米" if runs else "未有記錄",
        "last3_splits": last3_splits,
        "win_patterns": win_patterns,
        "trainer_stat": trainer_stat,
        "runs": [dict(r) for r in runs],
        "logs": [dict(l) for l in logs],
    }


def format_profile_for_ai(profile: dict) -> str:
    if profile["total_starts"] == 0:
        return f"數據庫暫時未有「{profile['horse_name']}」嘅歷史往績，請主要按是次提供的影像及文字線索分析。"
    splits_txt = "；".join(profile["last3_splits"]) if profile["last3_splits"] else "暫無段速記錄"
    patterns_txt = " / ".join(profile["win_patterns"]) if profile["win_patterns"] else "暫無贏馬操練模式記錄"
    return (
        f"馬名：{profile['horse_name']}\n"
        f"- 歷史成績：{profile['total_starts']} 戰 {profile['wins']} 冠 {profile['top3']} 次入三甲（上名率 {profile['top3_rate']}%）\n"
        f"- 最近班次及路程：{profile['recent_class']}｜{profile['recent_distance']}\n"
        f"- 近三仗末段 400 米對比標準時間（負數為快過標準）：{splits_txt}\n"
        f"- 過往贏馬前操練模式：{patterns_txt}\n"
        f"- 練馬師參考：{profile['trainer_stat']}"
    )
