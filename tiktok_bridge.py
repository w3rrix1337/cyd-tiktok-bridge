import os
import re
import html
import json
import time
import socket
import struct
import threading
import subprocess
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from curl_cffi import requests as cffi_requests
    HAS_CFFI = True
except Exception:
    HAS_CFFI = False

PORT = int(os.environ.get("PORT", "8080"))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(BASE_DIR, "cache")
VIDEOS_DIR = os.path.join(BASE_DIR, "videos")
FEED_FILE = os.path.join(CACHE_DIR, "feed.json")

os.makedirs(CACHE_DIR, exist_ok=True)
os.makedirs(VIDEOS_DIR, exist_ok=True)

WIDTH, HEIGHT = 240, 236
FPS = 10
MAX_SECONDS = 15       # длина клипа (оптимально для Render и ESP32)
JPEG_Q = 10            # качество JPEG (2..31; меньше = лучше)
MAX_FRAME_BYTES = 24000
MAX_FEED_ITEMS = 20    # автоочистка старых роликов

feed_lock = threading.Lock()
conv_lock = threading.Lock()  # один ffmpeg за раз (экономит 512 MB RAM на Render)
busy_status = "Готов"
ru_only_mode = False          # False = весь мир (по умолчанию), True = сначала RU/кириллица

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

LATIN_TO_RU = {
    "prikol": "приколы", "prikoly": "приколы", "smeshno": "смешное",
    "mem": "мемы", "memy": "мемы", "memes": "мемы россия",
    "kot": "котики", "koty": "котики", "kotik": "котики", "kotiki": "котики",
    "cat": "котики", "cats": "котики", "sobaka": "собаки", "dog": "собаки",
    "moskva": "москва", "moscow": "москва", "piter": "питер", "spb": "питер",
    "rossiya": "россия", "russia": "россия", "ru": "россия рекомендации",
    "avto": "авто", "mashiny": "машины", "car": "авто", "cars": "машины",
    "drift": "дрифт", "igry": "игры", "game": "игры", "games": "игры",
    "eda": "еда рецепты", "food": "еда", "sport": "спорт", "music": "музыка",
    "muzyka": "музыка", "dance": "танцы", "tancy": "танцы", "news": "новости"
}

def normalize_query(q: str, use_ru: bool) -> str:
    q = (q or "").strip()
    if not q:
        return "россия приколы" if use_ru else "trending"
    if not use_ru:
        return q
    low = q.lower()
    if low in LATIN_TO_RU:
        return LATIN_TO_RU[low]
    return " ".join(LATIN_TO_RU.get(w, w) for w in low.split())

def clean_text(text: str, max_len: int = 60, fallback: str = "") -> str:
    """Оставляет UTF-8 (включая русский), убирает лишние пробелы/переносы и эмодзи вне BMP."""
    s = re.sub(r"[\r\n\t]+", " ", str(text or ""))
    # Убираем 4-байтовые эмодзи (U8g2 их не рисует)
    s = "".join(ch for ch in s if ord(ch) <= 0xFFFF and (ord(ch) >= 0x20))
    s = re.sub(r"\s+", " ", s).strip()
    return (s[:max_len] if s else fallback)

def has_cyrillic(text: str) -> bool:
    return bool(re.search(r"[А-Яа-яЁё]", text or ""))

def get_lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()

