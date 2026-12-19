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

PORT = int(os.environ.get("PORT", "8080"))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(BASE_DIR, "cache")
VIDEOS_DIR = os.path.join(BASE_DIR, "videos")
FEED_FILE = os.path.join(CACHE_DIR, "feed.json")

os.makedirs(CACHE_DIR, exist_ok=True)
os.makedirs(VIDEOS_DIR, exist_ok=True)

WIDTH, HEIGHT = 240, 236
FPS = 10
MAX_SECONDS = 15       # длина ролика (оптимально для Render и ESP32)
JPEG_Q = 10            # качество JPEG (2..31; меньше = лучше)
MAX_FRAME_BYTES = 24000
MAX_FEED_ITEMS = 20    # автоочистка старых роликов

feed_lock = threading.Lock()
conv_lock = threading.Lock()  # один ffmpeg за раз (бережет 512 MB RAM)
busy_status = "Готов"
ru_only_mode = False          # False = весь мир (по умолчанию), True = сначала RU/кириллица

TRANSLIT = {
    'а':'a','б':'b','в':'v','г':'g','д':'d','е':'e','ё':'yo','ж':'zh','з':'z',
    'и':'i','й':'y','к':'k','л':'l','м':'m','н':'n','о':'o','п':'p','р':'r',
    'с':'s','т':'t','у':'u','ф':'f','х':'h','ц':'ts','ч':'ch','ш':'sh','щ':'sch',
    'ъ':'','ы':'y','ь':'','э':'e','ю':'yu','я':'ya',
    'А':'A','Б':'B','В':'V','Г':'G','Д':'D','Е':'E','Ё':'Yo','Ж':'Zh','З':'Z',
    'И':'I','Й':'Y','К':'K','Л':'L','М':'M','Н':'N','О':'O','П':'P','Р':'R',
    'С':'S','Т':'T','У':'U','Ф':'F','Х':'H','Ц':'Ts','Ч':'Ch','Ш':'Sh','Щ':'Sch',
    'Ъ':'','Ы':'Y','Ь':'','Э':'E','Ю':'Yu','Я':'Ya'
}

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

def to_ascii(text: str) -> str:
    out = "".join(TRANSLIT.get(ch, ch) for ch in (text or ""))
    out = re.sub(r"[^\x20-\x7E]", "", out)
    return re.sub(r"\s+", " ", out).strip()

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

def convert_to_cydv(src_path_or_url: str, out_cydv: str) -> int:
    """Конвертирует видео в поток [uint32_be len][baseline JPEG] 240x236."""
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-threads", "2",
        "-i", src_path_or_url,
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

def http_get_json(url: str):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    })
    with urllib.request.urlopen(req, timeout=18) as resp:
        return json.loads(resp.read().decode("utf-8", "ignore"))

def download_file(url: str, dest: str):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
    })
    with urllib.request.urlopen(req, timeout=25) as resp, open(dest, "wb") as f:
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            f.write(chunk)

