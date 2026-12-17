"""Hàng đợi tạo video Muse từ link YouTube.

Mỗi link: muse2api lấy thumbnail (ảnh tham chiếu) + transcript, nhờ Muse viết
kịch bản cảnh rồi tạo video (video dài hơn 10 giây thì ghép nhiều clip).
Tool này lo phần xếp hàng, chọn tài khoản Muse LUÂN PHIÊN, tải video về thư viện.

Trạng thái:
  waiting  chờ tới lượt (có tài khoản rảnh)
  making   muse2api đang làm
  done     xong, video nằm trong thư viện (data/videos)
  error    lỗi (bấm Làm lại)

Luân phiên: người dùng chọn một danh sách tài khoản Muse (theo thứ tự). Mỗi
tài khoản chỉ làm 1 video một lúc; video kế tiếp đi vào tài khoản rảnh tiếp theo
trong vòng. Tổng số video chạy cùng lúc không quá `parallel` (mặc định 3, 1–10). Không có
tài khoản nào thì để Muse tự chọn tài khoản.
"""

import os
import re
import threading
import time
from urllib.parse import quote

import requests

import muse2api_link
import paths
import webapp_db as db

VIDEO_DIR = os.path.join(paths.DATA_DIR, "videos")
THUMB_DIR = os.path.join(paths.DATA_DIR, "thumbs")
POLL_SECONDS = 6
SECONDS_CHOICES = (5, 10, 15, 20, 30)
ASPECTS = ("9:16", "16:9")
MAX_LINKS = 200
YT_ID_RE = re.compile(r"(?:v=|/shorts/|youtu\.be/|/embed/|/live/)([A-Za-z0-9_-]{11})")

_wake = threading.Event()
_thread = None


# ---------------- Link ----------------

def youtube_id(url):
    m = YT_ID_RE.search(url or "")
    return m.group(1) if m else ""