def load_feed():
    if os.path.exists(FEED_FILE):
        try:
            with open(FEED_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return []

def save_feed(items):
    while len(items) > MAX_FEED_ITEMS:
        old = items.pop()
        fp = os.path.join(CACHE_DIR, old.get("file", ""))
        if old.get("file") and os.path.exists(fp):
            try:
                os.remove(fp)
            except OSError:
                pass
    with open(FEED_FILE, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)

def convert_to_cydv(src_path: str, out_cydv: str) -> int:
    """Конвертирует видео в бинарный поток [uint32_be len][baseline JPEG] 240x236."""
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-threads", "2",
        "-i", src_path,
        "-t", str(MAX_SECONDS),
        "-vf", f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase,crop={WIDTH}:{HEIGHT}",
        "-r", str(FPS),
        "-q:v", str(JPEG_Q),
        "-pix_fmt", "yuvj420p",
        "-f", "image2pipe", "-vcodec", "mjpeg", "-"
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    raw, err = proc.communicate(timeout=90)
    if proc.returncode != 0 or not raw:
        raise RuntimeError(err.decode("utf-8", "ignore")[:200] or "ffmpeg error")

    frames = 0
    pos = 0
    with open(out_cydv, "wb") as out:
        while True:
            start = raw.find(b"\xff\xd8", pos)
            if start < 0:
                break
            end = raw.find(b"\xff\xd9", start + 2)
            if end < 0:
                break
            jpg = raw[start:end + 2]
            pos = end + 2
            if 200 <= len(jpg) <= MAX_FRAME_BYTES:
                out.write(struct.pack(">I", len(jpg)))
                out.write(jpg)
                frames += 1

    if frames == 0:
        if os.path.exists(out_cydv):
            os.remove(out_cydv)
        raise RuntimeError("No valid JPEG frames extracted")
    return frames

def browser_headers(referer="https://www.tikwm.com/"):
    return {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
        "Referer": referer,
        "Origin": referer.rstrip("/"),
    }

def tikwm_search_api(kw: str):
    """Пробует TikWM через curl_cffi (Chrome TLS) — GET и POST на оба домена."""
    endpoints = [
        ("https://www.tikwm.com/api/feed/search", "https://www.tikwm.com/"),
        ("https://tikwm.com/api/feed/search", "https://tikwm.com/"),
    ]
    params = {"keywords": kw, "count": 20, "cursor": 0, "hd": 0}
    last_err = ""

    for url, ref in endpoints:
        hdrs = browser_headers(ref)
        if HAS_CFFI:
            try:
                r = cffi_requests.get(url, params=params, headers=hdrs, impersonate="chrome", timeout=18)
                if r.status_code == 200:
                    data = r.json()
                    vids = (data.get("data") or {}).get("videos") or []
                    if vids:
                        return vids, ""
                last_err = f"TikWM GET {r.status_code}"
            except Exception as e:
                last_err = str(e)[:80]
            try:
                r = cffi_requests.post(url, data=params, headers=hdrs, impersonate="chrome", timeout=18)
                if r.status_code == 200:
                    data = r.json()
                    vids = (data.get("data") or {}).get("videos") or []
                    if vids:
                        return vids, ""
                last_err = f"TikWM POST {r.status_code}"
            except Exception as e:
                last_err = str(e)[:80]
        else:
            try:
                q = urllib.parse.urlencode(params)
                req = urllib.request.Request(f"{url}?{q}", headers=hdrs)
                with urllib.request.urlopen(req, timeout=18) as resp:
                    data = json.loads(resp.read().decode("utf-8", "ignore"))
                    vids = (data.get("data") or {}).get("videos") or []
                    if vids:
                        return vids, ""
            except Exception as e:
                last_err = str(e)[:80]

    return [], last_err or "TikWM blocked"

def download_file_smart(url: str, dest: str):
    for ref in ("https://www.tikwm.com/", "https://www.tiktok.com/"):
        hdrs = {"User-Agent": UA, "Accept": "*/*", "Referer": ref}
        try:
            if HAS_CFFI:
                r = cffi_requests.get(url, headers=hdrs, impersonate="chrome", stream=True, timeout=30)
                if r.status_code == 200:
                    with open(dest, "wb") as f:
                        for chunk in r.iter_content(chunk_size=65536):
                            if chunk:
                                f.write(chunk)
                    if os.path.getsize(dest) > 10000:
                        return
            else:
                req = urllib.request.Request(url, headers=hdrs)
                with urllib.request.urlopen(req, timeout=30) as resp, open(dest, "wb") as f:
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        f.write(chunk)
                if os.path.getsize(dest) > 10000:
                    return
        except Exception:
            continue
    raise RuntimeError("CDN download failed (403)")

def fetch_via_ytdlp_shorts(real_kw: str, max_add: int, existing_ids: set):
    """Резервный поиск коротких видео (YouTube Shorts) через yt-dlp."""
    global busy_status
    busy_status = f"Резерв YT-Shorts: {real_kw}..."
    cmd = [
        "yt-dlp", "--no-warnings", "--flat-playlist", "-j",
        f"ytsearch12:{real_kw} shorts"
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
    entries = []
    for line in (res.stdout or "").splitlines():
        try:
            obj = json.loads(line)
        except Exception:
            continue
        vid = obj.get("id")
        if not vid:
            continue
        dur = obj.get("duration")
        if dur is not None and dur > 120:
            continue
        entries.append(obj)

    new_items = []
    for obj in entries:
        if len(new_items) >= max_add:
            break
        raw_id = str(obj.get("id"))
        vid = f"yt_{raw_id}"
        if vid in existing_ids:
            continue
        url = f"https://www.youtube.com/watch?v={raw_id}"
        tmp_mp4 = os.path.join(CACHE_DIR, f"{vid}.mp4")
        out_cydv = os.path.join(CACHE_DIR, f"{vid}.cydv")
        try:
            busy_status = f"YT-Shorts {len(new_items)+1}/{max_add}: {raw_id}"
            dl = subprocess.run(
                [
                    "yt-dlp", "--no-warnings",
                    "-f", "mp4[height<=480]/best[height<=480]/mp4/best",
                    "--max-filesize", "25m",
                    "-o", tmp_mp4, url
                ],
                capture_output=True, text=True, timeout=60
            )
            if dl.returncode != 0 or not os.path.exists(tmp_mp4):
                print(f"[YT SKIP {raw_id}]", (dl.stderr or "")[:120])
                continue
            frames = convert_to_cydv(tmp_mp4, out_cydv)
            author = clean_text(obj.get("uploader") or obj.get("channel"), 20, "shorts")
            raw_title = clean_text(obj.get("title"), 90, "Short")
            new_items.append({
                "id": vid,
                "file": f"{vid}.cydv",
                "user": "@" + author,
                "raw_title": raw_title,
                "title": clean_text(raw_title, 58, "Short"),
                "region": "YT",
                "likes": 0,
                "frames": frames,
            })
            existing_ids.add(vid)
        except Exception as e:
            print(f"[YT ERR {raw_id}] {e}")
        finally:
            if os.path.exists(tmp_mp4):
                os.remove(tmp_mp4)
    return new_items, (res.stderr or "")[:100]

def fetch_tiktoks(keyword: str = "trending", max_add: int = 3, use_ru: bool = False) -> dict:
    """Поиск видео: TikWM (Chrome TLS) -> авторезерв YT-Shorts. Поддерживает ALL и RU."""
    global busy_status
    real_kw = normalize_query(keyword, use_ru)
    if not conv_lock.acquire(timeout=25):
        return {"ok": False, "error": "busy", "added": 0, "query": real_kw}

    added = 0
    source_used = "TikWM"
    try:
        tag = "RU" if use_ru else "ALL"
        busy_status = f"Поиск [{tag}]: {real_kw}..."

        with feed_lock:
            feed = load_feed()
            existing_ids = {item["id"] for item in feed}

        new_items = []
        reused = []

        # 1) Сначала TikWM
        videos, tt_err = tikwm_search_api(real_kw)
        if videos:
            if use_ru:
                ru_c = [
                    v for v in videos
                    if (v.get("region") or "").upper() in ("RU", "BY", "KZ")
                    or has_cyrillic(v.get("title") or "")
                    or has_cyrillic((v.get("author") or {}).get("unique_id") or "")
                ]
                other_c = [v for v in videos if v not in ru_c]
                candidates = ru_c + other_c
            else:
                candidates = videos

            for v in candidates:
                if added + len(reused) >= max_add:
                    break
                vid = str(v.get("video_id") or "")
                if not vid:
                    continue
                if vid in existing_ids:
                    with feed_lock:
                        for it in feed:
                            if it["id"] == vid:
                                reused.append(it)
                                break
                    continue

                author_obj = v.get("author") or {}
                author = clean_text(author_obj.get("unique_id") or author_obj.get("nickname"), 20, "tiktok")
                raw_title = clean_text(v.get("title"), 90, "TikTok")
                region = (v.get("region") or "").upper() or "GL"
                play_url = v.get("play") or v.get("wmplay")
                if not play_url:
                    continue

                busy_status = f"TikWM {added+1}/{max_add}: @{author}"
                tmp_mp4 = os.path.join(CACHE_DIR, f"{vid}.mp4")
                out_cydv = os.path.join(CACHE_DIR, f"{vid}.cydv")
                try:
                    download_file_smart(play_url, tmp_mp4)
                    frames = convert_to_cydv(tmp_mp4, out_cydv)
                    new_items.append({
                        "id": vid,
                        "file": f"{vid}.cydv",
                        "user": "@" + author,
                        "raw_title": raw_title,
                        "title": clean_text(raw_title, 58, "TikTok"),
                        "region": region,
                        "likes": int(v.get("digg_count") or 0),
                        "frames": frames,
                    })
                    existing_ids.add(vid)
                    added += 1
                except Exception as e:
                    print(f"[SKIP {vid}] {e}")
                finally:
                    if os.path.exists(tmp_mp4):
                        os.remove(tmp_mp4)
                time.sleep(0.4)

        # 2) Авторезерв через YT-Shorts, если TikWM заблокирован/пуст
        yt_err = ""
        if added == 0 and not reused:
            source_used = "YT-Shorts"
            yt_items, yt_err = fetch_via_ytdlp_shorts(real_kw, max_add, existing_ids)
            new_items.extend(yt_items)
            added = len(yt_items)

        if new_items or reused:
            with feed_lock:
                cur_feed = load_feed()
                move_ids = {x["id"] for x in new_items + reused}
                cur_feed = [x for x in cur_feed if x["id"] not in move_ids]
                cur_feed = new_items + reused + cur_feed
                save_feed(cur_feed)
                total = len(cur_feed)
            busy_status = f"Готово [{source_used}] ({real_kw}): +{added} нов., {len(reused)} из кэша"
            return {"ok": True, "source": source_used, "query": real_kw, "added": added + len(reused), "total": total}

        with feed_lock:
            total = len(load_feed())
        busy_status = f"Не удалось: {tt_err} | {yt_err}"
        return {"ok": False, "error": f"{tt_err} | {yt_err}", "added": 0, "total": total}
    except Exception as e:
        busy_status = f"Ошибка: {e}"
        print("[FETCH ERROR]", e)
        with feed_lock:
            total = len(load_feed())
        return {"ok": False, "error": str(e)[:120], "added": added, "total": total}
    finally:
        conv_lock.release()

def add_from_url(url: str):
    """Скачивает любое видео (TikTok / YouTube Shorts и т.д.) через yt-dlp."""
    global busy_status
    if not conv_lock.acquire(timeout=20):
        busy_status = "Сервер занят конвертацией"
        return
    vid = f"url_{int(time.time())}"
    tmp_mp4 = os.path.join(CACHE_DIR, f"{vid}.mp4")
    out_cydv = os.path.join(CACHE_DIR, f"{vid}.cydv")
    try:
        busy_status = "Скачивание ссылки (yt-dlp)..."
        res = subprocess.run(
            ["yt-dlp", "--no-warnings", "-f", "mp4[height<=720]/mp4/best", "--print-json", "-o", tmp_mp4, url],
            capture_output=True, text=True, timeout=120
        )
        if res.returncode != 0 or not os.path.exists(tmp_mp4):
            raise RuntimeError(res.stderr[:220] or "yt-dlp failed")
        meta = {}
        try:
            meta = json.loads(res.stdout.strip().splitlines()[-1])
        except Exception:
            pass
        busy_status = "Конвертация в CYDV..."
        frames = convert_to_cydv(tmp_mp4, out_cydv)
        author = clean_text(meta.get("uploader") or meta.get("creator"), 20, "video")
        raw_title = clean_text(meta.get("title"), 90, "Clip")
        item = {
            "id": vid,
            "file": f"{vid}.cydv",
            "user": "@" + author,
            "raw_title": raw_title,
            "title": clean_text(raw_title, 58, "Clip"),
            "region": "URL",
            "likes": int(meta.get("like_count") or 0),
            "frames": frames,
        }
        with feed_lock:
            feed = load_feed()
            feed.insert(0, item)
            save_feed(feed)
        busy_status = f"Добавлено: {item['user']}"
    except Exception as e:
        busy_status = f"Ошибка URL: {e}"
    finally:
        if os.path.exists(tmp_mp4):
            os.remove(tmp_mp4)
        conv_lock.release()

def scan_local_videos():
    """Конвертирует локальные .mp4/.mov из папки videos/."""
    global busy_status
    added = 0
    for fn in os.listdir(VIDEOS_DIR):
        if not fn.lower().endswith((".mp4", ".mov", ".mkv", ".webm")):
            continue
        vid = "loc_" + re.sub(r"[^a-zA-Z0-9_]", "_", fn)
        out_cydv = os.path.join(CACHE_DIR, f"{vid}.cydv")
        if os.path.exists(out_cydv):
            continue
        try:
            with conv_lock:
                frames = convert_to_cydv(os.path.join(VIDEOS_DIR, fn), out_cydv)
            raw_title = clean_text(os.path.splitext(fn)[0], 90, "Local Clip")
            with feed_lock:
                feed = load_feed()
                feed.insert(0, {
                    "id": vid,
                    "file": f"{vid}.cydv",
                    "user": "@local",
                    "raw_title": raw_title,
                    "title": clean_text(raw_title, 58, "Local Clip"),
                    "region": "LOC",
                    "likes": 100,
                    "frames": frames,
                })
                save_feed(feed)
            added += 1
        except Exception as e:
            print(f"[LOCAL ERR {fn}]", e)
    if added:
        busy_status = f"Локальные MP4 добавлены: {added}"

class BridgeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"  # Без chunked encoding для ESP32

    def log_message(self, fmt, *args):
        pass

    def send_json(self, obj, status=200):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        global ru_only_mode
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)

        if parsed.path == "/health":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"OK")
            return

        if parsed.path == "/mode":
            ru_only_mode = (qs.get("ru", ["0"])[0] == "1")
            self.send_response(302)
            self.send_header("Location", "/")
            self.end_headers()
            return

        if parsed.path == "/api/search":
            q = (qs.get("q", [""])[0]).strip()
            ru_param = qs.get("ru", [None])[0]
            use_ru = (ru_param == "1") if ru_param is not None else ru_only_mode
            try:
                cnt = max(1, min(5, int(qs.get("count", ["3"])[0])))
            except ValueError:
                cnt = 3
            res = fetch_tiktoks(q, cnt, use_ru=use_ru)
            return self.send_json(res, 200 if res.get("ok") else 500)

        if parsed.path == "/api/meta":
            with feed_lock:
                feed = load_feed()
            if not feed:
                return self.send_json({
                    "total": 0, "index": 0, "user": "@loading",
                    "title": "Нажми Поиск для загрузки видео", "region": "GL", "likes": 0, "frames": 0
                })
            try:
                idx = int(qs.get("idx", ["0"])[0]) % len(feed)
            except ValueError:
                idx = 0
            it = feed[idx]
            return self.send_json({
                "total": len(feed),
                "index": idx,
                "user": it["user"],
                "title": it["title"],
                "region": it.get("region", "GL"),
                "likes": it.get("likes", 0),
                "frames": it.get("frames", 0),
            })

        if parsed.path == "/api/stream":
            with feed_lock:
                feed = load_feed()
            if not feed:
                self.send_response(404); self.end_headers(); return
            try:
                idx = int(qs.get("idx", ["0"])[0]) % len(feed)
            except ValueError:
                idx = 0
            path = os.path.join(CACHE_DIR, feed[idx]["file"])
            if not os.path.exists(path):
                self.send_response(404); self.end_headers(); return

            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Connection", "close")
            self.end_headers()

            frame_interval = 1.0 / FPS
            try:
                with open(path, "rb") as f:
                    while True:
                        t0 = time.time()
                        hdr = f.read(4)
                        if len(hdr) < 4:
                            self.wfile.write(struct.pack(">I", 0))
                            self.wfile.flush()
                            break
                        flen = struct.unpack(">I", hdr)[0]
                        jpg = f.read(flen)
                        if len(jpg) < flen:
                            break
                        self.wfile.write(hdr + jpg)
                        self.wfile.flush()
                        dt = time.time() - t0
                        if dt < frame_interval:
                            time.sleep(frame_interval - dt)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            return

        if parsed.path == "/dl":
            fn = os.path.basename(qs.get("f", [""])[0])
            path = os.path.join(CACHE_DIR, fn)
            if not os.path.exists(path):
                self.send_response(404); self.end_headers(); return
            with open(path, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", f'attachment; filename="{fn}"')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if parsed.path == "/del":
            vid = qs.get("id", [""])[0]
            with feed_lock:
                feed = load_feed()
                new_feed = []
                for it in feed:
                    if it["id"] == vid:
                        fp = os.path.join(CACHE_DIR, it["file"])
                        if os.path.exists(fp):
                            os.remove(fp)
                    else:
                        new_feed.append(it)
                save_feed(new_feed)
            self.send_response(302)
            self.send_header("Location", "/")
            self.end_headers()
            return

        # Веб-панель управления
        ip = get_lan_ip()
        with feed_lock:
            feed = load_feed()

        rows = ""
        for i, it in enumerate(feed):
            u = html.escape(str(it.get("user", "@user")))
            rg = html.escape(str(it.get("region", "GL")))
            tt = html.escape(str(it.get("raw_title") or it.get("title") or ""))
            fn = urllib.parse.quote(str(it.get("file", "")))
            vid = urllib.parse.quote(str(it.get("id", "")))
            rows += (
                f"<div class='row'><div><b>#{i+1} {u}</b> [{rg}]<br>"
                f"<small>{tt} ({it.get('frames',0)} кадров)</small></div>"
                f"<div><a class='btn' href='/dl?f={fn}'>.cydv</a> "
                f"<a class='del' href='/del?id={vid}'>X</a></div></div>"
            )
        if not rows:
            rows = "<p style='color:#94a3b8'>Лента пуста — введите запрос ниже.</p>"

        mode_lbl = "Сначала RU (Россия/кириллица)" if ru_only_mode else "Весь мир (ALL)"
        cffi_lbl = "ON" if HAS_CFFI else "OFF"
        st_html = html.escape(busy_status)

        page = f"""<!DOCTYPE html><html><head><meta charset='utf-8'>
<meta name='viewport' content='width=device-width,initial-scale=1'>
<title>CYD TikTok Bridge</title><style>
body{{background:#0f172a;color:#f1f5f9;font-family:sans-serif;max-width:680px;margin:0 auto;padding:16px}}
.card{{background:#1e293b;border-radius:12px;padding:14px;margin-bottom:12px}}
input[type=text]{{width:100%;box-sizing:border-box;padding:9px;border-radius:6px;border:0;margin:6px 0}}
button,.btn{{background:#ec4899;color:#fff;border:0;border-radius:6px;padding:8px 13px;cursor:pointer;text-decoration:none;font-size:13px}}
.blue{{background:#3b82f6}}.del{{background:#ef4444;color:#fff;padding:6px 10px;border-radius:6px;text-decoration:none;font-size:12px}}
.row{{display:flex;justify-content:space-between;align-items:center;padding:8px 0;border-bottom:1px solid #334155}}
.ok{{color:#4ade80;font-weight:bold}}</style></head><body>
<div class='card'><h2>CYD Real TikTok Bridge</h2>
<p>Локальный адрес: <span class='ok'>http://{ip}:{PORT}</span></p>
<p>Режим: <b>{mode_lbl}</b> | Chrome-TLS: <b>{cffi_lbl}</b> &nbsp;
<a class='btn blue' href='/mode?ru=0'>Весь мир</a>
<a class='btn' href='/mode?ru=1'>Сначала RU</a></p>
<p>Статус: <b>{st_html}</b> | Клипов: <b>{len(feed)}/{MAX_FEED_ITEMS}</b></p></div>

<div class='card'><h3>Поиск видео (TikWM → авторезерв YT-Shorts)</h3>
<form method='POST' action='/fetch'>
<input type='text' name='kw' placeholder='esp32, cyd, cats, memes, приколы'>
<button type='submit'>Найти и загрузить 4 видео</button></form></div>

<div class='card'><h3>Добавить по ссылке (yt-dlp)</h3>
<form method='POST' action='/add_url'>
<input type='text' name='url' placeholder='https://www.tiktok.com/@.../video/...'>
<button type='submit' class='blue'>Скачать и добавить</button></form></div>

<div class='card'><h3>Лента ({len(feed)} клипов)</h3>{rows}</div>
</body></html>"""
        raw = page.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        ln = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(ln).decode("utf-8", "ignore")
        form = urllib.parse.parse_qs(body)
        if self.path == "/fetch":
            kw = (form.get("kw", [""])[0]).strip()
            threading.Thread(target=fetch_tiktoks, args=(kw, 4, ru_only_mode), daemon=True).start()
        elif self.path == "/add_url":
            u = (form.get("url", [""])[0]).strip()
            if u:
                threading.Thread(target=add_from_url, args=(u,), daemon=True).start()
        self.send_response(302)
        self.send_header("Location", "/")
        self.end_headers()

if __name__ == "__main__":
    scan_local_videos()
    if not load_feed():
        threading.Thread(target=fetch_tiktoks, args=("trending", 4, False), daemon=True).start()
    print(f"CYD TikTok Bridge listening on 0.0.0.0:{PORT} | curl_cffi={HAS_CFFI}")
    ThreadingHTTPServer(("0.0.0.0", PORT), BridgeHandler).serve_forever()
