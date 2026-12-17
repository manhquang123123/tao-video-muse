"""Tool Tạo video Muse: dán link YouTube -> Muse làm video (thumbnail + transcript).

Chạy:  py webapp.py    (hoặc Chay_WebAppWindows.bat)    rồi mở http://127.0.0.1:5260

API (JSON, chỉ gọi từ chính trang của tool):
  GET  /api/videos              POST /api/videos {links, seconds, aspect, prompt, account_id}
  POST /api/videos/<id>/retry   DELETE /api/videos/<id>   POST /api/videos/clear-done
  GET  /api/accounts            PUT /api/rotation {ids:[...]}   tài khoản Muse + vòng luân phiên
  GET/PUT /api/settings         GET/DELETE /api/logs
  GET  /api/muse2api            POST /api/muse2api/start | addmuse | museretry
Tệp:  GET /media/<file>.mp4 (xem/tải video, hỗ trợ tua)    GET /thumb/<id>.jpg
"""

import json
import os
import re
import sys
import threading
import webbrowser
import urllib.parse

import requests
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import agent_skills
import gemini_agent
import muse2api_link
import paths
import telegram_notify
import updater
import videos
import webapp_db as db

WEB_DIR = os.path.join(paths.APP_DIR, "web")
PORT_START = 5260      # khác tool bài text (5250), video mồi (5150), đăng bài (5050)
MAX_BODY = 1_000_000
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
MEDIA_RE = re.compile(r"/media/([\w.\-]+\.mp4)")
THUMB_RE = re.compile(r"/thumb/([\w\-]+\.jpg)")


class ApiError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message, self.status = message, status


def need_video(video_id):
    try:
        item = db.get_video(int(video_id))
    except (TypeError, ValueError):
        item = None
    if item is None:
        raise ApiError("không thấy video", status=404)
    return item


