#!/usr/bin/env python3
"""SHAM trailer helper (2026-11-29) - runs on the SHAM user's own computer, in Docker.

1. Finds the SHAM device on the home network and reads its wizard answers (http://<device>:8765/setup.json):
   Plex address + token, which libraries get trailers, trim yes/no, optional Gemini / Claude key, Sonarr / Seerr.
2. Downloads a 720p H.264 trailer for every film / show in those libraries into /data/trailers/<movie|tv>-<tmdbId>.mp4
   (same sources and rules as the owner's mini PC: Seerr's trailer/teaser links first, then a guarded YouTube search).
3. Trims the opening (rating cards, studio logos, black) with the built-in model. Unclear ones go to Gemini / Claude only
   when the user gave a key; otherwise they are left as they are. Originals are kept in /data/untrimmed.
4. Serves the trailers to SHAM on port 8770 (/trailers/..., /plex_map.json) and tells the device where they are.
   http://<this computer>:8770 shows progress. Then checks for new titles every 30 minutes.
Never deletes anything. Nothing leaves the home network except the trailer downloads and (only with a key) the AI check."""
import base64, concurrent.futures, http.server, io, ipaddress, json, os, re, shutil, socket, socketserver, subprocess, threading, time
import urllib.parse, urllib.request

DATA = os.environ.get("DATA", "/data")
TR = f"{DATA}/trailers"; UNTRIM = f"{DATA}/untrimmed"; STAGE = f"{DATA}/.staging"
PORT = int(os.environ.get("PORT", "8770"))
DEVICE = os.environ.get("SHAM_DEVICE", "").strip()          # optional: the Shield's address, if it can't be found by itself
EVERY = int(os.environ.get("EVERY_MINUTES", "30")) * 60
LIMIT = int(os.environ.get("LIMIT", "0"))                     # testing only: at most this many downloads per run
FMT = "bv*[height<=720][vcodec^=avc1]+ba[acodec^=mp4a]/b[height<=720][vcodec^=avc1]/bv*[height<=720][vcodec!^=av01]+ba/b[height<=720]"
MARK = "v1"
for d in (TR, UNTRIM, STAGE): os.makedirs(d, exist_ok=True)

status = {"state": "starting", "device": None, "titles": 0, "have": 0, "none": 0, "todo": 0, "trimmed": 0, "held": 0, "ai_checked": 0,
          "now": "", "last_run": None, "next_run": None, "problems": [], "libraries": []}
lock = threading.Lock()
def say(**kw):
    with lock: status.update(kw)
    if "now" in kw and kw["now"]: print(time.strftime("%F %T"), kw["now"], flush=True)
def problem(msg):
    with lock:
        status["problems"] = ([msg] + status["problems"])[:40]
    print(time.strftime("%F %T"), "PROBLEM", msg, flush=True)

def jload(p, d):
    try: return json.load(open(p))
    except Exception: return d
def jsave(p, o):
    tmp = p + ".tmp"; json.dump(o, open(tmp, "w"), indent=1); os.replace(tmp, p)

# ---------------- find the SHAM device ----------------
def my_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try: s.connect(("10.255.255.255", 1)); return s.getsockname()[0]
    except Exception: return "127.0.0.1"
    finally: s.close()

def fetch_setup(host):
    try:
        with urllib.request.urlopen(f"http://{host}:8765/setup.json", timeout=3) as r:
            j = json.load(r)
            return j if j.get("plex", {}).get("url") else None
    except Exception:
        return None

def find_device():
    known = jload(f"{DATA}/device.json", {}).get("host")
    for h in [x for x in (DEVICE, known) if x]:
        j = fetch_setup(h)
        if j: return h, j
    net = ipaddress.ip_network(my_ip() + "/24", strict=False)
    with concurrent.futures.ThreadPoolExecutor(64) as ex:
        futs = {ex.submit(fetch_setup, str(h)): str(h) for h in net.hosts()}
        for f in concurrent.futures.as_completed(futs):
            if f.result(): return futs[f], f.result()
    return None, None

def tell_device(host):
    """Tell SHAM where the trailers are (SHAM Setup build 7+). Older builds ignore it."""
    url = f"http://{my_ip()}:{PORT}"
    try: urllib.request.urlopen(f"http://{host}:8765/helper?files_url={urllib.parse.quote(url)}", timeout=5).read()
    except Exception: pass