def parse_links(text):
    """Mỗi dòng 1 link YouTube. Trả về (danh sách (url, id), danh sách dòng sai)."""
    out, bad, seen = [], [], set()
    for line in str(text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        vid = youtube_id(line)
        if not vid:
            bad.append(line[:80])
        elif (line, vid) not in seen:
            seen.add((line, vid))
            out.append((line, vid))
    return out, bad


# ---------------- Gọi muse2api ----------------

def _api(method, path, timeout=60, **kw):
    _folder, port, key = muse2api_link._conn()
    return muse2api_link._session.request(
        method, muse2api_link._base(port) + path,
        headers=muse2api_link._headers(key), timeout=timeout, **kw)


def muse_accounts():
    """Tài khoản Muse (có id để ghim): [{id, label, enabled, ok, note}]."""
    resp = _api("GET", "/admin/accounts", timeout=10)
    if resp.status_code != 200:
        raise ValueError(muse2api_link._error_text(resp))
    out = []
    for a in resp.json().get("accounts", []):
        label = str(a.get("label") or a["id"])
        n = len(out) + 1
        out.append({"id": a["id"], "n": n,
                    "label": f"#{n} {label}",         # đầy đủ để phân biệt các acc (chỉ hiện trên máy bạn)
                    "label_masked": f"#{n} " + re.sub(r"(?<=^..)[^@]*(?=@)", "***", label),   # gửi cho Gemini
                    "enabled": bool(a.get("enabled", True)),
                    "ok": a.get("ok"), "note": (a.get("note") or "")[:200]})
    return out


QUOTA_RE = re.compile(r"limit|quota|credit|exceed|too many|429|usage|hết lượt|hết lần|giới hạn|không đủ|insufficient|"
                      r"maximum|reached|used up", re.I)
LIMIT_HOURS = 7 * 24        # hết lượt tuần: bỏ qua tài khoản này 7 ngày (bấm "Bỏ đánh dấu" để dùng lại sớm)
ERROR_HOURS = 0.5           # lỗi khác: nghỉ 30 phút rồi thử lại


def account_state():
    """Mỗi tài khoản: đánh dấu còn hiệu lực + số video 7 ngày qua + ai đến lượt kế tiếp."""
    marks, uses = db.list_marks(), db.uses_since(7)
    now = time.time()
    rot = rotation_ids()
    out = []
    for a in muse_accounts():
        m = marks.get(a["id"])
        active = bool(m and m["until_ts"] > now)
        out.append({**a, "uses_7d": uses.get(a["id"], 0),
                    "mark": ({"kind": m["kind"], "note": m["note"], "marked_at": m["marked_at"],
                              "until_ts": m["until_ts"], "active": active} if m else None)})
    return out


def live_status():
    """Muse đang làm gì ngay lúc này (hỏi muse2api): kết nối chưa, mấy acc, video nào đang tạo, tới đâu."""
    st = muse2api_link.status()
    out = {"connected": bool(st["running"] and st["key_ok"] and not st["other_copy"]), "accounts": st["accounts"],
           "starting": st["starting"], "generating": [], "state": "disconnected"}
    if not out["connected"]:
        out["state"] = "starting" if st["starting"] else "disconnected"
        return out
    labels = {}
    try:
        labels = {a["id"]: a["label"] for a in muse_accounts()}
    except (ValueError, requests.RequestException):
        pass
    try:
        resp = _api("GET", "/admin/tasks", timeout=8)
        tasks = resp.json().get("tasks", []) if resp.status_code == 200 else []
    except (requests.RequestException, ValueError):
        tasks = []
    now = time.time()
    for t in tasks:
        if t.get("kind") == "video" and t.get("status") in ("processing", "queued", "pending", "running"):
            out["generating"].append({"status": t.get("status"), "progress": t.get("progress") or 0,
                                      "elapsed": int(now - (t.get("started_at") or t.get("created_at") or now)),
                                      "account": labels.get(t.get("account"), ""), "account_id": t.get("account") or ""})
    out["state"] = "generating" if out["generating"] else "idle"
    # Chữ trạng thái Muse tự hiện trên trang ("Connected", "is working", "Preparing video project"...).
    # Bản muse2api cũ chưa có đường này thì bỏ qua, giao diện dùng cách hiển thị dự phòng.
    out["muse_status"] = []
    try:
        resp = _api("GET", "/admin/muse-status", timeout=8)
        if resp.status_code == 200:
            out["muse_status"] = [p["status"] for p in resp.json().get("pages", []) if p.get("status")]
    except (requests.RequestException, ValueError):
        pass
    return out


def blocked_ids():
    now = time.time()
    return {i for i, m in db.list_marks().items() if m["until_ts"] > now}


def next_account_id():
    """Tài khoản sẽ nhận video kế tiếp theo vòng (bỏ qua tắt/lỗi/đã đánh dấu), để hiện trên giao diện."""
    try:
        accounts = {a["id"]: a for a in muse_accounts() if a["enabled"] and a["ok"] is not False}
    except (ValueError, requests.RequestException):
        return ""
    blocked = blocked_ids()
    allrot = effective_rotation(accounts)
    if not allrot:
        return ""
    try:
        pos = int(db.get_all_settings()["rotation_next"]) % len(allrot)
    except ValueError:
        pos = 0
    for k in range(len(allrot)):
        if allrot[(pos + k) % len(allrot)] not in blocked:
            return allrot[(pos + k) % len(allrot)]
    return ""


def effective_rotation(accounts):
    """Vòng luân phiên thật: danh sách do Gemini/người dùng đặt (nếu có), không thì MỌI tài khoản đang bật.
    accounts: {id: account} các tài khoản dùng được (bật, không lỗi)."""
    chosen = [i for i in rotation_ids() if i in accounts]
    return chosen if chosen else list(accounts)


def rotation_ids():
    s = db.get_all_settings()["rotation"]
    return [x for x in (p.strip() for p in s.split(",")) if x]


# ---------------- Thêm / xoá / làm lại ----------------

def add(links, seconds, aspect, prompt, account_id=""):
    """Thêm các link vào hàng đợi. Trả về (số đã thêm, dòng sai)."""
    parsed, bad = parse_links(links)
    if len(parsed) > MAX_LINKS:
        raise ValueError(f"tối đa {MAX_LINKS} link mỗi lần")
    seconds = int(seconds)
    if seconds not in SECONDS_CHOICES:
        raise ValueError("thời lượng phải là " + ", ".join(map(str, SECONDS_CHOICES)) + " giây")
    if aspect not in ASPECTS:
        raise ValueError("tỉ lệ phải là 9:16 hoặc 16:9")
    ids = []
    for url, vid in parsed:
        ids.append(db.add_video(url=url, video_id=vid, seconds=seconds, aspect=aspect,
                                prompt=(prompt or "").strip()[:30000], account_id=account_id or "",
                                pinned=1 if account_id else 0, step="Đang chờ tới lượt"))
    for i in ids:
        threading.Thread(target=_fetch_meta, args=(i,), daemon=True).start()
    if ids:
        _wake.set()
    return len(ids), bad


def _fetch_meta(video_id):
    """Tiêu đề + ảnh thumbnail để hiện trong danh sách (không ảnh hưởng việc tạo video)."""
    item = db.get_video(video_id)
    if not item:
        return
    vid = item["video_id"]
    title, thumb = "", ""
    try:
        r = requests.get("https://www.youtube.com/oembed", timeout=15,
                         params={"url": f"https://www.youtube.com/watch?v={vid}", "format": "json"})
        if r.ok:
            title = str(r.json().get("title") or "")[:300]
    except (requests.RequestException, ValueError):
        pass
    try:
        os.makedirs(THUMB_DIR, exist_ok=True)
        for name in ("maxresdefault", "hqdefault"):
            r = requests.get(f"https://i.ytimg.com/vi/{vid}/{name}.jpg", timeout=15)
            if r.status_code == 200 and len(r.content) > 5000:
                path = os.path.join(THUMB_DIR, f"{vid}.jpg")
                with open(path, "wb") as f:
                    f.write(r.content)
                thumb = f"{vid}.jpg"
                break
    except (requests.RequestException, OSError):
        pass
    if db.get_video(video_id):
        db.update_video(video_id, title=title, thumb=thumb)


def _drop_job(job_id):
    if not job_id:
        return
    try:
        _api("DELETE", f"/studio/jobs/{job_id}", timeout=10)
    except requests.RequestException:
        pass    # muse2api đang tắt hoặc job còn chạy: vô hại


def _drop_file(name):
    if name:
        path = os.path.join(VIDEO_DIR, os.path.basename(name))
        if os.path.isfile(path):
            try:
                os.remove(path)
            except OSError:
                pass


def remake(item):
    _drop_job(item["job_id"])
    _drop_file(item["file"])
    db.update_video(item["id"], state="waiting", job_id="", step="Đang chờ tới lượt",
                    progress=0, error="", file="", auto_retries=0, account_label="",
                    account_id=item["account_id"] if item["pinned"] else "")
    _wake.set()


def delete(item):
    _drop_job(item["job_id"])
    _drop_file(item["file"])
    db.delete_video(item["id"])


# ---------------- Vòng xử lý ----------------

def _submit(item, account_id, account_label):
    s = db.get_all_settings()
    prompt = (item["prompt"] or "").strip() or s["default_prompt"].strip()
    opts = {"seconds": item["seconds"], "aspect": item["aspect"], "prompt": prompt,
            "max_chars": int(s["max_chars"] or 3000), "use_thumb": s["use_thumb"] == "1"}
    if s["yt_proxy"].strip():
        opts["proxy"] = s["yt_proxy"].strip()
    if account_id:
        opts["account_id"] = account_id
    resp = _api("POST", "/studio/jobs", timeout=60,
                json={"parts": ["video"], "urls": item["url"], "opts": opts})
    if resp.status_code != 200:
        return _fail(item, muse2api_link._error_text(resp))
    data = resp.json()
    if not data.get("jobs"):
        return _fail(item, "; ".join(data.get("errors") or []) or "muse2api không nhận link")
    fields = dict(state="making", job_id=data["jobs"][0]["id"], account_id=account_id,
                  account_label=account_label, step="Đã gửi cho Muse", progress=2, error="")
    try:
        db.update_video(item["id"], started_at=int(time.time()), **fields)
    except Exception:   # CSDL thiếu cột...: vẫn phải ghi nhận đã gửi, nếu không sẽ gửi lặp mỗi 6 giây
        db.update_video(item["id"], **fields)
    db.add_log("info", f"Video #{item['id']} gửi Muse"
               + (f" (tài khoản {account_label})" if account_label else " (Muse tự chọn tài khoản)") + ".")


def _download(item, filename):
    os.makedirs(VIDEO_DIR, exist_ok=True)
    base = f"{item['video_id']}_{item['id']}_{int(time.time())}.mp4"
    dest = os.path.join(VIDEO_DIR, base)
    tmp = dest + ".tmp"
    try:
        with _api("GET", "/v1/media/" + quote(filename), timeout=600, stream=True) as resp:
            if resp.status_code != 200:
                raise RuntimeError(f"tải video lỗi HTTP {resp.status_code}")
            with open(tmp, "wb") as f:
                for chunk in resp.iter_content(1 << 20):
                    f.write(chunk)
        if not os.path.getsize(tmp):
            raise RuntimeError("video tải về bị rỗng")
        os.replace(tmp, dest)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return base


def _finish(item, job):
    filename = (job.get("result") or {}).get("filename")
    if not filename:
        return _fail(item, "muse2api báo xong nhưng không có file video")
    db.update_video(item["id"], step="Đang tải video về", progress=96)
    name = _download(item, filename)
    if db.get_video(item["id"]) is None:        # bị xoá trong lúc tải
        return _drop_file(name)
    db.update_video(item["id"], state="done", file=name, step="Xong", progress=100, error="")
    if item["account_id"]:
        db.add_use(item["account_id"])
    db.add_log("info", f"Video #{item['id']} đã xong.")


MAX_AUTO_RETRIES_CAP = 5


def videos_rotation_size():
    try:
        accounts = {a["id"]: a for a in muse_accounts() if a["enabled"] and a["ok"] is not False}
    except (ValueError, requests.RequestException):
        accounts = {}
    return effective_rotation(accounts)


def _fail(item, err_text, mark=True):
    """Lỗi: đánh dấu tài khoản đã làm (nếu có), rồi tự gửi lại bằng tài khoản khác vài lần trước khi báo lỗi."""
    try:
        limit = min(MAX_AUTO_RETRIES_CAP, max(0, int(db.get_all_settings()["auto_retries"])))
    except ValueError:
        limit = 2
    acc = item["account_id"]
    if acc and mark:
        quota = bool(QUOTA_RE.search(err_text or ""))
        db.mark_account(acc, "limit" if quota else "error", f"video #{item['id']}: {err_text[:200]}",
                        LIMIT_HOURS if quota else ERROR_HOURS)
        label = item["account_label"] or acc
        db.add_log("warn", f"Tài khoản {label} bị đánh dấu "
                   + ("HẾT LƯỢT (nghỉ 7 ngày)" if quota else "LỖI (nghỉ 30 phút)") + f": {err_text[:200]}")
        if not item["pinned"]:
            limit = max(limit, len(videos_rotation_size()))     # đủ lượt thử hết các tài khoản trong vòng
    tries = item["auto_retries"] or 0
    _drop_job(item["job_id"])
    if tries < limit:
        db.add_log("warn", f"Video #{item['id']}: {err_text[:300]} — tự làm lại ({tries + 1}/{limit}).")
        db.update_video(item["id"], state="waiting", job_id="", auto_retries=tries + 1, progress=0,
                        account_id=item["account_id"] if item["pinned"] else "",
                        step=f"Lỗi, tự làm lại lần {tries + 1}/{limit}", error="")
        return
    db.update_video(item["id"], state="error", error=err_text[:400], step="Lỗi")
    db.add_log("error", f"Video #{item['id']}: {err_text}")


def _poll_making(making):
    resp = _api("GET", "/studio/jobs")
    if resp.status_code != 200:
        raise RuntimeError(muse2api_link._error_text(resp))
    jobs = {j["id"]: j for j in resp.json().get("jobs", [])}
    for item in making:
        fresh = db.get_video(item["id"])
        if fresh is None or fresh["job_id"] != item["job_id"]:
            continue                     # vừa bị xoá / làm lại
        job = jobs.get(item["job_id"])
        try:
            if job is None:
                _fail(item, "Không còn thấy việc này trong muse2api", mark=False)
            elif job["status"] == "failed":
                _fail(item, f"Muse làm lỗi — {job.get('error') or 'không rõ lý do'}")
            elif job["status"] == "completed":
                _finish(item, job)
            else:
                db.update_video(item["id"], step=str(job.get("step") or "")[:200],
                                progress=min(95, int(job.get("progress") or 0)))
        except Exception as e:  # noqa: BLE001 - 1 video lỗi không chặn video khác
            _fail(item, str(e))


def _assign(waiting, making):
    """Gửi video chờ vào tài khoản rảnh. Video chọn tài khoản riêng thì đi đúng tài khoản đó;
    còn lại đi luân phiên theo vòng (hoặc Muse tự chọn nếu chưa đặt vòng)."""
    s = db.get_all_settings()
    try:
        accounts = {a["id"]: a for a in muse_accounts() if a["enabled"] and a["ok"] is not False}
    except (ValueError, requests.RequestException):
        accounts = {}
    blocked = blocked_ids()
    rotation = [(i, accounts[i]["label"]) for i in effective_rotation(accounts)]
    busy = {i["account_id"] for i in making if i["account_id"]}
    try:
        slots = max(1, min(10, int(s["parallel"]))) - len(making)    # còn mấy luồng trống
    except ValueError:
        slots = 3 - len(making)
    try:
        pos = int(s["rotation_next"]) % len(rotation) if rotation else 0
    except ValueError:
        pos = 0
    for item in waiting:
        if slots <= 0:
            break
        pin = item["account_id"] if item["pinned"] else ""
        if pin:
            if pin not in accounts or pin in blocked:
                db.update_video(item["id"], step="Tài khoản đã chọn đang tắt/bị đánh dấu — chờ")
            elif pin not in busy:
                _submit(item, pin, accounts[pin]["label"])
                busy.add(pin)
                slots -= 1
            continue
        if rotation:
            for k in range(len(rotation)):
                acc_id, label = rotation[(pos + k) % len(rotation)]
                if acc_id not in busy and acc_id not in blocked:
                    _submit(item, acc_id, label)
                    busy.add(acc_id)
                    slots -= 1
                    pos = (pos + k + 1) % len(rotation)
                    db.set_settings({"rotation_next": str(pos)})
                    break
            else:
                if all(i in blocked for i, _l in rotation):
                    db.update_video(item["id"], step="Mọi tài khoản trong vòng đang bị đánh dấu — chờ bạn bỏ đánh dấu")
        else:
            _submit(item, "", "")
            slots -= 1


def tick():
    todo = db.run("SELECT * FROM videos WHERE state IN ('waiting','making') ORDER BY id", fetch=True)
    if not todo:
        return
    making = [i for i in todo if i["state"] == "making"]
    waiting = [i for i in todo if i["state"] == "waiting"]
    if waiting or making:
        err = muse2api_link.ensure_running()
        if err:
            for item in todo:
                db.update_video(item["id"], step=f"Chờ muse2api: {err}"[:300])
            return
    if making:
        _poll_making(making)
        making = [i for i in db.run("SELECT * FROM videos WHERE state = 'making'", fetch=True)]
    if waiting and db.get_all_settings()["paused"] != "1":
        waiting = db.run("SELECT * FROM videos WHERE state = 'waiting' ORDER BY id", fetch=True)
        _assign(waiting, making)
    elif waiting:
        for item in waiting:
            db.update_video(item["id"], step="Hàng đợi đang tạm dừng")


def _loop():
    while True:
        try:
            tick()
        except Exception as e:  # noqa: BLE001 - luồng không được chết
            db.add_log("warn", f"Hàng đợi video: {e}")
        _wake.wait(POLL_SECONDS)
        _wake.clear()


def start():
    global _thread
    if _thread is None:
        _thread = threading.Thread(target=_loop, daemon=True, name="videos")
        _thread.start()


def wake():
    _wake.set()


def recover():
    """Mở lại tool: video đang 'making' từ lần trước chạy lại nếu job đã mất, còn thì cứ theo dõi tiếp."""
    # muse2api lưu job ra đĩa nên job_id cũ thường còn; _poll_making tự xử lý khi không thấy.
    return