def public(item):
    """Bỏ thông tin không cần cho giao diện."""
    return {k: v for k, v in item.items() if k != "job_id"}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    # ---------------- Trả lời ----------------

    def _send(self, body, content_type, status=200, extra=()):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in extra:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, status=200):
        self._send(json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8", status)

    def _ok(self, **kw):
        self._json({"ok": True, **kw})

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            self.close_connection = True
            raise ApiError("dữ liệu gửi lên quá lớn", status=413)
        if length <= 0:
            return {}
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except ValueError:
            raise ApiError("body không phải JSON hợp lệ")
        if not isinstance(data, dict):
            raise ApiError("body JSON phải là object")
        return data

    # ---------------- Chặn gọi từ nơi khác ----------------

    def _guard(self, method):
        """Chỉ nhận lời gọi từ chính trang của tool (chống trang web lạ và DNS rebinding)."""
        host = (self.headers.get("Host") or "").strip().lower()
        if urlparse(f"//{host}").hostname not in LOCAL_HOSTS:
            raise ApiError("Host không hợp lệ", status=403)
        if method == "GET":
            return
        site = self.headers.get("Sec-Fetch-Site")
        origin = (self.headers.get("Origin") or "").lower()
        if not (site in ("same-origin", "none") if site else origin == f"http://{host}"):
            raise ApiError("chỉ gọi được từ chính trang của tool", status=403)

    def _dispatch(self, method):
        try:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            if not path.startswith("/api/"):
                return self._static(method, path)
            data = {} if method == "GET" else self._body()
            self._guard(method)
            query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
            self._api(method, path[4:], query, data)
        except ApiError as e:
            self._json({"ok": False, "error": e.message}, e.status)
        except ConnectionError:
            pass
        except Exception as e:  # noqa: BLE001 - trả lỗi gọn cho giao diện
            self._json({"ok": False, "error": f"lỗi server: {e}"}, 500)

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    # ---------------- Trang + tệp ----------------

    def _static(self, method, path):
        if method != "GET":
            self.close_connection = True
            raise ApiError("không có trang này", status=404)
        self._guard("GET")
        if path == "/":
            with open(os.path.join(WEB_DIR, "index.html"), "rb") as f:
                return self._send(f.read(), "text/html; charset=utf-8",
                                  extra=[("Cache-Control", "no-store")])
        m = MEDIA_RE.fullmatch(path)
        if m:
            return self._file(os.path.join(videos.VIDEO_DIR, m.group(1)), "video/mp4")
        m = THUMB_RE.fullmatch(path)
        if m:
            return self._file(os.path.join(videos.THUMB_DIR, m.group(1)), "image/jpeg")
        raise ApiError("không có trang này", status=404)

    def _file(self, path, ctype):
        """Gửi tệp, hỗ trợ Range để trình duyệt tua được video."""
        try:
            size = os.path.getsize(path)
        except OSError:
            raise ApiError("không có tệp", status=404)
        start, end, status = 0, size - 1, 200
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", (self.headers.get("Range") or "").strip())
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            else:                       # bytes=-N: N byte cuối
                start = max(0, size - int(m.group(2)))
            end = min(end, size - 1)
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = 206
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store" if ctype == "video/mp4" else "max-age=86400")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if "download=1" in (self.path or ""):
            self.send_header("Content-Disposition", f'attachment; filename="{os.path.basename(path)}"')
        self.end_headers()
        try:
            with open(path, "rb") as f:
                f.seek(start)
                left = length
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (ConnectionError, OSError):
            self.close_connection = True

    # ---------------- API ----------------

    def _api(self, method, path, query, data):
        routes = (
            (r"/videos/clear-done", self._videos_clear),
            (r"/videos/open-folder", self._open_folder),
            (r"/videos(?:/(\d+)(?:/(retry|reveal))?)?", self._videos),
            (r"/muse-live", self._muse_live),
            (r"/accounts(?:/([\w\-]{1,80})/(unmark))?", self._accounts),
            (r"/rotation", self._rotation),
            (r"/muse2api(?:/(start|addmuse|museretry))?", self._muse2api),
            (r"/update(?:/(check|apply))?", self._update),
            (r"/telegram(?:/(test|detect))?", self._telegram),
            (r"/agent/messages", self._agent_messages),
            (r"/agent/chat", self._agent_chat),
            (r"/agent/settings(?:/(test))?", self._agent_settings),
            (r"/agent/skills", self._agent_skills),
            (r"/agent/commands/([^/]+)", self._agent_command),
            (r"/agent/schedules/(\d+)", self._agent_schedule),
            (r"/(settings|logs)", self._other),
        )
        for pattern, fn in routes:
            m = re.fullmatch(pattern, path)
            if m:
                return fn(method, *m.groups(), query, data)
        raise ApiError("không có API này", status=404)

    def _videos(self, method, video_id, action, query, data):
        if video_id is None:
            if method == "GET":
                items = db.list_videos()
                return self._ok(videos=[public(i) for i in items],
                                counts={s: sum(1 for i in items if i["state"] == s)
                                        for s in ("waiting", "making", "done", "error")},
                                paused=db.get_all_settings()["paused"] == "1", folder=videos.VIDEO_DIR)
            if method == "POST":
                try:
                    added, bad = videos.add(data.get("links"), data.get("seconds") or 10,
                                            str(data.get("aspect") or "9:16"),
                                            str(data.get("prompt") or ""),
                                            str(data.get("account_id") or ""))
                except (ValueError, TypeError) as e:
                    raise ApiError(str(e))
                if not added:
                    raise ApiError("không có link YouTube hợp lệ" + (f" ({bad[0]})" if bad else ""))
                return self._ok(added=added, bad=bad)
            raise ApiError("method không hỗ trợ", status=405)
        item = need_video(video_id)
        if action == "retry" and method == "POST":
            if item["state"] == "making":
                raise ApiError("video đang làm, chưa làm lại được")
            videos.remake(item)
            return self._ok()
        if action == "reveal" and method == "POST":
            path = os.path.join(videos.VIDEO_DIR, os.path.basename(item["file"] or ""))
            if not item["file"] or not os.path.isfile(path):
                raise ApiError("video chưa có file trong thư viện")
            import subprocess
            try:
                if os.name == "nt":
                    # Đường dẫn có dấu cách (vd "Quang Manh"): phải truyền thành chuỗi lệnh có ngoặc kép riêng
                    # cho phần đường dẫn, và dùng dấu \\ chuẩn Windows, nếu không Explorer mở nhầm thư mục Documents.
                    subprocess.Popen('explorer /select,"%s"' % os.path.normpath(path))
                elif sys.platform == "darwin":
                    subprocess.Popen(["open", "-R", path])
                else:
                    subprocess.Popen(["xdg-open", videos.VIDEO_DIR])
            except OSError as e:
                raise ApiError(f"không mở được thư mục: {e}")
            return self._ok(path=os.path.normpath(path))
        if action is None and method == "DELETE":
            videos.delete(item)
            return self._ok()
        raise ApiError("method không hỗ trợ", status=405)

    def _muse_live(self, method, query, data):
        if method != "GET":
            raise ApiError("method không hỗ trợ", status=405)
        return self._ok(live=videos.live_status())

    def _open_folder(self, method, query, data):
        """Mở thư mục chứa video bằng trình quản lý file của máy (chỉ chạy trên máy này)."""
        if method != "POST":
            raise ApiError("method không hỗ trợ", status=405)
        os.makedirs(videos.VIDEO_DIR, exist_ok=True)
        try:
            if os.name == "nt":
                os.startfile(videos.VIDEO_DIR)          # noqa: S606 - đường dẫn cố định của tool
            else:
                import subprocess
                subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", videos.VIDEO_DIR])
        except OSError as e:
            raise ApiError(f"không mở được thư mục: {e}")
        return self._ok(path=videos.VIDEO_DIR)

    def _videos_clear(self, method, query, data):
        if method != "POST":
            raise ApiError("method không hỗ trợ", status=405)
        states = ("done",) if data.get("only") == "done" else ("done", "error")
        n = 0
        for item in db.list_videos():
            if item["state"] in states:
                videos.delete(item)
                n += 1
        return self._ok(removed=n)

    def _accounts(self, method, acc_id, action, query, data):
        if action == "unmark" and method == "POST":
            db.clear_mark(acc_id)
            videos.wake()
            return self._ok()
        if method != "GET" or action:
            raise ApiError("method không hỗ trợ", status=405)
        err = muse2api_link.ensure_running(wait=0)
        try:
            accounts = videos.account_state()
        except Exception as e:  # noqa: BLE001 - muse2api chưa chạy
            return self._ok(accounts=[], rotation=videos.rotation_ids(), next_id="", error=err or str(e))
        return self._ok(accounts=accounts, rotation=videos.rotation_ids(), next_id=videos.next_account_id(), error="")

    def _rotation(self, method, query, data):
        if method != "PUT":
            raise ApiError("method không hỗ trợ", status=405)
        ids = data.get("ids")
        if not isinstance(ids, list) or not all(isinstance(i, str) and re.fullmatch(r"[\w\-]{1,80}", i) for i in ids):
            raise ApiError("danh sách tài khoản không hợp lệ")
        db.set_settings({"rotation": ",".join(dict.fromkeys(ids)), "rotation_next": "0"})
        videos.wake()
        return self._ok()

    def _muse2api(self, method, action, query, data):
        if method == "GET" and action is None:
            return self._ok(muse2api=muse2api_link.status())
        if method == "POST" and action == "start":
            err = muse2api_link.ensure_running(wait=0)
            return self._ok(muse2api=muse2api_link.status(), start_error=err)
        if method == "GET" and action == "addmuse":
            return self._ok(job=muse2api_link.addmuse_status())
        if method == "POST" and action == "addmuse":
            content = str(data.get("content") or "")
            if len(content) > 200_000:
                raise ApiError("file quá lớn (tối đa 200KB)")
            err = muse2api_link.start_addmuse(content, bool(data.get("hidden")))
            if err:
                raise ApiError(err)
            return self._ok(job=muse2api_link.addmuse_status())
        if method == "POST" and action == "museretry":
            err = muse2api_link.start_relogin_failed(bool(data.get("hidden")))
            if err:
                raise ApiError(err)
            return self._ok(job=muse2api_link.addmuse_status())
        raise ApiError("method không hỗ trợ", status=405)

    def _other(self, method, name, query, data):
        if name == "settings":
            if method == "GET":
                hidden = ("gemini_api_key", "tg_bot_token", "tg_chat_id")
                return self._ok(settings={k: v for k, v in db.get_all_settings().items() if k not in hidden},
                                seconds=list(videos.SECONDS_CHOICES))
            if method == "PUT":
                return self._settings_save(data)
        if name == "logs":
            if method == "GET":
                return self._ok(logs=db.list_logs())
            if method == "DELETE":
                db.clear_logs()
                return self._ok()
        raise ApiError("method không hỗ trợ", status=405)

    def _agent_messages(self, method, query, data):
        if method == "GET":
            return self._ok(messages=db.list_agent_messages())
        if method == "DELETE":
            db.clear_agent_messages()
            return self._ok()
        raise ApiError("method không hỗ trợ", status=405)

    def _agent_chat(self, method, query, data):
        text = str(data.get("text") or "").strip()
        if method != "POST":
            raise ApiError("method không hỗ trợ", status=405)
        if not text or len(text) > 8000:
            raise ApiError("tin nhắn trống hoặc quá dài")
        try:
            return self._ok(reply=gemini_agent.run_agent(text))
        except ValueError as e:
            raise ApiError(str(e))

    def _agent_settings(self, method, action, query, data):
        s = db.get_all_settings()
        if method == "GET" and action is None:
            return self._ok(has_key=bool(s["gemini_api_key"]), model=s["gemini_model"],
                            enabled=s["gemini_agent_enabled"] == "1",
                            interval_hours=s["gemini_agent_interval_hours"],
                            memory=gemini_agent.read_memory())
        key = str(data.get("api_key") or "").strip() or s["gemini_api_key"]
        model = str(data.get("model") or "").strip() or db.DEFAULTS["gemini_model"]
        if not re.fullmatch(r"[\w.\-]{1,80}", model):
            raise ApiError("tên model không hợp lệ")
        if method == "POST" and action == "test":
            if not key:
                raise ApiError("chưa nhập Gemini API key")
            err = gemini_agent.test_connection(key, model)
            if err:
                raise ApiError(err, status=502)
            return self._ok()
        if method == "PUT" and action is None:
            enabled = bool(data.get("enabled"))
            if enabled and not key:
                raise ApiError("cần Gemini API key để bật tự chạy")
            try:
                interval = float(data.get("interval_hours") or 6)
                if not 0.5 <= interval <= 999:
                    raise ValueError
            except (TypeError, ValueError):
                raise ApiError("khoảng cách giờ phải từ 0.5 đến 999")
            if "memory" in data:
                try:
                    gemini_agent.write_memory(data["memory"])
                except ValueError as e:
                    raise ApiError(str(e))
            db.set_settings({"gemini_api_key": key, "gemini_model": model,
                             "gemini_agent_enabled": "1" if enabled else "0",
                             "gemini_agent_interval_hours": f"{interval:g}"})
            return self._ok()
        raise ApiError("method không hỗ trợ", status=405)

    def _update(self, method, action, query, data):
        if action is None and method == "GET":
            return self._ok(update=updater.status())
        if action == "check" and method == "POST":
            return self._ok(update=updater.check(force=True))
        if action == "apply" and method == "POST":
            try:
                changed = updater.apply()
            except (ValueError, OSError, requests.RequestException) as e:
                raise ApiError(f"cập nhật lỗi: {e}")
            if changed:
                open(paths.data_path(".restarted"), "w").close()
                updater.restart_soon(lambda: any(v["state"] == "making" for v in db.list_videos()))
            return self._ok(changed=changed, restarting=bool(changed))
        raise ApiError("method không hỗ trợ", status=405)

    def _agent_skills(self, method, query, data):
        if method != "GET":
            raise ApiError("method không hỗ trợ", status=405)
        return self._ok(commands=agent_skills.list_commands(),
                        schedules=agent_skills.list_schedules(),
                        tools=[{"name": name, "description": tool[1]}
                               for name, tool in gemini_agent.TOOLS.items()])

    def _agent_command(self, method, name, query, data):
        """Sửa hoặc xoá 1 lệnh đã học."""
        name = urllib.parse.unquote(name)
        try:
            if method == "PUT":
                agent_skills.save_command(name, data.get("description"), data.get("steps"))
            elif method == "DELETE":
                agent_skills.delete_command(name)
            else:
                raise ApiError("method không hỗ trợ", status=405)
        except ValueError as e:
            raise ApiError(str(e))
        return self._ok()

    def _agent_schedule(self, method, schedule_id, query, data):
        try:
            if method == "PUT":
                agent_skills.set_enabled(schedule_id, bool(data.get("enabled")))
            elif method == "DELETE":
                agent_skills.delete_schedule(schedule_id)
            else:
                raise ApiError("method không hỗ trợ", status=405)
        except ValueError as e:
            raise ApiError(str(e))
        return self._ok()

    # ---------------- Telegram ----------------

    def _telegram(self, method, action, query, data):
        if action is None:
            if method == "GET":
                s = db.get_all_settings()
                return self._ok(enabled=s.get("tg_enabled") == "1",
                                bot_token=s.get("tg_bot_token") or "",
                                chat_id=s.get("tg_chat_id") or "")
            if method == "PUT":
                token = str(data.get("bot_token") or "").strip()[:200]
                chat_id = str(data.get("chat_id") or "").strip()[:64]
                enabled = bool(data.get("enabled"))
                if enabled and not (token and chat_id):
                    raise ApiError("cần đủ Bot Token và Chat ID để bật")
                db.set_settings({"tg_enabled": "1" if enabled else "0",
                                 "tg_bot_token": token, "tg_chat_id": chat_id})
                return self._ok()
            raise ApiError("method không hỗ trợ", status=405)
        if action == "test" and method == "POST":
            token = str(data.get("bot_token") or "").strip()
            chat_id = str(data.get("chat_id") or "").strip()
            if not (token and chat_id):
                raise ApiError("cần đủ Bot Token và Chat ID")
            err = telegram_notify.test_send(token, chat_id)
            if err:
                raise ApiError(f"gửi thử lỗi: {err}"[:400], status=502)
            return self._ok()
        if action == "detect" and method == "POST":
            token = str(data.get("bot_token") or "").strip()
            if not token:
                raise ApiError("chưa nhập Bot Token")
            chat_id, err = telegram_notify.find_chat_id(token)
            if err:
                raise ApiError(err)
            return self._ok(chat_id=chat_id)
        raise ApiError("method không hỗ trợ", status=405)

    def _settings_save(self, data):
        def num(key, lo, hi, label):
            v = str(data.get(key) if data.get(key) is not None else "").strip()
            if v and not (v.isdigit() and lo <= int(v) <= hi):
                raise ApiError(f"{label} phải từ {lo} đến {hi}")
        seconds = str(data.get("default_seconds") or "").strip()
        if seconds and not (seconds.isdigit() and int(seconds) in videos.SECONDS_CHOICES):
            raise ApiError("thời lượng phải là " + ", ".join(map(str, videos.SECONDS_CHOICES)) + " giây")
        num("max_chars", 500, 50000, "số ký tự transcript")
        num("auto_parallel", 1, 5, "số video chạy cùng lúc")
        num("auto_retries", 0, 5, "số lần tự làm lại")
        aspect = str(data.get("default_aspect") or "").strip()
        if aspect and aspect not in videos.ASPECTS:
            raise ApiError("tỉ lệ phải là 9:16 hoặc 16:9")
        for key in ("use_thumb", "paused", "confirm_delete"):
            if str(data.get(key) or "").strip() not in ("", "0", "1"):
                raise ApiError(f"{key} chỉ nhận 0 hoặc 1")
        if len(str(data.get("default_prompt") or "")) > 30000:
            raise ApiError("prompt tối đa 30000 ký tự")
        if len(str(data.get("yt_proxy") or "")) > 300:
            raise ApiError("proxy quá dài")
        own = set(db.DEFAULTS) - {"rotation", "rotation_next", "gemini_api_key", "gemini_model", "gemini_agent_enabled",
                                   "gemini_agent_interval_hours", "gemini_agent_last_run", "tg_enabled", "tg_bot_token", "tg_chat_id"}
        db.set_settings({k: v for k, v in data.items() if k in own})
        videos.wake()
        return self._ok()


_instance_lock = None


def _lock_instance():
    """Mỗi thư mục data chỉ 1 tool chạy."""
    global _instance_lock
    os.makedirs(paths.DATA_DIR, exist_ok=True)
    f = open(paths.data_path("webapp.lock"), "a+b")
    try:
        f.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return False
    _instance_lock = f
    return True


def _open_browser(url):
    try:
        webbrowser.open(url)
    except Exception:  # noqa: BLE001
        pass


def main():
    if not _lock_instance():
        try:
            with open(paths.data_path("webapp.url"), encoding="ascii") as f:
                url = f.read().strip()
        except OSError:
            url = f"http://127.0.0.1:{PORT_START}"
        print(f"Tool đang chạy sẵn, chỉ mở lại trang: {url}")
        return _open_browser(url)
    db.init_db()
    agent_skills.init()
    server = None
    port = PORT_START
    for port in range(PORT_START, PORT_START + 10):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    if server is None:
        print(f"Không mở được cổng {PORT_START}-{PORT_START + 9}.")
        raise SystemExit(1)
    url = f"http://127.0.0.1:{port}"
    with open(paths.data_path("webapp.url"), "w", encoding="ascii") as f:
        f.write(url)
    print(f"Tool Tạo video Muse đã chạy: {url}")
    print("Giữ cửa sổ này mở. Bấm Ctrl+C để tắt.")
    threading.Thread(target=muse2api_link.ensure_running, daemon=True).start()
    videos.start()
    gemini_agent.start()
    threading.Thread(target=updater.auto_check_loop, args=(threading.Event(),), daemon=True,
                     name="update-check").start()
    restarted = paths.data_path(".restarted")
    if os.path.exists(restarted):       # vừa tự cập nhật: tab cũ sẽ tự nạp lại
        os.remove(restarted)
    else:
        _open_browser(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nĐã dừng.")


if __name__ == "__main__":
    main()