# ---------------- Plex / Seerr / Sonarr ----------------
def plex_get(cfg, path):
    p = cfg["plex"]; sep = "&" if "?" in path else "?"
    req = urllib.request.Request(f"{p['url'].rstrip('/')}{path}{sep}X-Plex-Token={p['token']}", headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r: return json.load(r)["MediaContainer"]

def seerr_get(cfg, path):
    s = cfg.get("seerr") or {}
    if not s.get("url") or not s.get("key"): return None
    req = urllib.request.Request(s["url"].rstrip("/") + "/api/v1" + path, headers={"X-Api-Key": s["key"]})
    with urllib.request.urlopen(req, timeout=30) as r: return json.load(r)

_sonarr = None
def sonarr_by_tvdb(cfg):
    global _sonarr
    if _sonarr is None:
        _sonarr = {}
        s = cfg.get("sonarr") or {}
        if s.get("url") and s.get("key"):
            try:
                req = urllib.request.Request(s["url"].rstrip("/") + "/api/v3/series", headers={"X-Api-Key": s["key"]})
                _sonarr = {x["tvdbId"]: x["tmdbId"] for x in json.load(urllib.request.urlopen(req, timeout=60)) if x.get("tvdbId") and x.get("tmdbId")}
            except Exception as e: problem(f"Sonarr: {e}")
    return _sonarr

def titles(cfg):
    """Every film / show in the ticked libraries -> plex_map.json (ratingKey -> movie-123) and the list to fetch."""
    libs = (cfg.get("trailers") or {}).get("libraries") or []
    mapping, todo, seen, names, info = {}, [], set(), [], {}
    for lib in libs:
        kind = "tv" if lib.get("type") == "show" else "movie"
        try: items = plex_get(cfg, f"/library/sections/{lib['id']}/all?includeGuids=1").get("Metadata", [])
        except Exception as e: problem(f"Plex library {lib.get('name')}: {e}"); continue
        n = 0
        for it in items:
            g = [x.get("id", "") for x in it.get("Guid", [])]
            tmdb = next((x[7:] for x in g if x.startswith("tmdb://")), None)
            if tmdb is None and kind == "tv":
                tvdb = next((x[7:] for x in g if x.startswith("tvdb://")), None)
                tmdb = sonarr_by_tvdb(cfg).get(int(tvdb)) if tvdb and tvdb.isdigit() else None
            if not tmdb: continue                 # no reliable id: skip rather than guess a wrong trailer
            name = f"{kind}-{tmdb}"; mapping[str(it["ratingKey"])] = name; n += 1
            if name not in seen:
                seen.add(name); todo.append(name); info[name] = (it.get("title", ""), str(it.get("year", "")))
        names.append(f"{lib.get('name')} ({n})")
    manual = jload(f"{DATA}/plex_map_manual.json", {})
    mapping.update(manual)
    jsave(f"{DATA}/plex_map.json", mapping)
    say(libraries=names, titles=len(todo))
    return todo, info

# ---------------- download ----------------
BAD = ("reaction", "review", "recap", "explained", "parody", "fan made", "fanmade", "fan-made", "breakdown", "ending", "theory", "gameplay",
       "music video", "ost", "full movie", "full episode", "scene", "clip")
def norm(s): return "".join(c.lower() if c.isalnum() else " " for c in s).split()

def youtube_search(name, year, last=""):
    if not name: return []
    try:
        r = subprocess.run(["yt-dlp", "--no-warnings", "--flat-playlist", "--socket-timeout", "20", "-j", f"ytsearch10:{name} {year} trailer"],
                           capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired: return []
    want = norm(name); found = []
    for line in r.stdout.splitlines():
        try: v = json.loads(line)
        except Exception: continue
        title = v.get("title") or ""; low = title.lower(); dur = v.get("duration") or 0; words = norm(title)
        if not (15 <= dur <= 360): continue
        if not any(k in low for k in ("trailer", "teaser", "promo", "preview", "bande-annonce", "bande annonce", "tráiler", "avance")): continue
        if any(b in low for b in BAD): continue
        yrs = [int(y) for y in re.findall(r"\b(19\d\d|20\d\d)\b", title)]
        hi = int(last) if last.isdigit() and year.isdigit() and int(last) > int(year) else int(year) if year.isdigit() else 0
        if year.isdigit() and yrs and not any(int(year) - 1 <= y <= hi + 1 for y in yrs): continue
        m = re.search(r"\b" + r"\W+".join(map(re.escape, want)) + r"\s*[,:]\s*(\w+)", low) if want else None
        if m and m.group(1) not in ("official", "trailer", "teaser", "season", "seasons", "series", "complete", "the", "a", "new", "final") and not m.group(1).isdigit(): continue
        key = [w for w in want if len(w) > 2 and w not in ("the", "and", "special", "show")] or want
        if key and sum(w in words for w in key) >= max(1, len(key) - (1 if len(key) >= 4 else 0)) and key[0] in words:
            u = v.get("webpage_url") or v.get("url")
            if u and u not in found: found.append(u)
        if len(found) >= 3: break
    return found

def candidates(cfg, name, title, year):
    kind, tmdb = name.split("-", 1); out = []; last = ""
    try:
        d = seerr_get(cfg, f"/{kind}/{tmdb}")
    except Exception:
        d = None
    if d:
        vids = [v for v in (d.get("relatedVideos") or []) if v.get("url") and v.get("site", "YouTube") == "YouTube"]
        for k in ("Trailer", "Teaser"):
            out += [v["url"] for v in vids if v.get("type") == k and v["url"] not in out]
        title = d.get("title") or d.get("name") or title
        year = (d.get("releaseDate") or d.get("firstAirDate") or year or "")[:4]; last = (d.get("lastAirDate") or "")[:4]
    for u in youtube_search(title, year, last):
        if u not in out: out.append(u)
    return out

def download(cfg, name, title, year):
    base = f"{TR}/{name}"
    for url in candidates(cfg, name, title, year)[:6]:
        for extra in ([], ["--extractor-args", "youtube:player_client=android"]):
            cmd = ["yt-dlp", "-q", "--no-warnings", "--no-playlist", "--socket-timeout", "30", *extra, "-f", FMT, "--merge-output-format", "mp4",
                   "-o", f"{STAGE}/{name}.%(ext)s", url]
            try: r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
            except subprocess.TimeoutExpired: r = None
            if os.path.exists(f"{STAGE}/{name}.mp4"):
                shutil.move(f"{STAGE}/{name}.mp4", base + ".mp4"); open(base + ".src", "w").write(url); return True
            err = (r.stderr if r else "timeout").lower()
            if "sign in" in err and "bot" in err: problem("YouTube is asking for a sign-in (too many downloads) - it will carry on later"); return None
            if "not available" in err or "unavailable" in err or "private" in err: break
    open(base + ".none", "w").write(MARK)
    return False

# ---------------- trim ----------------
def dur(p):
    try: return float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", p], capture_output=True, text=True).stdout.strip() or 0)
    except Exception: return 0

def cut(name, start):
    src = f"{TR}/{name}.mp4"; tmp = f"{TR}/.trimming-{name}.part"; bak = f"{UNTRIM}/{name}.mp4"
    if os.path.exists(bak) or start < 0.2: return False
    d0 = dur(src)
    r = subprocess.run(["nice", "-n", "10", "ffmpeg", "-v", "error", "-y", "-ss", f"{start:.3f}", "-i", src, "-map", "0:v:0", "-map", "0:a:0?",
                        "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k",
                        "-af", "afade=t=in:st=0:d=0.12", "-movflags", "+faststart", "-f", "mp4", tmp], capture_output=True, text=True)
    d1 = dur(tmp) if os.path.exists(tmp) else 0
    if r.returncode != 0 or abs(d1 - (d0 - start)) > 0.6:
        if os.path.exists(tmp): os.rename(tmp, f"{UNTRIM}/failed-{name}.mp4")
        return False
    os.rename(src, bak); os.rename(tmp, src)
    return True

def strip(path, secs=20):
    """One frame a second for the first 20 s, numbered, as one JPEG - what the AI looks at."""
    from PIL import Image, ImageDraw
    raw = subprocess.run(["ffmpeg", "-v", "error", "-t", str(secs), "-i", path, "-vf", "fps=1,scale=256:144", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                         capture_output=True).stdout
    n = len(raw) // (256 * 144 * 3)
    if n == 0: return None
    sheet = Image.new("RGB", (256 * 5, 144 * ((n + 4) // 5)), "black"); dr = ImageDraw.Draw(sheet)
    for k in range(n):
        im = Image.frombytes("RGB", (256, 144), raw[k * 256 * 144 * 3:(k + 1) * 256 * 144 * 3])
        x, y = (k % 5) * 256, (k // 5) * 144; sheet.paste(im, (x, y))
        dr.rectangle([x, y, x + 34, y + 18], fill="yellow"); dr.text((x + 4, y + 3), f"{k}s", fill="black")
    b = io.BytesIO(); sheet.save(b, "JPEG", quality=80); return base64.b64encode(b.getvalue()).decode()

ASK = ("These are frames from the first seconds of a film trailer, one per second, labelled with the second. "
       "Which second does the real trailer footage start - after any black screens, age-rating cards, studio or distributor logos and '4K' badges? "
       "Only the opening counts. Answer with just the number of the second (0 if the first frame is already trailer footage).")

def ask_ai(cfg, path):
    t = cfg.get("trailers") or {}; key = (t.get("aiKey") or "").strip(); who = t.get("ai") or ("claude" if key.startswith("sk-ant-") else "gemini")
    if not key or who == "none": return None
    img = strip(path)
    if not img: return None
    try:
        if who == "claude":
            body = {"model": "claude-haiku-5-5", "max_tokens": 10, "messages": [{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": img}}, {"type": "text", "text": ASK}]}]}
            req = urllib.request.Request("https://api.anthropic.com/v1/messages", json.dumps(body).encode(),
                                         {"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
            txt = json.load(urllib.request.urlopen(req, timeout=60))["content"][0]["text"]
        else:
            body = {"contents": [{"parts": [{"inline_data": {"mime_type": "image/jpeg", "data": img}}, {"text": ASK}]}]}
            req = urllib.request.Request(f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={key}",
                                         json.dumps(body).encode(), {"content-type": "application/json"})
            txt = json.load(urllib.request.urlopen(req, timeout=60))["candidates"][0]["content"]["parts"][0]["text"]
        m = re.search(r"\d+(\.\d+)?", txt)
        return float(m.group()) if m else None
    except Exception as e:
        problem(f"AI check failed ({who}): {str(e)[:120]}"); return None

def trim(cfg, name, state):
    import detect
    p = f"{TR}/{name}.mp4"
    try: d = detect.analyse(p); r, s = detect.rule(d, detect.gaps(p), detect.card0(p))
    except Exception as e: state[name] = {"r": "detect-failed"}; problem(f"{name}: detector {e}"); return
    how = r
    if r == "hold":
        a = ask_ai(cfg, p)
        if a is not None:
            status["ai_checked"] += 1
            # the AI picks the second; snap to the end of a black gap near it when there is one
            g = [b for x, b in detect.gaps(p) if a - 1.2 <= b <= a + 0.6]
            s = max(g) if g else a; how = "ai"
            if s >= 25: how = "hold"
    ok = how in ("auto", "ai") and s >= 0.2 and cut(name, s)
    state[name] = {"r": how, "s": round(s, 2), "trimmed": bool(ok), "when": time.strftime("%F %T")}

# ---------------- the job ----------------
def run_once():
    host, cfg = find_device()
    if cfg:
        jsave(f"{DATA}/device.json", {"host": host}); jsave(f"{DATA}/setup.json", cfg); tell_device(host)
    else:
        cfg = jload(f"{DATA}/setup.json", None)
        if not cfg: say(state="waiting", now="Can't find SHAM on the network yet - open SHAM on the TV (it shares its settings while it's open)"); return
        host = jload(f"{DATA}/device.json", {}).get("host")
    say(device=host, state="working")
    t = cfg.get("trailers") or {}
    if not t.get("download"): say(state="off", now="Trailers are switched off in SHAM's setup"); return
    todo, info = titles(cfg)
    have = [n for n in todo if os.path.exists(f"{TR}/{n}.mp4")]
    none = [n for n in todo if not os.path.exists(f"{TR}/{n}.mp4") and os.path.exists(f"{TR}/{n}.none")
            and time.time() - os.path.getmtime(f"{TR}/{n}.none") < 14 * 86400]
    need = [n for n in todo if n not in have and n not in none]
    if LIMIT: need = need[:LIMIT]
    say(have=len(have), none=len(none), todo=len(need))
    for k, n in enumerate(need, 1):
        say(now=f"Downloading {k}/{len(need)}: {info.get(n, ('', ''))[0]}")
        r = download(cfg, n, *info.get(n, ("", "")))
        if r is None: break                      # YouTube wants a pause
        if r: status["have"] += 1
        else: status["none"] += 1
        status["todo"] -= 1
        if r and t.get("trim"): trim_one(cfg, n)
    if t.get("trim"):
        state = jload(f"{DATA}/trim.json", {})
        left = [n for n in todo if os.path.exists(f"{TR}/{n}.mp4") and n not in state]
        for k, n in enumerate(left, 1):
            say(now=f"Trimming {k}/{len(left)}: {info.get(n, ('', ''))[0]}"); trim_one(cfg, n)
    say(state="idle", now="All done - checking again soon", last_run=time.strftime("%F %T"))

def trim_one(cfg, n):
    state = jload(f"{DATA}/trim.json", {})
    if n in state: return
    trim(cfg, n, state); jsave(f"{DATA}/trim.json", state)
    v = list(state.values())
    say(trimmed=sum(1 for x in v if x.get("trimmed")), held=sum(1 for x in v if x.get("r") == "hold"))

# ---------------- web: trailers for SHAM + a progress page ----------------
PAGE = """<!doctype html><meta name=viewport content="width=device-width,initial-scale=1"><title>SHAM trailers</title>
<style>body{margin:0;background:#0e1218;color:#fff;font:16px system-ui,sans-serif;padding:20px;max-width:720px}h1{font-size:22px}
.n{font-size:30px;font-weight:700}.g{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px;margin:16px 0}
.c{background:#1b2230;border-radius:12px;padding:12px}.l{color:#8a929c;font-size:13px}li{color:#d0d5db;margin:4px 0}</style>
<h1>SHAM trailers</h1><div id=s class=l></div><div class=g id=g></div><h3>Libraries</h3><ul id=lib></ul><h3>Notes</h3><ul id=p></ul>
<script>async function f(){const s=await (await fetch('status.json')).json();
document.getElementById('s').textContent=(s.now||s.state)+(s.last_run?' · last finished '+s.last_run:'')+(s.device?' · SHAM device '+s.device:'');
const c=[['Titles',s.titles],['Trailers',s.have],['Still to get',s.todo],['No trailer found',s.none],['Trimmed',s.trimmed],['Checked by AI',s.ai_checked],['Left untrimmed (unclear)',s.held]];
document.getElementById('g').innerHTML=c.map(x=>`<div class=c><div class=n>${x[1]??0}</div><div class=l>${x[0]}</div></div>`).join('');
document.getElementById('lib').innerHTML=(s.libraries||[]).map(x=>`<li>${x}</li>`).join('');
document.getElementById('p').innerHTML=(s.problems||[]).map(x=>`<li>${x}</li>`).join('')||'<li>None</li>';}f();setInterval(f,5000)</script>"""

class H(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **k): super().__init__(*a, directory=DATA, **k)
    def log_message(self, *a): pass
    def end_headers(self): self.send_header("Access-Control-Allow-Origin", "*"); super().end_headers()
    def do_GET(self):
        p = self.path.split("?")[0]
        if p in ("/", "/index.html"):
            b = PAGE.encode(); self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b); return
        if p == "/status.json":
            with lock: b = json.dumps(status).encode()
            self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b); return
        if p == "/plex_map.json" or (p.startswith("/trailers/") and "/." not in p and ".." not in p):
            return super().do_GET()
        self.send_error(404)

class S(socketserver.ThreadingMixIn, http.server.HTTPServer): daemon_threads = True

if __name__ == "__main__":
    threading.Thread(target=S(("0.0.0.0", PORT), H).serve_forever, daemon=True).start()
    print(f"SHAM trailer helper - progress page on http://{my_ip()}:{PORT}", flush=True)
    while True:
        try: run_once()
        except Exception as e: problem(f"run: {e}")
        status["next_run"] = time.strftime("%F %T", time.localtime(time.time() + EVERY))
        time.sleep(EVERY)
