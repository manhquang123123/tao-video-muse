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
    "max_chars": "3000",            # chỉ lấy chừng này ký tự ĐẦU của transcript (đỡ tốn token)
    "confirm_delete": "1",          # hỏi lại trước khi xoá video (bỏ tick ở Cài đặt = xoá luôn)
    "use_thumb": "1",               # dùng thumbnail YouTube làm ảnh tham chiếu
    "yt_proxy": "",                 # proxy lấy transcript (trống = chạy thẳng)
    "rotation": "",                 # id tài khoản Muse luân phiên, cách nhau dấu phẩy (trống = Muse tự chọn)
    "rotation_next": "0",           # vị trí tài khoản kế tiếp trong vòng luân phiên
    "parallel": "3",                # số luồng: tối đa bấy nhiêu video (mỗi video 1 acc Muse khác nhau) chạy cùng lúc, 1–10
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
                "file", "thumb", "auto_retries", "pinned", "started_at")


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
    # Đánh dấu tài khoản Muse không tạo được video (hết lượt tuần, lỗi...). Còn hiệu lực tới until_ts.
    run("""CREATE TABLE IF NOT EXISTS account_marks (
        account_id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        note TEXT NOT NULL DEFAULT '',
        marked_at INTEGER NOT NULL,
        until_ts INTEGER NOT NULL)""")
    # Mỗi video xong ghi 1 dòng: để biết tài khoản nào đã làm bao nhiêu video trong 7 ngày.
    run("""CREATE TABLE IF NOT EXISTS account_uses (
        id INTEGER PRIMARY KEY,
        account_id TEXT NOT NULL,
        ts INTEGER NOT NULL)""")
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
        started_at INTEGER NOT NULL DEFAULT 0,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL)""")
    run("""CREATE TABLE IF NOT EXISTS agent_messages (
        id INTEGER PRIMARY KEY,
        role TEXT NOT NULL,
        content TEXT NOT NULL,
        created_at INTEGER NOT NULL)""")
    _migrate()


def _migrate():
    """Bổ sung cột còn thiếu cho CSDL tạo bởi bản cũ (không có thì mỗi lần gửi video sẽ lỗi và bị gửi lặp)."""
    have = {r["name"] for r in run("PRAGMA table_info(videos)", fetch=True)}
    if not have:
        return
    if "started_at" not in have:
        run("ALTER TABLE videos ADD COLUMN started_at INTEGER NOT NULL DEFAULT 0")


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


# ---------------- Tài khoản Muse: đánh dấu + số lần dùng ----------------

def mark_account(account_id, kind, note, hours):
    now = int(time.time())
    run("INSERT INTO account_marks (account_id, kind, note, marked_at, until_ts) VALUES (?,?,?,?,?)"
        " ON CONFLICT(account_id) DO UPDATE SET kind=excluded.kind, note=excluded.note,"
        " marked_at=excluded.marked_at, until_ts=excluded.until_ts",
        (account_id, kind, (note or "")[:300], now, now + int(hours * 3600)))


def clear_mark(account_id):
    run("DELETE FROM account_marks WHERE account_id = ?", (account_id,))


def list_marks():
    """Mọi đánh dấu (kể cả đã hết hạn, để người dùng còn thấy), khoá theo account_id."""
    return {r["account_id"]: r for r in run("SELECT * FROM account_marks", fetch=True)}


def add_use(account_id):
    run("INSERT INTO account_uses (account_id, ts) VALUES (?,?)", (account_id, int(time.time())))
    run("DELETE FROM account_uses WHERE ts < ?", (int(time.time()) - 60 * 86400,))


def uses_since(days=7):
    rows = run("SELECT account_id, COUNT(*) AS n FROM account_uses WHERE ts >= ? GROUP BY account_id",
               (int(time.time()) - days * 86400,), fetch=True)
    return {r["account_id"]: r["n"] for r in rows}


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
