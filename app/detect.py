"""Where does the real trailer start? (same detector as the owner's mini PC, 2026-11-18)
Skips black, MPA rating cards, studio / distributor logos and '4K' badges at the START only. Read-only."""
import os, subprocess, re
import numpy as np, torch, open_clip
from PIL import Image

torch.set_num_threads(int(os.environ.get("THREADS", "2")))
_model = _prep = _T = None
INTRO = ["a plain black screen", "a green movie rating card with white text, approved for appropriate audiences by the Motion Picture Association",
         "a red restricted movie rating card with white text", "a film studio logo animation on a dark background", "a production company logo on a plain background",
         "white text on a black background", "a blue screen with a company name", "a 4K Ultra HD promotional badge", "a distributor logo with a mountain or a globe or a searchlight",
         "the Columbia Pictures torch lady logo", "the Universal Pictures globe logo", "the Paramount mountain logo", "the 20th Century Fox searchlights logo", "the Warner Bros shield logo",
         "the Walt Disney castle logo", "the Lionsgate logo", "the MGM lion logo", "the DreamWorks logo", "the Sony Pictures logo", "a Marvel Studios logo", "a Netflix or Amazon or A24 logo"]
CONTENT = ["a scene from a movie with people", "a cinematic shot of a landscape or a city", "a close-up of an actor's face", "an animated film scene with characters", "an action scene",
           "a still from a television drama"]
NI = len(INTRO); FPS = 4; SPAN = 30


def _load():
    global _model, _prep, _T
    if _model is None:
        _model, _, _prep = open_clip.create_model_and_transforms("ViT-B-32", pretrained="laion2b_s34b_b79k"); _model.eval()
        tok = open_clip.get_tokenizer("ViT-B-32")
        with torch.no_grad():
            t = _model.encode_text(tok(INTRO + CONTENT)); _T = t / t.norm(dim=-1, keepdim=True)


def frames(path):
    cmd = ["ffmpeg", "-v", "error", "-t", str(SPAN), "-i", path, "-vf", f"fps={FPS},scale=224:224:force_original_aspect_ratio=increase,crop=224:224",
           "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    raw = subprocess.run(cmd, capture_output=True).stdout
    return np.frombuffer(raw, np.uint8).reshape(-1, 224, 224, 3)


def refine(path, start, after_black):
    try:
        fps = eval(subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=avg_frame_rate", "-of", "csv=p=0", path],
                                  capture_output=True, text=True).stdout.strip() or "25")
        t0 = max(0.0, start - 0.5)
        raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t0:.3f}", "-t", "0.8", "-i", path, "-vf", "scale=160:90,format=gray", "-f", "rawvideo", "-"],
                             capture_output=True).stdout
        f = np.frombuffer(raw, np.uint8).reshape(-1, 90, 160).astype(np.int16)
        if len(f) < 3: return start
        if after_black:
            lit = [k for k in range(len(f)) if f[k].mean() > 12 or f[k].max() > 80]
            return round(t0 + lit[0] / fps, 3) if lit else start
        d = np.abs(np.diff(f, axis=0)).mean((1, 2))
        k = int(np.argmax(d)) + 1
        return round(t0 + k / fps, 3) if d.max() > 10 else start
    except Exception:
        return start


def analyse(path):
    _load()
    fr = frames(path)
    if len(fr) < 8: return {"start": 0.0, "conf": "short", "intro_frac": 0}
    luma = fr.mean((1, 2, 3)); mx = fr.max((1, 2, 3))
    x = torch.stack([_prep(Image.fromarray(f)) for f in fr])
    with torch.no_grad():
        E = _model.encode_image(x); E /= E.norm(dim=-1, keepdim=True)
        p = (100 * E @ _T.T).softmax(-1).numpy()
    intro = p[:, :NI].sum(1)
    flat = []
    for f in fr:
        q = (f // 32).reshape(-1, 3); _, c = np.unique(q[:, 0] * 64 + q[:, 1] * 8 + q[:, 2], return_counts=True); flat.append(c.max() / len(q))
    flat = np.array(flat)
    black = (luma < 10) & (mx < 60)
    card = (flat > 0.55) & (luma > 25)
    is_intro = black | card | (intro > 0.6)
    i = 0
    while i < len(is_intro) and is_intro[i]: i += 1
    while i < len(is_intro) - FPS and is_intro[i:i + FPS].any():
        j = i + int(np.argmax(is_intro[i:i + FPS])); i = j
        while i < len(is_intro) and is_intro[i]: i += 1
    cont = p[:, NI:].sum(1)
    blk = np.where(black[: 15 * FPS])[0]
    cut = i
    if len(blk):
        runs = []; s0 = blk[0]; prev = blk[0]
        for b_ in blk[1:]:
            if b_ != prev + 1: runs.append((s0, prev)); s0 = b_
            prev = b_
        runs.append((s0, prev))
        last_end = 0
        for (r0, r1) in runs:
            seg = slice(last_end, r0); seglen = (r0 - last_end) / FPS
            if r0 - last_end >= 2 and seglen <= 5 and last_end <= cut and cont[seg].mean() < 0.9:
                cut = max(cut, r1 + 1)
            elif r0 - last_end >= 2: break
            last_end = r1 + 1
    while cut < len(is_intro) and is_intro[cut]: cut += 1
    i = cut; start = i / FPS
    if 0 < i < len(is_intro): start = refine(path, start, bool(black[i - 1]))
    conf = "ok" if start < 24 else "long"
    if i >= len(is_intro) - 2: conf = "none-found"
    return {"start": round(start, 2), "conf": conf, "intro_frac": round(float(is_intro[:i].mean()), 2) if i else 0}


def gaps(path):
    o = subprocess.run(["ffmpeg", "-t", "20", "-i", path, "-vf", "blackdetect=d=0.04:pix_th=0.08", "-an", "-f", "null", "-"], capture_output=True, text=True).stderr
    return [(float(a), float(b)) for a, b in re.findall(r"black_start:([\d.]+) black_end:([\d.]+)", o)]


def card0(path):
    b = subprocess.run(["ffmpeg", "-v", "error", "-ss", "0.5", "-i", path, "-frames:v", "1", "-vf", "scale=1:1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                       capture_output=True).stdout
    if len(b) < 3: return False
    r, g, bl = b[0], b[1], b[2]
    return (g > 60 and g > 1.8 * r and g > 1.8 * bl) or (r > 90 and r > 2 * g and r > 2 * bl)


def rule(d, g, c0):
    """auto = cut by itself, hold = unclear (ask the AI if the user gave a key, else leave it), skip = nothing to cut."""
    s, f = d["start"], d["intro_frac"]
    if s < 0.2: return "skip", 0
    lead = [b for a, b in g if a < 0.1]; leadlen = lead[0] if lead else 0
    if not (leadlen >= 0.3 or c0): return ("hold", s) if s >= 1.5 else ("skip", 0)
    if f < 0.9: return ("hold", s) if s >= 1 else ("skip", 0)
    snap = [b for a, b in g if a >= 0.1 and s - 2.5 <= b <= s + 0.6]
    if snap: return "auto", max(snap)
    if lead and abs(lead[0] - s) <= 0.6: return "auto", lead[0]
    if s > 3: return "hold", s
    return "auto", s
