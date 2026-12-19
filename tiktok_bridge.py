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
MAX_SECONDS = 20          # макс. длина ролика в секундах
JPEG_Q = 10               # качество JPEG (2..31; меньше = лучше)
MAX_FRAME_BYTES = 24000
MAX_FEED_ITEMS = 25
MAX_UPLOAD_BYTES = 40 * 1024 * 1024  # лимит 40 MB (бережет 512 MB RAM на Render)

feed_lock = threading.Lock()
conv_lock = threading.Lock()
busy_status = "Готов — загрузите свой клип (.mp4) ниже!"
ru_only_mode = False

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

def clean_text(text: str, max_len: int = 60, fallback: str = "") -> str:
    s = re.sub(r"[\r\n\t]+", " ", str(text or ""))
    s = "".join(ch for ch in s if ord(ch) <= 0xFFFF and ord(ch) >= 0x20)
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
    raw, err = proc.communicate(timeout=120)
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
        raise RuntimeError("Не удалось извлечь JPEG-кадры")
    return frames

def parse_multipart(content_type: str, body: bytes):
    """Разбор multipart/form-data без устаревшего модуля cgi."""
    m = re.search(r'boundary=(?:"([^"]+)"|([^;\s]+))', content_type or "")
    if not m:
        return None, None, "", ""
    boundary = (m.group(1) or m.group(2)).encode("latin1")
    filename, file_bytes, title_val, author_val = None, None, "", ""
    for part in body.split(b"--" + boundary):
        if b"\r\n\r\n" not in part:
            continue
        hdr_raw, content = part.split(b"\r\n\r\n", 1)
        if content.endswith(b"\r\n"):
            content = content[:-2]
        hdr_str = hdr_raw.decode("utf-8", "ignore")
        fn_m = re.search(r'filename="([^"]*)"', hdr_str)
        name_m = re.search(r'name="([^"]*)"', hdr_str)
        if fn_m and fn_m.group(1):
            filename = os.path.basename(fn_m.group(1))
            file_bytes = content
        elif name_m:
            if name_m.group(1) == "title":
                title_val = content.decode("utf-8", "ignore").strip()
            elif name_m.group(1) == "author":
                author_val = content.decode("utf-8", "ignore").strip()
    return filename, file_bytes, title_val, author_val

def process_uploaded_video(tmp_path: str, orig_name: str, custom_title: str, custom_author: str):
    """Конвертирует загруженный пользователем файл (.mp4/.mov/.webm или готовый .cydv)."""
    global busy_status
    if not conv_lock.acquire(timeout=40):
        busy_status = "Сервер занят, попробуйте через минуту"
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        return
    try:
        vid = f"up_{int(time.time())}"
        out_cydv = os.path.join(CACHE_DIR, f"{vid}.cydv")
        low = orig_name.lower()

        if low.endswith(".cydv"):
            os.replace(tmp_path, out_cydv)
            frames = 0
            with open(out_cydv, "rb") as f:
                while True:
                    h = f.read(4)
                    if len(h) < 4:
                        break
                    fl = struct.unpack(">I", h)[0]
                    if fl == 0 or fl > 100000:
                        break
                    f.seek(fl, 1)
                    frames += 1
        else:
            busy_status = f"Конвертация {orig_name}..."
            frames = convert_to_cydv(tmp_path, out_cydv)

        base_name = os.path.splitext(orig_name)[0]
        raw_title = clean_text(custom_title or base_name, 90, "Clip")
        author = clean_text(custom_author, 20, "me")
        with feed_lock:
            feed = load_feed()
            feed.insert(0, {
                "id": vid,
                "file": f"{vid}.cydv",
                "user": "@" + author,
                "raw_title": raw_title,
                "title": clean_text(raw_title, 58, "Clip"),
                "region": "UP",
                "likes": 0,
                "frames": frames,
            })
            save_feed(feed)
        busy_status = f"Готово! Добавлено «{raw_title}» ({frames} кадров)"
    except Exception as e:
        busy_status = f"Ошибка конвертации: {e}"
        print("[UPLOAD ERR]", e)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        conv_lock.release()

