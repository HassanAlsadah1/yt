"""
سيرفر يوتيوب للاختصار «تحميل».
  /info?url=…&key=…        → العنوان + قائمة الجودات مع الحجم
  /dl?url=…&q=1080&key=…   → المقطع يتدفّق للجوال من أول ثانية (صوت+صورة مدموجين بدون تحويل)
الجودة: 1080p وأقل = H.264 (يشتغل بكل آيفون). فوق 1080p = AV1 (آيفون 15 برو وأحدث) بدون تحويل.
"""
import os, re, gc, time, subprocess, tempfile, threading, shutil, urllib.request, urllib.error, urllib.parse
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from fastapi import FastAPI, Query, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
import yt_dlp

app = FastAPI()
KEY = os.environ.get("KEY", "")
COOKIES = None
if os.environ.get("YT_COOKIES"):
    f = tempfile.NamedTemporaryFile("w", delete=False, suffix=".txt")
    f.write(os.environ["YT_COOKIES"].replace("\\n", "\n")); f.close()
    COOKIES = f.name
# طلب يوتيوب واحد بكل مرة: الذاكرة المجانية ٥١٢ ميقا بس (deno + node ياكلون)
LOCK = threading.Lock()
MAX_BYTES = 2 * 1024 ** 3  # فوق ٢ قيقا الاختصار ممكن ينهار


def check(key):
    if KEY and key != KEY:
        raise HTTPException(403, "مفتاح غلط")


def extract(url, use_cookies=True):
    # deno = محرك JS اللي يحتاجه yt-dlp عشان يفك توقيعات يوتيوب ويطلع كل الجودات
    opts = {"quiet": True, "skip_download": True, "noplaylist": True, "ignore_no_formats_error": True, "format": "bv*+ba/b"}
    if COOKIES and use_cookies:
        opts["cookiefile"] = COOKIES
    try:
        with LOCK, yt_dlp.YoutubeDL(opts) as y:
            return y.extract_info(url, download=False)
    except Exception as e:
        msg = str(e)
        if "Sign in to confirm" in msg or "bot" in msg:
            raise HTTPException(503, "يوتيوب حاسب السيرفر بوت: لازم نحدّث الكوكيز")
        raise HTTPException(400, "ما قدرت أفتح المقطع: " + msg[-200:])


CACHE = {}  # نتذكر المقطع ١٠ دقايق: /info و /dl لنفس الرابط ما يفتحون يوتيوب مرتين


def extract_opts(url):
    now = time.time()
    for k in [k for k, v in CACHE.items() if now - v[0] > 600]:
        CACHE.pop(k, None)
    if url in CACHE:
        return CACHE[url][1]
    r = _extract_opts(url)
    if r and any(x["q"] != "audio" for x in r[1]):
        CACHE[url] = (now, r)
    return r


KEEP = ("format_id", "url", "http_headers", "filesize", "filesize_approx", "tbr", "abr", "vcodec", "acodec", "height", "width", "fps", "ext")


def slim(i):
    """معلومات يوتيوب كاملة تاكل ذاكرة كثير (ترجمات وصور…): نخلي بس اللي نحتاجه"""
    if not i:
        return {}
    return {"title": i.get("title"), "uploader_id": i.get("uploader_id"), "channel": i.get("channel"),
            "uploader": i.get("uploader"), "duration": i.get("duration"), "height": i.get("height"), "width": i.get("width"),
            "formats": [{k: f.get(k) for k in KEEP} for f in (i.get("formats") or [])]}


def _extract_opts(url):
    """يوتيوب أحياناً يرجّع صوت بس في طلب واحد: نعيد المحاولة لين تطلع جودات فيديو"""
    # لو الكوكيز انتهت نجرّب بدونها (أداة PO Token أحياناً تكفي لحالها)
    last = None
    for use_cookies in ((True, False, True) if COOKIES else (False, False, False)):
        i = slim(extract(url, use_cookies))
        gc.collect()
        o = pick(i)
        last = (i, o)
        if any(x["q"] != "audio" for x in o):
            break
    return last


CHUNK = 4 * 1024 * 1024  # يوتيوب يبطّئ الطلب الطويل، فنسحب المقطع قطع صغيرة
PAR = 4                   # ٤ قطع بنفس الوقت لكل مسار (صوت/صورة)