def fetch_tiktoks(keyword: str = "trending", max_add: int = 3, use_ru: bool = False) -> dict:
    """Поиск видео: use_ru=False (весь мир) или use_ru=True (сначала RU/кириллица, затем добор)."""
    global busy_status
    real_kw = normalize_query(keyword, use_ru)
    if not conv_lock.acquire(timeout=25):
        return {"ok": False, "error": "busy", "added": 0, "query": to_ascii(real_kw)}

    added = 0
    try:
        tag = "RU" if use_ru else "ALL"
        busy_status = f"Поиск [{tag}]: {real_kw}..."
        q = urllib.parse.urlencode({"keywords": real_kw, "count": 20, "cursor": 0})
        data = http_get_json(f"https://www.tikwm.com/api/feed/search?{q}")
        videos = (data.get("data") or {}).get("videos") or []

        if use_ru:
            ru_c = []
            other_c = []
            for v in videos:
                title = v.get("title") or ""
                region = (v.get("region") or "").upper()
                author = (v.get("author") or {}).get("unique_id") or ""
                if region in ("RU", "BY", "KZ") or has_cyrillic(title) or has_cyrillic(author):
                    ru_c.append(v)
                else:
                    other_c.append(v)
            candidates = ru_c + other_c
        else:
            candidates = videos

        with feed_lock:
            feed = load_feed()
            existing_ids = {item["id"] for item in feed}

        new_items = []
        reused = []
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

            title = v.get("title") or ""
            region = (v.get("region") or "").upper() or "GL"
            author_obj = v.get("author") or {}
            author = author_obj.get("unique_id") or author_obj.get("nickname") or "tiktok"
            play_url = v.get("play") or v.get("wmplay")
            if not play_url:
                continue

            busy_status = f"Конвертация {added+1}/{max_add}: @{author}"
            tmp_mp4 = os.path.join(CACHE_DIR, f"{vid}.mp4")
            out_cydv = os.path.join(CACHE_DIR, f"{vid}.cydv")
            try:
                download_file(play_url, tmp_mp4)
                frames = convert_to_cydv(tmp_mp4, out_cydv)
                item = {
                    "id": vid,
                    "file": f"{vid}.cydv",
                    "user": "@" + (to_ascii(author) or "user")[:18],
                    "raw_title": title[:90],
                    "title": (to_ascii(title) or "TikTok Clip")[:52],
                    "region": region,
                    "likes": int(v.get("digg_count") or 0),
                    "frames": frames,
                }
                new_items.append(item)
                existing_ids.add(vid)
                added += 1
            except Exception as e:
                print(f"[SKIP {vid}] {e}")
            finally:
                if os.path.exists(tmp_mp4):
                    os.remove(tmp_mp4)
            time.sleep(0.5)

        if new_items or reused:
            with feed_lock:
                cur_feed = load_feed()
                move_ids = {x["id"] for x in new_items + reused}
                cur_feed = [x for x in cur_feed if x["id"] not in move_ids]
                cur_feed = new_items + reused + cur_feed
                save_feed(cur_feed)
                total = len(cur_feed)
        else:
            with feed_lock:
                total = len(load_feed())

        busy_status = f"Готово [{tag}] ({real_kw}): +{added} нов., {len(reused)} из кэша"
        return {"ok": True, "query": to_ascii(real_kw), "added": added + len(reused), "total": total}
    except Exception as e:
        busy_status = f"Ошибка: {e}"
        print("[FETCH ERROR]", e)
        with feed_lock:
            total = len(load_feed())
        return {"ok": False, "error": str(e)[:120], "added": added, "total": total}
    finally:
        conv_lock.release()

def add_from_url(url: str):
    """Скачивает любое видео (TikTok / YouTube Shorts и т.п.) через yt-dlp."""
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
            ["yt-dlp", "-f", "mp4/best", "--print-json", "-o", tmp_mp4, url],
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
        author = meta.get("uploader") or meta.get("creator") or "video"
        title = meta.get("title") or "Clip"
        item = {
            "id": vid,
            "file": f"{vid}.cydv",
            "user": "@" + (to_ascii(author) or "user")[:18],
            "raw_title": title[:90],
            "title": (to_ascii(title) or "TikTok Clip")[:52],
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
            title = os.path.splitext(fn)[0]
            item = {
                "id": vid,
                "file": f"{vid}.cydv",
                "user": "@local",
                "raw_title": title[:90],
                "title": (to_ascii(title) or "Local Clip")[:52],
                "region": "LOC",
                "likes": 100,
                "frames": frames,
            }
            with feed_lock:
                feed = load_feed()
                feed.insert(0, item)
                save_feed(feed)
            added += 1
        except Exception as e:
            print(f"[LOCAL ERR {fn}]", e)
    if added:
        busy_status = f"Локальные MP4 добавлены: {added}"

class BridgeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"  # Без chunked encoding для ESP32!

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
                    "title": "Tap Find to search TikTok!", "region": "GL", "likes": 0, "frames": 0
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
            rows = "<p style='color:#94a3b8'>Лента пуста — введите любой запрос ниже.</p>"

        mode_lbl = "Сначала RU (Россия/кириллица)" if ru_only_mode else "Весь мир (ALL)"
        ph = "Например: приколы, котики, москва" if ru_only_mode else "Например: esp32, cyd, cats, memes, drift"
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
<p>Локальный адрес (ПК): <span class='ok'>http://{ip}:{PORT}</span> | На Render: <b>https://ИМЯ.onrender.com</b></p>
<p>Режим: <b>{mode_lbl}</b> &nbsp;
<a class='btn blue' href='/mode?ru=0'>Весь мир</a>
<a class='btn' href='/mode?ru=1'>Сначала RU</a></p>
<p>Статус: <b>{st_html}</b> | Клипов: <b>{len(feed)}/{MAX_FEED_ITEMS}</b></p></div>

<div class='card'><h3>Поиск видео в TikTok</h3>
<form method='POST' action='/fetch'>
<input type='text' name='kw' placeholder='{ph}'>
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
        start_kw = "россия приколы" if ru_only_mode else "trending"
        threading.Thread(target=fetch_tiktoks, args=(start_kw, 4, ru_only_mode), daemon=True).start()
    print(f"CYD TikTok Bridge listening on 0.0.0.0:{PORT}")
    ThreadingHTTPServer(("0.0.0.0", PORT), BridgeHandler).serve_forever()
