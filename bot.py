import os, re, shutil, tempfile, time, logging, threading, json
from html import escape as esc
import requests
import yt_dlp

TOKEN = os.environ.get("BOT_TOKEN", "").strip()
API = f"https://api.telegram.org/bot{TOKEN}"
MAX_UPLOAD = 47 * 1024 * 1024

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("ytbot")

URL_RE = re.compile(r"https?://\S+")
STATE = {}

WELCOME = """أهلاً بيك 👋

المواقع المتاحه:

<b>YouTube</b>
<b>TikTok</b>
<b>Facebook</b>
<b>Instagram</b> Reels - Story
<b>Threads</b>
<b>X (Twitter)</b>
<b>Snapchat</b>
<b>Pinterest</b>
<b>Reddit</b>
<b>Vimeo</b>
<b>SoundCloud</b>"""

SITES_HINT = {
    "tiktok": "TikTok", "instagram": "Instagram", "facebook": "Facebook",
    "twitter": "X", "x.com": "X", "snapchat": "Snapchat", "pinterest": "Pinterest",
    "threads": "Threads", "reddit": "Reddit", "vimeo": "Vimeo",
    "soundcloud": "SoundCloud", "youtube": "YouTube", "youtu.be": "YouTube",
}


def api(method, **kwargs):
    try:
        return requests.post(f"{API}/{method}", data=kwargs, timeout=120).json()
    except Exception as e:
        log.warning("%s failed: %s", method, e)
        return {}


def send_message(chat_id, text, reply_to=None, markup=None, parse_mode=None):
    data = {"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"}
    if parse_mode:
        data["parse_mode"] = parse_mode
    if reply_to:
        data["reply_to_message_id"] = reply_to
    if markup:
        data["reply_markup"] = json.dumps(markup)
    return api("sendMessage", **data)


def fmt_duration(sec):
    try:
        sec = int(sec or 0)
    except Exception:
        return ""
    if sec <= 0:
        return ""
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def fmt_views(n):
    try:
        n = int(n)
    except Exception:
        return ""
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}".rstrip("0").rstrip(".") + " مليون"
    if n >= 1_000:
        return f"{n / 1_000:.0f} ألف"
    return str(n)


def preview_caption(info):
    title = (info.get("title") or "").strip()[:200]
    dur = fmt_duration(info.get("duration"))
    views = fmt_views(info.get("view_count"))
    body = f"<b>{esc(title)}</b>" if title else ""
    lines = []
    if dur:
        lines.append(f"⏱ المدة: {dur}")
    if views:
        lines.append(f"👁 المشاهدات: {views}")
    if lines:
        body = (body + "\n\n" if body else "") + "\n".join(lines)
    return body


def send_preview(chat_id, info, reply_to=None):
    caption = preview_caption(info)
    if not caption:
        return
    thumb = info.get("thumbnail")
    ok = False
    if thumb:
        data = {"chat_id": chat_id, "photo": thumb, "caption": caption, "parse_mode": "HTML"}
        if reply_to:
            data["reply_to_message_id"] = reply_to
        ok = bool(api("sendPhoto", **data).get("ok"))
        if not ok:
            try:
                blob = requests.get(thumb, timeout=30).content
                if blob and len(blob) < 5 * 1024 * 1024:
                    form = {"chat_id": chat_id, "caption": caption, "parse_mode": "HTML"}
                    if reply_to:
                        form["reply_to_message_id"] = reply_to
                    r = requests.post(f"{API}/sendPhoto", data=form,
                                      files={"photo": ("thumb.jpg", blob)}, timeout=120)
                    ok = bool(r.json().get("ok"))
            except Exception as e:
                log.warning("thumb fallback failed: %s", e)
    if not ok:
        send_message(chat_id, caption, reply_to, parse_mode="HTML")


def send_file(chat_id, path, as_audio, reply_to=None, title=None):
    size = os.path.getsize(path)
    if size > MAX_UPLOAD:
        send_message(chat_id, f"الملف طلع {size/1048576:.0f} ميجا، وتليجرام مسموح له ٥٠ ميجا بس.", reply_to)
        return False
    method = "sendAudio" if as_audio else "sendVideo"
    field = "audio" if as_audio else "video"
    with open(path, "rb") as f:
        files = {field: (os.path.basename(path), f)}
        data = {"chat_id": chat_id, "supports_streaming": "true"}
        if reply_to:
            data["reply_to_message_id"] = reply_to
        if title:
            data["title"] = title[:1000]
        r = requests.post(f"{API}/{method}", data=data, files=files, timeout=900)
    if r.status_code != 200:
        log.warning("upload failed: %s %s", r.status_code, r.text[:200])
        send_message(chat_id, "الملف مش عايز يترفع، جرّب جودة أقل.", reply_to)
        return False
    return True


def probe(url):
    opts = {"quiet": True, "no_warnings": True, "noplaylist": True, "socket_timeout": 30}
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False)


def qualities(info):
    hs = set()
    for f in info.get("formats") or []:
        h = f.get("height")
        if f.get("vcodec") not in (None, "none") and h:
            hs.add(int(h))
    return sorted(hs, reverse=True)