def fetch_tiktoks(keyword: str = "trending", max_add: int = 3, use_ru: bool = False) -> dict:
    """Дополнительный автопоиск (TikWM -> YT-Shorts). Может блокироваться на Render."""
    global busy_status
    kw = (keyword or "").strip() or ("россия приколы" if use_ru else "trending")
    if not conv_lock.acquire(timeout=20):
        return {"ok": False, "error": "busy", "added": 0}
    try:
        busy_status = f"Поиск: {kw}..."
        new_items = []
        with feed_lock:
            existing_ids = {it["id"] for it in load_feed()}

        # 1) TikWM через curl_cffi
        if HAS_CFFI:
            try:
                hdrs = {"User-Agent": UA, "Referer": "https://www.tikwm.com/", "Origin": "https://www.tikwm.com"}
                r = cffi_requests.get(
                    "https://www.tikwm.com/api/feed/search",
                    params={"keywords": kw, "count": 15, "cursor": 0},
                    headers=hdrs, impersonate="chrome", timeout=18
                )
                if r.status_code == 200:
                    vids = ((r.json().get("data") or {}).get("videos")) or []
                    for v in vids:
                        if len(new_items) >= max_add:
                            break
                        vid = str(v.get("video_id") or "")
                        play_url = v.get("play") or v.get("wmplay")
                        if not vid or vid in existing_ids or not play_url:
                            continue
                        tmp_mp4 = os.path.join(CACHE_DIR, f"{vid}.mp4")
                        out_cydv = os.path.join(CACHE_DIR, f"{vid}.cydv")
                        try:
                            vr = cffi_requests.get(play_url, headers={"User-Agent": UA, "Referer": "https://www.tikwm.com/"}, impersonate="chrome", stream=True, timeout=25)
                            if vr.status_code != 200:
                                continue
                            with open(tmp_mp4, "wb") as f:
                                for ch in vr.iter_content(65536):
                                    if ch:
                                        f.write(ch)
                            frames = convert_to_cydv(tmp_mp4, out_cydv)
                            au = clean_text((v.get("author") or {}).get("unique_id"), 20, "tiktok")
                            tt = clean_text(v.get("title"), 90, "TikTok")
                            new_items.append({
                                "id": vid, "file": f"{vid}.cydv", "user": "@" + au,
                                "raw_title": tt, "title": clean_text(tt, 58, "TikTok"),
                                "region": (v.get("region") or "GL").upper(),
                                "likes": int(v.get("digg_count") or 0), "frames": frames,
                            })
                            existing_ids.add(vid)
                        except Exception:
                            pass
                        finally:
                            if os.path.exists(tmp_mp4):
                                os.remove(tmp_mp4)
            except Exception as e:
                print("[TIKWM ERR]", e)

        if new_items:
            with feed_lock:
                feed = new_items + load_feed()
                save_feed(feed)
                total = len(feed)
            busy_status = f"Найдено через TikWM: +{len(new_items)}"
            return {"ok": True, "added": len(new_items), "total": total}

        busy_status = "Внешний поиск заблокирован IP Render — загрузите .mp4 вручную выше!"
        with feed_lock:
            total = len(load_feed())
        return {"ok": False, "error": "blocked_by_ip", "added": 0, "total": total}
    finally:
        conv_lock.release()

