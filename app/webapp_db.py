"""Tầng dữ liệu SQLite (chỉ thư viện chuẩn) cho tool Tạo video Muse.

Bảng: videos (hàng đợi + thư viện video), settings, logs.
Mỗi lần gọi mở connection riêng + khoá chung, an toàn giữa web server và
luồng chạy nền."""

import os
import sqlite3
import threading
import time

import paths

DB_PATH = paths.data_path("webapp.db")
_LOCK = threading.RLock()
MAX_LOGS = 2000
MAX_AGENT_MESSAGES = 200

DEFAULTS = {
    "default_seconds": "10",        # thời lượng video (giây)
    "default_aspect": "9:16",       # 9:16 | 16:9
    "default_prompt": "",           # yêu cầu thêm gửi Muse cho mọi video
    "max_chars": "3000",            # lấy tối đa chừng này ký tự transcript
    "use_thumb": "1",               # dùng thumbnail YouTube làm ảnh tham chiếu
    "yt_proxy": "",                 # proxy lấy transcript (trống = chạy thẳng)
    "rotation": "",                 # id tài khoản Muse luân phiên, cách nhau dấu phẩy (trống = Muse tự chọn)
    "rotation_next": "0",           # vị trí tài khoản kế tiếp trong vòng luân phiên
    "auto_parallel": "1",           # số video chạy cùng lúc khi Muse tự chọn tài khoản
    "auto_retries": "2",            # số lần tự làm lại khi lỗi
    "paused": "0",                  # 1 = tạm dừng hàng đợi
    "gemini_api_key": "",
    "gemini_model": "gemini-3.5-flash-lite",
    "gemini_agent_enabled": "0",
    "gemini_agent_interval_hours": "6",
    "gemini_agent_last_run": "0",
    "tg_enabled": "0",
    "tg_bot_token": "",
    "tg_chat_id": "",
}

VIDEO_FIELDS = ("url", "video_id", "title", "seconds", "aspect", "prompt", "account_id",
                "account_label", "state", "job_id", "step", "progress", "error",
                "file", "thumb", "auto_retries", "pinned")


def run(sql, args=(), fetch=False):
    """Chạy 1 câu lệnh. fetch=True trả list dict, không thì lastrowid."""
    with _LOCK:
        conn = sqlite3.connect(DB_PATH, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            cur = conn.execute(sql, args)
            if fetch:
                return [dict(r) for r in cur.fetchall()]
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()


def init_db():
    os.makedirs(paths.DATA_DIR, exist_ok=True)
    run("CREATE TABLE IF NOT EXISTS settings ("
        " key TEXT PRIMARY KEY, value TEXT NOT NULL DEFAULT '')")
    run("CREATE TABLE IF NOT EXISTS logs (id INTEGER PRIMARY KEY,"
        " ts INTEGER NOT NULL, level TEXT NOT NULL, msg TEXT NOT NULL)")
    run("""CREATE TABLE IF NOT EXISTS videos (
        id INTEGER PRIMARY KEY,
        url TEXT NOT NULL,
        video_id TEXT NOT NULL DEFAULT '',
        title TEXT NOT NULL DEFAULT '',
        seconds INTEGER NOT NULL DEFAULT 10,
        aspect TEXT NOT NULL DEFAULT '9:16',
        prompt TEXT NOT NULL DEFAULT '',
        account_id TEXT NOT NULL DEFAULT '',
        account_label TEXT NOT NULL DEFAULT '',
        state TEXT NOT NULL DEFAULT 'waiting',
        job_id TEXT NOT NULL DEFAULT '',
        step TEXT NOT NULL DEFAULT '',
        progress INTEGER NOT NULL DEFAULT 0,
        error TEXT NOT NULL DEFAULT '',
        file TEXT NOT NULL DEFAULT '',
        thumb TEXT NOT NULL DEFAULT '',
        auto_retries INTEGER NOT NULL DEFAULT 0,
        pinned INTEGER NOT NULL DEFAULT 0,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL)""")
    run("""CREATE TABLE IF NOT EXISTS agent_messages (
        id INTEGER PRIMARY KEY,
        role TEXT NOT NULL,
        content TEXT NOT NULL,
        created_at INTEGER NOT NULL)""")


# ---------------- Cài đặt ----------------

def get_all_settings():
    out = dict(DEFAULTS)
    for r in run("SELECT key, value FROM settings", fetch=True):
        if r["key"] in DEFAULTS:
            out[r["key"]] = r["value"]
    return out


def set_settings(values):
    """Chỉ nhận khoá đã biết; để trống = về mặc định."""
    for key, value in values.items():
        if key not in DEFAULTS:
            continue
        if str(value).strip() == "":
            run("DELETE FROM settings WHERE key = ?", (key,))
        else:
            run("INSERT INTO settings (key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)))


# ---------------- Video ----------------

def add_video(**fields):
    now = int(time.time())
    values = {k: fields[k] for k in VIDEO_FIELDS if k in fields}
    cols = ", ".join(values)
    marks = ", ".join("?" * len(values))
    return run(f"INSERT INTO videos ({cols}, created_at, updated_at) VALUES ({marks}, ?, ?)",
               (*values.values(), now, now))


def get_video(video_id):
    rows = run("SELECT * FROM videos WHERE id = ?", (int(video_id),), fetch=True)
    return rows[0] if rows else None


def list_videos():
    return run("SELECT * FROM videos ORDER BY id DESC", fetch=True)


def update_video(video_id, **fields):
    values = {k: v for k, v in fields.items() if k in VIDEO_FIELDS}
    if not values:
        return
    sets = ", ".join(f"{k} = ?" for k in values)
    run(f"UPDATE videos SET {sets}, updated_at = ? WHERE id = ?",
        (*values.values(), int(time.time()), int(video_id)))


def delete_video(video_id):
    run("DELETE FROM videos WHERE id = ?", (int(video_id),))


# ---------------- Hội thoại AI Agent ----------------

def add_agent_message(role, content):
    run("INSERT INTO agent_messages (role, content, created_at) VALUES (?,?,?)",
        (role, content, int(time.time())))
    run("DELETE FROM agent_messages WHERE id NOT IN"
        " (SELECT id FROM agent_messages ORDER BY id DESC LIMIT ?)", (MAX_AGENT_MESSAGES,))


def list_agent_messages(limit=200):
    rows = run("SELECT * FROM agent_messages ORDER BY id DESC LIMIT ?", (limit,), fetch=True)
    return list(reversed(rows))


def clear_agent_messages():
    run("DELETE FROM agent_messages")


# ---------------- Nhật ký ----------------

def add_log(level, msg):
    msg = (msg or "").strip()
    if not msg:
        return
    last = run("INSERT INTO logs (ts, level, msg) VALUES (?,?,?)",
               (int(time.time()), level, msg))
    run("DELETE FROM logs WHERE id <= ?", (last - MAX_LOGS,))


def list_logs(limit=200):
    rows = run("SELECT * FROM logs ORDER BY id DESC LIMIT ?", (limit,), fetch=True)
    return rows[::-1]


def clear_logs():
    run("DELETE FROM logs")