def do_download(chat_id, url, as_audio, height, reply_to, title_hint=None, choice_msg=None):
    workdir = tempfile.mkdtemp(prefix="dl_")
    try:
        out = os.path.join(workdir, "%(title).60s.%(ext)s")
        opts = {
            "outtmpl": out, "quiet": True, "no_warnings": True, "noplaylist": True,
            "max_filesize": MAX_UPLOAD, "socket_timeout": 30, "retries": 3,
        }
        if as_audio:
            opts["format"] = "bestaudio/best"
            opts["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}]
        else:
            if height:
                opts["format"] = (f"bv*[height<={height}][ext=mp4]+ba[ext=m4a]/"
                                  f"b[height<={height}][ext=mp4]/bv*[height<={height}]+ba/b[height<={height}]/b")
            else:
                opts["format"] = "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b"
            opts["merge_output_format"] = "mp4"
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            path = ydl.prepare_filename(info)
        if as_audio:
            base, _ = os.path.splitext(path)
            for ext in (".mp3", ".m4a", ".opus", ".webm"):
                if os.path.exists(base + ext):
                    path = base + ext
                    break
        if not os.path.exists(path):
            files = [os.path.join(workdir, f) for f in os.listdir(workdir)]
            if not files:
                raise RuntimeError("no file")
            path = files[0]
        if send_file(chat_id, path, as_audio, reply_to, title_hint or info.get("title")):
            if choice_msg:
                api("deleteMessage", chat_id=chat_id, message_id=choice_msg)
    except Exception as e:
        log.warning("download failed: %s", e)
        send_message(chat_id, "معرفتش أحمّله. جرّب لينك تاني.", reply_to)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def handle_url(chat_id, url, reply_to):
    search = send_message(chat_id, "جاري البحث 🔍", reply_to)
    search_id = ((search or {}).get("result") or {}).get("message_id")
    try:
        info = probe(url)
    except Exception as e:
        log.warning("probe failed: %s", e)
        if search_id:
            api("deleteMessage", chat_id=chat_id, message_id=search_id)
        send_message(chat_id, "اللينك ده مش متاح للتحميل من هنا.", reply_to)
        return
    STATE[chat_id] = {"url": url, "title": info.get("title"), "reply_to": reply_to,
                      "qualities": qualities(info), "choice_msg": None}
    send_preview(chat_id, info, reply_to)
    chooser = send_message(chat_id, "اختر نوع التحميل:", reply_to,
                           markup={"inline_keyboard": [[
                               {"text": "MP4 فيديو", "callback_data": "type:mp4"},
                               {"text": "MP3 صوت", "callback_data": "type:mp3"}]]})
    STATE[chat_id]["choice_msg"] = ((chooser or {}).get("result") or {}).get("message_id")
    if search_id:
        api("deleteMessage", chat_id=chat_id, message_id=search_id)


def handle_callback(cb):
    chat_id = cb["message"]["chat"]["id"]
    data = cb.get("data") or ""
    msg_id = cb["message"]["message_id"]
    api("answerCallbackQuery", callback_query_id=cb["id"])
    st = STATE.get(chat_id)
    if not st:
        send_message(chat_id, "ابعتلي اللينك تاني من فضلك.", msg_id)
        return
    reply_to = st.get("reply_to") or msg_id
    choice = st.get("choice_msg") or msg_id
    if data == "type:mp3":
        threading.Thread(target=do_download, args=(chat_id, st["url"], True, None, reply_to, st.get("title"), choice), daemon=True).start()
    elif data == "type:mp4":
        qs = st.get("qualities") or []
        if not qs:
            threading.Thread(target=do_download, args=(chat_id, st["url"], False, None, reply_to, st.get("title"), choice), daemon=True).start()
            return
        rows, row = [], []
        for q in qs:
            row.append({"text": f"{q}p", "callback_data": f"q:{q}"})
            if len(row) == 3:
                rows.append(row); row = []
        if row:
            rows.append(row)
        picker = send_message(chat_id, "اختر الجودة:", reply_to, markup={"inline_keyboard": rows})
        qid = ((picker or {}).get("result") or {}).get("message_id")
        if qid:
            st["choice_msg"] = qid
            if msg_id != qid:
                api("deleteMessage", chat_id=chat_id, message_id=msg_id)
    elif data.startswith("q:"):
        q = int(data.split(":")[1])
        threading.Thread(target=do_download, args=(chat_id, st["url"], False, q or None, reply_to, st.get("title"), choice), daemon=True).start()


def handle(update):
    if "callback_query" in update:
        handle_callback(update["callback_query"])
        return
    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return
    chat_id = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()
    reply_to = msg["message_id"]
    if text.startswith("/start") or text.startswith("/help"):
        send_message(chat_id, WELCOME, reply_to, parse_mode="HTML")
        return
    m = URL_RE.search(text)
    if not m:
        send_message(chat_id, "ابعتلي لينك فيديو.", reply_to)
        return
    threading.Thread(target=handle_url, args=(chat_id, m.group(0), reply_to), daemon=True).start()



def start_health_server():
    import http.server, socketserver
    port = int(os.environ.get("PORT", "7860"))

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass

    class S(socketserver.ThreadingTCPServer):
        allow_reuse_address = True

    try:
        srv = S(("0.0.0.0", port), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        log.info("health server on %s", port)
    except Exception as e:
        log.warning("health server failed: %s", e)


def keepalive():
    host = os.environ.get("SPACE_HOST")
    if not host:
        return
    url = f"https://{host}/"
    while True:
        try:
            requests.get(url, timeout=20)
        except Exception as e:
            log.warning("keepalive: %s", e)
        time.sleep(240)


def main():
    if not TOKEN:
        raise SystemExit("BOT_TOKEN missing")
    log.info("bot v5 starting")
    start_health_server()
    threading.Thread(target=keepalive, daemon=True).start()
    offset = None
    while True:
        try:
            params = {"timeout": 50}
            if offset:
                params["offset"] = offset
            r = requests.get(f"{API}/getUpdates", params=params, timeout=70).json()
            for update in r.get("result", []):
                offset = update["update_id"] + 1
                threading.Thread(target=handle, args=(update,), daemon=True).start()
        except Exception as e:
            log.warning("poll error: %s", e)
            time.sleep(3)


if __name__ == "__main__":
    main()