def add_from_url(url: str):
    global busy_status
    if not conv_lock.acquire(timeout=20):
        busy_status = "Сервер занят"
        return
    vid = f"url_{int(time.time())}"
    tmp_mp4 = os.path.join(CACHE_DIR, f"{vid}.mp4")
    out_cydv = os.path.join(CACHE_DIR, f"{vid}.cydv")
    try:
        busy_status = "Скачивание по ссылке..."
        res = subprocess.run(
            ["yt-dlp", "--no-warnings", "-f", "mp4[height<=720]/mp4/best", "--print-json", "-o", tmp_mp4, url],
            capture_output=True, text=True, timeout=120
        )
        if res.returncode != 0 or not os.path.exists(tmp_mp4):
            raise RuntimeError((res.stderr or "yt-dlp error")[:180])
        meta = {}
        try:
            meta = json.loads(res.stdout.strip().splitlines()[-1])
        except Exception:
            pass
        frames = convert_to_cydv(tmp_mp4, out_cydv)
        au = clean_text(meta.get("uploader") or meta.get("creator"), 20, "video")
        tt = clean_text(meta.get("title"), 90, "Clip")
        with feed_lock:
            feed = load_feed()
            feed.insert(0, {
                "id": vid, "file": f"{vid}.cydv", "user": "@" + au,
                "raw_title": tt, "title": clean_text(tt, 58, "Clip"),
                "region": "URL", "likes": int(meta.get("like_count") or 0), "frames": frames,
            })
            save_feed(feed)
        busy_status = f"Добавлено: @{au}"
    except Exception as e:
        busy_status = f"Ошибка URL (лучше загрузите .mp4 файлом): {e}"
    finally:
        if os.path.exists(tmp_mp4):
            os.remove(tmp_mp4)
        conv_lock.release()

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
            self.send_response(302); self.send_header("Location", "/"); self.end_headers()
            return

        if parsed.path == "/api/search":
            q = (qs.get("q", [""])[0]).strip()
            res = fetch_tiktoks(q, 3, use_ru=ru_only_mode)
            return self.send_json(res, 200 if res.get("ok") else 500)

        if parsed.path == "/api/meta":
            with feed_lock:
                feed = load_feed()
            if not feed:
                return self.send_json({
                    "total": 0, "index": 0, "user": "@empty",
                    "title": "Загрузите .mp4 в веб-панели", "region": "UP", "likes": 0, "frames": 0
                })
            try:
                idx = int(qs.get("idx", ["0"])[0]) % len(feed)
            except ValueError:
                idx = 0
            it = feed[idx]
            return self.send_json({
                "total": len(feed), "index": idx, "user": it["user"],
                "title": it["title"], "region": it.get("region", "UP"),
                "likes": it.get("likes", 0), "frames": it.get("frames", 0),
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
            interval = 1.0 / FPS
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
                        if dt < interval:
                            time.sleep(interval - dt)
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
            self.send_response(302); self.send_header("Location", "/"); self.end_headers()
            return

        with feed_lock:
            feed = load_feed()

        rows = ""
        for i, it in enumerate(feed):
            u = html.escape(str(it.get("user", "@user")))
            rg = html.escape(str(it.get("region", "UP")))
            tt = html.escape(str(it.get("raw_title") or it.get("title") or ""))
            fn = urllib.parse.quote(str(it.get("file", "")))
            vid = urllib.parse.quote(str(it.get("id", "")))
            rows += (
                f"<div class='row'><div><b>#{i+1} {u}</b> [{rg}]<br>"
                f"<small>{tt} ({it.get('frames',0)} кадров)</small></div>"
                f"<div><a class='btn blue' href='/dl?f={fn}'>Скачать .cydv</a> "
                f"<a class='del' href='/del?id={vid}'>X</a></div></div>"
            )
        if not rows:
            rows = "<p style='color:#94a3b8'>Лента пуста — загрузите любой .mp4 файл выше!</p>"

        st_html = html.escape(busy_status)
        page = f"""<!DOCTYPE html><html><head><meta charset='utf-8'>
<meta name='viewport' content='width=device-width,initial-scale=1'>
<title>CYD Video Uploader</title><style>
body{{background:#0f172a;color:#f1f5f9;font-family:sans-serif;max-width:680px;margin:0 auto;padding:16px}}
.card{{background:#1e293b;border-radius:12px;padding:14px;margin-bottom:12px}}
input[type=text],input[type=file]{{width:100%;box-sizing:border-box;padding:9px;border-radius:6px;border:0;margin:6px 0;background:#334155;color:#fff}}
button,.btn{{background:#22c55e;color:#052e16;font-weight:bold;border:0;border-radius:6px;padding:9px 14px;cursor:pointer;text-decoration:none;font-size:13px}}
.pink{{background:#ec4899;color:#fff}}.blue{{background:#3b82f6;color:#fff}}
.del{{background:#ef4444;color:#fff;padding:7px 10px;border-radius:6px;text-decoration:none;font-size:12px}}
.row{{display:flex;justify-content:space-between;align-items:center;padding:8px 0;border-bottom:1px solid #334155;gap:8px}}
</style></head><body>
<div class='card'><h2>CYD TikTok — Загрузка клипов</h2>
<p>Статус: <b>{st_html}</b> | В ленте: <b>{len(feed)}/{MAX_FEED_ITEMS}</b></p>
<p><small>После конвертации можно смотреть сразу по Wi-Fi или нажать <b>«Скачать .cydv»</b> и закинуть на 4GB SD в <code>/tiktok/</code>.</small></p></div>

<div class='card'><h3>1. Загрузить свой клип (100% без ошибок!)</h3>
<form method='POST' action='/upload_video' enctype='multipart/form-data'>
<input type='file' name='video' accept='video/*,.mp4,.mov,.webm,.mkv,.cydv' required>
<input type='text' name='title' placeholder='Подпись (необязательно)'>
<input type='text' name='author' placeholder='Ник автора (необязательно)'>
<button type='submit'>Загрузить и конвертировать для CYD</button></form></div>

<div class='card'><h3>2. Запасной вариант: ссылка или поиск</h3>
<form method='POST' action='/add_url' style='margin-bottom:10px'>
<input type='text' name='url' placeholder='Ссылка TikTok / Shorts / другое'>
<button type='submit' class='blue'>Скачать по ссылке (yt-dlp)</button></form>
<form method='POST' action='/fetch'>
<input type='text' name='kw' placeholder='Поисковый запрос (например: esp32, cats)'>
<button type='submit' class='pink'>Попробовать автопоиск TikWM</button></form></div>

<div class='card'><h3>Лента ({len(feed)} клипов)</h3>{rows}</div>
</body></html>"""
        raw = page.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        global busy_status
        ln = int(self.headers.get("Content-Length", "0"))
        if ln > MAX_UPLOAD_BYTES:
            busy_status = "Файл слишком большой (макс. 40 MB)"
            self.send_response(413); self.end_headers(); return
        body = self.rfile.read(ln)

        if self.path == "/upload_video":
            fn, data, title_val, author_val = parse_multipart(self.headers.get("Content-Type", ""), body)
            if fn and data:
                ext = os.path.splitext(fn)[1].lower() or ".mp4"
                tmp_path = os.path.join(CACHE_DIR, f"raw_{int(time.time()*1000)}{ext}")
                with open(tmp_path, "wb") as f:
                    f.write(data)
                busy_status = f"Получен {fn}, запускаю ffmpeg..."
                threading.Thread(target=process_uploaded_video, args=(tmp_path, fn, title_val, author_val), daemon=True).start()
            else:
                busy_status = "Не удалось прочитать файл"
            self.send_response(302); self.send_header("Location", "/"); self.end_headers()
            return

        form = urllib.parse.parse_qs(body.decode("utf-8", "ignore"))
        if self.path == "/fetch":
            kw = (form.get("kw", [""])[0]).strip()
            threading.Thread(target=fetch_tiktoks, args=(kw, 3, ru_only_mode), daemon=True).start()
        elif self.path == "/add_url":
            u = (form.get("url", [""])[0]).strip()
            if u:
                threading.Thread(target=add_from_url, args=(u,), daemon=True).start()
        self.send_response(302); self.send_header("Location", "/"); self.end_headers()

if __name__ == "__main__":
    print(f"CYD Video Uploader listening on 0.0.0.0:{PORT} | curl_cffi={HAS_CFFI}")
    ThreadingHTTPServer(("0.0.0.0", PORT), BridgeHandler).serve_forever()
