"""Lấy danh sách video của một kênh YouTube (không cần API key).

- mới nhất : tab "Videos" của kênh (khoảng 30 video gần nhất, mới -> cũ)
- phổ biến : chip "Popular" của chính tab đó (YouTube trả theo lượt xem giảm dần)
- ngẫu nhiên: bốc ngẫu nhiên trong các video lấy được (mới nhất + phổ biến)

Chỉ đọc trang công khai. YouTube đổi giao diện thì phần này có thể hỏng: khi đó báo lỗi rõ ràng
thay vì trả danh sách sai.
"""
import json
import random
import re

import requests

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/150.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}
COOKIES = {"CONSENT": "YES+1", "SOCS": "CAI"}      # bỏ qua màn hình đồng ý cookie của YouTube
MODES = ("latest", "popular", "random")
MAX_COUNT = 20                                      # tối đa mỗi lần, tránh đẩy cả trăm video lên Muse

_CHANNEL_RE = re.compile(r"^(?:https?://)?(?:www\.|m\.)?youtube\.com/(@[\w.\-%]+|channel/UC[\w-]{22}|c/[\w.\-%]+|user/[\w.\-%]+)",
                         re.I)
_ID_RE = re.compile(r"[\w-]{11}")


def is_channel_url(text):
    return bool(_CHANNEL_RE.match((text or "").strip()))


def _base(url):
    m = _CHANNEL_RE.match((url or "").strip())
    if not m:
        raise ValueError("không phải link kênh YouTube (dạng youtube.com/@tên hoặc youtube.com/channel/UC…)")
    return "https://www.youtube.com/" + m.group(1)


def _get(url, **kw):
    try:
        r = requests.get(url, headers=HEADERS, cookies=COOKIES, timeout=25, **kw)
    except requests.RequestException as e:
        raise RuntimeError(f"không mở được YouTube: {e}") from e
    if r.status_code == 404:
        raise ValueError("không tìm thấy kênh này")
    if r.status_code != 200:
        raise RuntimeError(f"YouTube trả HTTP {r.status_code}")
    return r.text


def _initial_data(html):
    m = re.search(r"ytInitialData\s*=\s*(\{.*?\});\s*</script>", html, re.S)
    if not m:
        raise RuntimeError("không đọc được dữ liệu trang kênh (YouTube có thể đã đổi giao diện)")
    return json.loads(m.group(1))


def _lockups(node, out):
    """Gom (video_id, tiêu đề) theo đúng thứ tự xuất hiện."""
    if isinstance(node, dict):
        if node.get("contentType") == "LOCKUP_CONTENT_TYPE_VIDEO" and node.get("contentId"):
            title = ""
            try:
                title = node["metadata"]["lockupMetadataViewModel"]["title"]["content"]
            except (KeyError, TypeError):
                pass
            out.append((node["contentId"], title))
            return
        renderer = node.get("videoRenderer")
        if isinstance(renderer, dict) and renderer.get("videoId"):
            runs = (renderer.get("title") or {}).get("runs") or [{}]
            out.append((renderer["videoId"], runs[0].get("text", "")))
        for v in node.values():
            _lockups(v, out)
    elif isinstance(node, list):
        for v in node:
            _lockups(v, out)


def _dedupe(items):
    seen, out = set(), []
    for vid, title in items:
        if _ID_RE.fullmatch(vid) and vid not in seen:
            seen.add(vid)
            out.append((vid, title))
    return out


def _popular_token(data):
    """Token của chip "Popular" trên tab Videos."""
    found = []

    def walk(n):
        if isinstance(n, dict):
            chip = n.get("chipViewModel")
            if isinstance(chip, dict) and str(chip.get("text", "")).lower() == "popular":
                tok = (((chip.get("tapCommand") or {}).get("innertubeCommand") or {})
                       .get("continuationCommand") or {}).get("token")
                if tok:
                    found.append(tok)
            for v in n.values():
                walk(v)
        elif isinstance(n, list):
            for v in n:
                walk(v)
    walk(data)
    return found[0] if found else ""


def channel_videos(url, mode="latest", count=10):
    """Trả (tên_chế_độ, [(video_id, tiêu đề)]) đã cắt theo count."""
    mode = (mode or "latest").lower()
    if mode not in MODES:
        raise ValueError("mode phải là latest, popular hoặc random")
    count = max(1, min(int(count or 10), MAX_COUNT))
    page = _get(_base(url) + "/videos")
    data = _initial_data(page)
    latest = []
    _lockups(data, latest)
    latest = _dedupe(latest)
    if not latest:
        raise RuntimeError("kênh không có video công khai (hoặc YouTube đã đổi giao diện)")
    popular = []
    if mode in ("popular", "random"):
        token = _popular_token(data)
        key = re.search(r'"INNERTUBE_API_KEY":"([^"]+)"', page)
        ver = re.search(r'"clientVersion":"([^"]+)"', page)
        if token and key:
            try:
                r = requests.post("https://www.youtube.com/youtubei/v1/browse", params={"key": key.group(1)},
                                  headers={**HEADERS, "Content-Type": "application/json"}, cookies=COOKIES, timeout=25,
                                  json={"context": {"client": {"clientName": "WEB", "hl": "en",
                                                               "clientVersion": ver.group(1) if ver else "2.20260101.00.00"}},
                                        "continuation": token})
                if r.status_code == 200:
                    _lockups(r.json(), popular)
                    popular = _dedupe(popular)
            except (requests.RequestException, ValueError):
                popular = []
        if mode == "popular" and not popular:
            raise RuntimeError("không lấy được danh sách phổ biến của kênh (YouTube có thể đã đổi giao diện)")
    if mode == "latest":
        pool = latest
    elif mode == "popular":
        pool = popular
    else:
        pool = _dedupe(latest + popular)
        random.shuffle(pool)
    return mode, pool[:count]


def video_url(video_id):
    return f"https://www.youtube.com/watch?v={video_id}"
