"""Content safety gate: runs on every video BEFORE it is uploaded to Drive or scheduled.

1. Metadata: YouTube age-restricted (18+) videos and titles/descriptions/tags with sexual
   or otherwise policy-breaking words are rejected.
2. Frames: 16 frames spread across the video are checked with NudeNet (a local nudity
   detector, runs offline). Any exposed nudity, or repeated strongly suggestive frames,
   rejects the video.

Fails closed: if the detector cannot run, the video is NOT uploaded.
Every decision is written to safety_log.csv.
"""
import csv
import datetime as dt
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent

# The app runs without a console (pythonw). On Windows every ffmpeg/pip call would otherwise
# pop up its own black command window, so all subprocess.run calls start hidden.
if sys.platform.startswith("win") and not getattr(subprocess.run, "_hidden", False):
    _orig_run = subprocess.run

    def _hidden_run(*a, **k):
        k.setdefault("creationflags", 0x08000000)  # CREATE_NO_WINDOW
        return _orig_run(*a, **k)

    _hidden_run._hidden = True
    subprocess.run = _hidden_run
LOG = HERE / "safety_log.csv"

SEXUAL_RE = re.compile(
    r"\bsex|sexy|porn|nsfw|18\s*\+|\bnude|naked|nudity|onlyfans|\bxxx\b|erotic|\bhentai|\bboobs?\b|\bbutt\b|booty|"
    r"twerk|thong|lingerie|bikini|strip(per|tease)|\bhot girls?\b|seduc|\bkiss(ing)? prank|make ?out|"
    r"wardrobe malfunction|\bcleavage|\bbra\b|panties|\bsus\b.*girl|camel ?toe|upskirt|fetish|\bmilf|\bthirst trap",
    re.I)
POLICY_RE = re.compile(
    r"\b(gore|bloody|beheading|shooting|guns?|weapons?|drugs?|weed|cocaine|vape|alcohol|drunk|"
    r"gambling|casino|betting|suicide|self.?harm|hate|racist|nazi|terror\w*)\b", re.I)

EXPOSED = {"FEMALE_BREAST_EXPOSED", "FEMALE_GENITALIA_EXPOSED", "MALE_GENITALIA_EXPOSED",
           "BUTTOCKS_EXPOSED", "ANUS_EXPOSED"}
SUGGESTIVE = {"FEMALE_BREAST_COVERED", "BUTTOCKS_COVERED", "FEMALE_GENITALIA_COVERED"}
FRAMES = 16

_detector = None


def _log(source, title, ok, reason):
    new = not LOG.exists()
    try:
        with open(LOG, "a", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["time", "verdict", "reason", "title", "source"])
            w.writerow([dt.datetime.now().isoformat(timespec="seconds"), "OK" if ok else "REJECTED",
                        reason, title, source])
    except OSError:
        pass


def _get_detector():
    global _detector
    if _detector is None:
        try:
            from nudenet import NudeDetector
        except ImportError:
            subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "nudenet==3.4.2"],
                           capture_output=True, timeout=900)
            from nudenet import NudeDetector
        _detector = NudeDetector()
    return _detector


def meta_check(info):
    """info: yt-dlp info dict (or a dict with title/description/tags). Returns (ok, reason)."""
    if int(info.get("age_limit") or 0) >= 18:
        return False, "age-restricted (18+) on YouTube"
    text = " ".join([info.get("title") or "", info.get("description") or "",
                     " ".join(info.get("tags") or []), " ".join(info.get("categories") or [])])
    m = SEXUAL_RE.search(text)
    if m:
        return False, f"sexual wording in title/description: '{m.group(0)}'"
    m = POLICY_RE.search(info.get("title") or "")
    if m:
        return False, f"policy-risk wording in title: '{m.group(0)}'"
    return True, "metadata clean"


def _duration(ffmpeg, src):
    r = subprocess.run([ffmpeg, "-hide_banner", "-i", str(src)], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=120)
    m = re.search(r"Duration: (\d+):(\d+):(\d+\.?\d*)", r.stderr)
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else 0.0


def frame_check(src, ffmpeg):
    """src: local file or http(s) address. Returns (ok, reason)."""
    if not ffmpeg:
        return False, "ffmpeg missing, cannot check frames"
    try:
        det = _get_detector()
    except Exception as e:
        return False, f"nudity detector unavailable ({str(e)[:80]})"
    dur = _duration(ffmpeg, src)
    if dur <= 0:
        return False, "could not read video length for checking"
    exposed, suggestive = [], 0
    with tempfile.TemporaryDirectory() as td:
        for n in range(FRAMES):
            t = dur * (n + 0.5) / FRAMES
            out = Path(td) / f"f{n:02d}.jpg"
            subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-ss", f"{t:.2f}", "-i", str(src),
                            "-frames:v", "1", "-vf", "scale=640:-2", str(out)],
                           capture_output=True, timeout=180)
            if not out.exists():
                continue
            hits = det.detect(str(out))
            labels = {h["class"] for h in hits if h["score"] >= 0.45}
            if labels & EXPOSED:
                exposed.append(f"{sorted(labels & EXPOSED)[0].lower()} at {int(t)}s")
            if {h["class"] for h in hits if h["score"] >= 0.6} & SUGGESTIVE:
                suggestive += 1
        checked = len(list(Path(td).glob("*.jpg")))
    if checked < FRAMES // 2:
        return False, f"only {checked} frames could be checked"
    if exposed:
        return False, "nudity detected: " + ", ".join(exposed[:3])
    if suggestive >= 3:
        return False, f"sexually suggestive content in {suggestive} of {checked} frames"
    return True, f"{checked} frames clean"


def check(src, info, ffmpeg):
    """Full gate. Returns (ok, reason) and logs it."""
    title = (info or {}).get("title", "")
    ok, reason = meta_check(info or {})
    if ok:
        try:
            ok, reason = frame_check(src, ffmpeg)
        except Exception as e:  # fail closed
            ok, reason = False, f"check error: {str(e)[:100]}"
    _log(str(src)[:200], title, ok, reason)
    return ok, reason