def fetch_range(url, hdr, a, b):
    for n in range(4):
        try:
            req = urllib.request.Request(url, headers={**hdr, "Range": f"bytes={a}-{b}"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 416:
                return b""
            if n == 3:
                raise
        except Exception:
            if n == 3:
                raise


def feeder(url, hdr, size, path, stop):
    """يحمّل المسار قطع بالتوازي ويكتبها بالترتيب في أنبوب يقرأ منه ffmpeg"""
    try:
        with open(path, "wb") as out, ThreadPoolExecutor(PAR) as ex:
            pos, futs = 0, deque()

            def more():
                nonlocal pos
                if size and pos >= size:
                    return
                end = pos + CHUNK - 1
                if size:
                    end = min(end, size - 1)
                futs.append(ex.submit(fetch_range, url, hdr, pos, end))
                pos = end + 1

            for _ in range(PAR):
                more()
            while futs and not stop.is_set():
                data = futs.popleft().result()
                if not data:
                    break
                out.write(data)
                if not size and len(data) < CHUNK:
                    break
                more()
            for f in futs:
                f.cancel()
    except Exception:
        pass


def size_of(f, dur):
    s = f.get("filesize") or f.get("filesize_approx")
    if not s and f.get("tbr") and dur:
        s = f["tbr"] * 1000 / 8 * dur
    return int(s or 0)


def pick(info):
    """يرجّع خيارات الجودة: لكل ارتفاع أفضل فيديو + أفضل صوت m4a"""
    fmts = info.get("formats") or []
    dur = info.get("duration") or 0
    audio = [f for f in fmts if f.get("vcodec") == "none" and (f.get("acodec") or "").startswith("mp4a")]
    audio.sort(key=lambda f: f.get("abr") or 0, reverse=True)
    a = audio[0] if audio else None
    opts = []
    ladder = (2160, 1440, 1080, 720, 480, 360, 240)
    def lvl(f):
        # الشورتس عمودية، وبعض المقاطع أبعادها غريبة (854×470): ناخذ الضلع الأقصر ونقرّبه لأقرب جودة معروفة
        p = min(f.get("height") or 0, f.get("width") or 99999)
        return min(ladder, key=lambda l: abs(l - p)) if p else 0
    for h in ladder:
        cands = [f for f in fmts if f.get("acodec") == "none" and f.get("vcodec") not in (None, "none") and lvl(f) == h]
        # فوق 1080 = AV1 (آيفونك يدعمه). 1080 وأقل = H.264، ولو ما فيه ناخذ AV1
        prefs = ("av01",) if h > 1080 else ("avc1", "av01")
        vids = []
        for want in prefs:
            vids = [f for f in cands if (f.get("vcodec") or "").startswith(want)]
            if vids:
                break
        if not vids:
            continue
        vids.sort(key=lambda f: (f.get("fps") or 0, f.get("tbr") or 0), reverse=True)
        v = vids[0]
        total = size_of(v, dur) + (size_of(a, dur) if a else 0)
        opts.append({"q": str(h), "v": v["format_id"], "a": a["format_id"] if a else None, "size": total, "codec": (v.get("vcodec") or "")[:4]})
    if a:
        opts.append({"q": "audio", "v": None, "a": a["format_id"], "size": size_of(a, dur), "codec": "aac"})
    return opts


def human(n):
    if not n:
        return "?"
    if n >= 1024 ** 3:
        return f"{n / 1024 ** 3:.1f}GB"
    return f"{max(1, round(n / 1024 ** 2))}MB"


def label(o):
    name = {"2160": "4K", "1440": "2K", "audio": "صوت فقط"}.get(o["q"], o["q"] + "p")
    warn = " ⚠️" if o["size"] > MAX_BYTES else ""
    return f"{name} · {human(o['size'])}{warn}"


def is_shorts(url, info):
    if "/shorts/" in url:
        return True
    return (info.get("duration") or 999) <= 180 and (info.get("height") or 0) > (info.get("width") or 0)


@app.get("/")
def home():
    return {"ok": True, "cookies": bool(COOKIES)}


@app.get("/igembed")
def igembed(code: str):
    """يجيب صفحة عرض بوست إنستقرام لسيرفر Vercel (إنستقرام يرفض سيرفرات Vercel). صفحات عامة بس، فما تحتاج مفتاح"""
    if not re.fullmatch(r"[A-Za-z0-9_-]{5,40}", code):
        raise HTTPException(400, "كود غلط")
    req = urllib.request.Request(f"https://www.instagram.com/p/{code}/embed/captioned/", headers={
        "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1",
        "Accept": "text/html", "Accept-Language": "en-US,en;q=0.9"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            body = r.read().decode("utf-8", "replace")
    except Exception as e:
        raise HTTPException(502, "ما قدرت أجيب البوست: " + str(e)[:100])
    from fastapi.responses import PlainTextResponse
    return PlainTextResponse(body)


@app.get("/fmts")
def fmts(url: str, key: str = ""):
    check(key)
    i = extract(url)
    return [[f.get("format_id"), f.get("vcodec"), f.get("acodec"), f.get("width"), f.get("height"), f.get("ext")] for f in i.get("formats") or []]


@app.get("/info")
def info(url: str, key: str = ""):
    check(key)
    i, opts = extract_opts(url)
    if not opts:
        raise HTTPException(400, "ما لقيت جودة مناسبة للمقطع")
    vids = [o for o in opts if o["q"] != "audio"]
    # أعلى جودة تحت ٢ قيقا = الافتراضي (والشورتس ينزل فيه على طول)
    best = next((o for o in vids if o["size"] <= MAX_BYTES), vids[-1] if vids else opts[-1])
    return JSONResponse({
        "ok": True,
        "title": i.get("title"), "channel": i.get("channel") or i.get("uploader"),
        "account": (i.get("uploader_id") or i.get("channel") or "youtube").lstrip("@"),
        "duration": i.get("duration"), "shorts": is_shorts(url, i), "mode": "shorts" if is_shorts(url, i) else "menu", "best": best["q"],
        "options": [{"q": o["q"], "label": label(o), "size": o["size"], "big": o["size"] > MAX_BYTES} for o in opts],
        "labels": [label(o) for o in opts], "qs": [o["q"] for o in opts],
    })


@app.get("/dl")
def dl(url: str, q: str = "best", key: str = "", acc: str = ""):
    check(key)
    i, opts = extract_opts(url)
    if q == "best":
        vids = [o for o in opts if o["q"] != "audio"]
        o = next((x for x in vids if x["size"] <= MAX_BYTES), vids[-1] if vids else None)
    else:
        # q ممكن يكون رقم الجودة أو النص اللي اختاره من القائمة ("1080p · 122MB")
        qq = q.split(" ·")[0].strip()
        o = next((x for x in opts if x["q"] == q or label(x).split(" ·")[0].strip() == qq), None)
    if not o:
        raise HTTPException(400, "الجودة المطلوبة مو متوفرة")
    fm = {f["format_id"]: f for f in i.get("formats") or []}
    tag = "@" + (acc or (i.get("uploader_id") or i.get("channel") or "youtube")).lstrip("@")
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error"]
    tmp = tempfile.mkdtemp()
    stop = threading.Event()
    feeds = []
    for n, fid in enumerate((o["v"], o["a"])):
        if not fid:
            continue
        f = fm[fid]
        path = os.path.join(tmp, f"in{n}")
        os.mkfifo(path)
        feeds.append((f["url"], dict(f.get("http_headers") or {}), int(f.get("filesize") or 0), path))
        cmd += ["-i", path]
    if o["v"] and o["a"]:
        cmd += ["-map", "0:v:0", "-map", "1:a:0"]
    title = i.get("title") or "youtube"
    cmd += ["-c", "copy",
            "-metadata", f"com.apple.quicktime.make={tag}", "-metadata", f"com.apple.quicktime.model={tag}",
            "-metadata", f"com.apple.quicktime.description={tag}", "-metadata", f"title={title}",
            "-movflags", "frag_keyframe+empty_moov+default_base_moof+use_metadata_tags",
            "-f", "mp4", "pipe:1"]
    del i, fm
    # اسم الملف: العناوين العربية لازم تنكتب بطريقة خاصة في الهيدر
    ext = "m4a" if o["q"] == "audio" else "mp4"
    safe = re.sub(r"[^\w\- ]+", "", title)[:60].strip() or "youtube"
    plain = re.sub(r"[^A-Za-z0-9\- ]+", "", safe).strip() or "youtube"
    hdrs = {"Content-Disposition": f"attachment; filename=\"{plain}.{ext}\"; filename*=UTF-8''{urllib.parse.quote(safe)}.{ext}"}
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    for u, h, sz, path in feeds:
        threading.Thread(target=feeder, args=(u, h, sz, path, stop), daemon=True).start()

    def gen():
        try:
            while True:
                b = p.stdout.read(256 * 1024)
                if not b:
                    break
                yield b
        finally:
            stop.set()
            p.kill()
            # لو انقطع التحميل: نفك أي خيط واقف ينتظر الأنبوب
            for *_, path in feeds:
                try:
                    os.close(os.open(path, os.O_RDONLY | os.O_NONBLOCK))
                except OSError:
                    pass
            shutil.rmtree(tmp, ignore_errors=True)

    return StreamingResponse(gen(), media_type="audio/mp4" if ext == "m4a" else "video/mp4", headers=hdrs)
