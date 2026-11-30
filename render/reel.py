"""Platform-independent renderer for "No Context Bureau" form Reels (7 s, 1080x1920, 30 fps).

Same layout as NCB-004 (payoff stamp in the first frame, large full-screen text), but
driven by a queue item and using fonts bundled in ../fonts so Windows and the GitHub
Actions runner produce identical frames. Requires: Pillow, numpy, ffmpeg + ffprobe on PATH.

Timeline: 0.0 s stamp slams in · 1.0 s row 1 · 2.4 s row 2 (thud) · 3.8 s row 3 types ·
5.2 s footer (bell) · 7.0 s end. Safe zone y=160..1500.
"""
from __future__ import annotations

import json
import math
import random
import subprocess
import wave
from pathlib import Path

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parents[1]
FONT_SANS = ROOT / "fonts" / "DejaVuSans-Bold.ttf"
FONT_MONO = ROOT / "fonts" / "DejaVuSansMono-Bold.ttf"

VW, VH, FPS, DUR = 1080, 1920, 30, 7.0
SR = 48000
X0 = 80
MAXW = VW - 2 * X0
INK = (24, 24, 26)
YELLOW = (255, 212, 0)
RED = (206, 36, 36)
PAPER = (246, 241, 228)
LINE = (210, 202, 184)
GREY = (110, 106, 98)
COLORS = {"ink": INK, "red": RED}
ROW_Y = (995, 1128, 1261)
ROW_TIMES = ((1.0, 0.0), (2.4, 0.0), (3.8, 0.9))  # (start, typing duration)
FOOTER_T = 5.2
MIN_VALUE_SIZE = 44


class SpecError(ValueError):
    pass


def font(path: Path, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(path), size)


def fit(d: ImageDraw.ImageDraw, text: str, path: Path, size: int, max_w: int, min_size: int = 24):
    while size > min_size and d.textlength(text, font=font(path, size)) > max_w:
        size -= 2
    if d.textlength(text, font=font(path, size)) > max_w:
        raise SpecError(f"Text does not fit even at {size}px: {text!r}")
    return font(path, size)


def validate(item: dict) -> None:
    """Reject queue items the renderer cannot lay out cleanly (never clip text)."""
    for key in ("id", "title", "stamp", "rows", "footer", "caption"):
        if key not in item:
            raise SpecError(f"{item.get('id', '?')}: missing {key}")
    if len(item["title"]) != 2 or not all(isinstance(t, str) and t.strip() for t in item["title"]):
        raise SpecError(f"{item['id']}: title must be 2 non-empty lines")
    if len(item["rows"]) != 3:
        raise SpecError(f"{item['id']}: exactly 3 rows required")
    for r in item["rows"]:
        if not r.get("label") or not r.get("value") or r.get("color", "ink") not in COLORS:
            raise SpecError(f"{item['id']}: bad row {r}")
    if not item["stamp"].get("text") or not item["stamp"].get("subtitle"):
        raise SpecError(f"{item['id']}: stamp needs text and subtitle")
    if len(item["caption"]) > 2200:
        raise SpecError(f"{item['id']}: caption longer than Instagram's 2200 characters")
    probe = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    for line in item["title"]:
        fit(probe, line, FONT_SANS, 80, MAXW, min_size=56)
    for r in item["rows"]:
        fit(probe, r["value"], FONT_MONO, 72, MAXW, min_size=MIN_VALUE_SIZE)
    fit(probe, item["footer"], FONT_MONO, 50, MAXW, min_size=34)


def make_stamp(text: str, subtitle: str, angle: float, seed: int) -> Image.Image:
    rnd = random.Random(seed)
    sw, sh = 760, 330
    s = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    d = ImageDraw.Draw(s)
    d.rounded_rectangle([10, 10, sw - 10, sh - 10], radius=28, outline=RED, width=22)
    d.rounded_rectangle([42, 42, sw - 42, sh - 42], radius=16, outline=RED, width=7)
    f1 = fit(d, text, FONT_SANS, 132, sw - 120, min_size=60)
    b = d.textbbox((0, 0), text, font=f1)
    d.text(((sw - (b[2] - b[0])) / 2 - b[0], 70 - b[1]), text, font=f1, fill=RED)
    f2 = fit(d, subtitle, FONT_SANS, 32, sw - 140, min_size=20)
    b2 = d.textbbox((0, 0), subtitle, font=f2)
    d.text(((sw - (b2[2] - b2[0])) / 2 - b2[0], 238 - b2[1]), subtitle, font=f2, fill=RED)
    mask = Image.new("L", s.size, 255)
    md = ImageDraw.Draw(mask)
    for _ in range(1400):
        x, y, r = rnd.randint(0, sw), rnd.randint(0, sh), rnd.randint(1, 4)
        md.ellipse([x - r, y - r, x + r, y + r], fill=rnd.randint(0, 110))
    s.putalpha(ImageChops.multiply(s.getchannel("A"), mask.filter(ImageFilter.GaussianBlur(0.8))))
    return s.rotate(angle, resample=Image.BICUBIC, expand=True)


def _typed(text: str, start: float, dur: float, t: float) -> str:
    if t < start:
        return ""
    if dur <= 0 or t >= start + dur:
        return text
    return text[: int(len(text) * (t - start) / dur)]


def _base(item: dict) -> Image.Image:
    img = Image.new("RGB", (VW, VH), PAPER)
    d = ImageDraw.Draw(img)
    d.rectangle([0, 160, VW, 330], fill=YELLOW)
    d.ellipse([X0, 185, X0 + 120, 305], outline=INK, width=10)
    fm = font(FONT_SANS, 40)
    b = d.textbbox((0, 0), "NCB", font=fm)
    d.text((X0 + 60 - (b[2] - b[0]) / 2 - b[0], 245 - (b[3] - b[1]) / 2 - b[1]), "NCB", font=fm, fill=INK)
    d.text((X0 + 150, 194), "NO CONTEXT BUREAU", font=fit(d, "NO CONTEXT BUREAU", FONT_SANS, 54, MAXW - 150), fill=INK)
    d.text((X0 + 152, 262), f"FORM {item['id']}", font=font(FONT_MONO, 38), fill=INK)
    # Both title lines share the size of the longer line so the heading reads as one block.
    title_size = min(fit(d, line, FONT_SANS, 80, MAXW, min_size=56).size for line in item["title"])
    for i, line in enumerate(item["title"]):
        d.text((X0, 370 + i * 92), line, font=font(FONT_SANS, title_size), fill=INK)
    for r, y in zip(item["rows"], ROW_Y):
        d.text((X0, y), r["label"].upper(), font=font(FONT_SANS, 34), fill=GREY)
        d.line([(X0, y + 120), (VW - X0, y + 120)], fill=LINE, width=4)
    d.line([(X0, 1395), (VW - X0, 1395)], fill=INK, width=5)
    return img


def frames(item: dict):
    base = _base(item)
    probe = ImageDraw.Draw(base)
    value_fonts = [fit(probe, r["value"], FONT_MONO, 72, MAXW, min_size=MIN_VALUE_SIZE) for r in item["rows"]]
    footer_font = fit(probe, item["footer"], FONT_MONO, 50, MAXW, min_size=34)
    st = item["stamp"]
    stamp = make_stamp(st["text"], st["subtitle"], st.get("angle", -6), seed=sum(map(ord, item["id"])))
    sx, sy = (VW - stamp.width) // 2, 565
    for f in range(int(FPS * DUR)):
        t = f / FPS
        img = base.copy()
        d = ImageDraw.Draw(img)
        k = min(1.0, t / 0.2)
        scale = 2.0 - (1 - (1 - k) ** 3)
        s = stamp.resize((int(stamp.width * scale), int(stamp.height * scale)), Image.LANCZOS)
        if k < 1:
            s.putalpha(s.getchannel("A").point(lambda a, k=k: int(a * max(0.15, k))))
        cx, cy = sx + stamp.width // 2, sy + stamp.height // 2
        shake = int(16 * math.exp(-t * 10) * math.sin(t * 80)) if t < 0.4 else 0
        img.paste(s, (cx - s.width // 2 + shake, cy - s.height // 2), s)
        for r, (start, dur), y, fnt in zip(item["rows"], ROW_TIMES, ROW_Y, value_fonts):
            txt = _typed(r["value"], start, dur, t)
            if txt:
                d.text((X0, y + 42), txt, font=fnt, fill=COLORS[r.get("color", "ink")])
        if t >= FOOTER_T:
            d.text((X0, 1415), item["footer"], font=footer_font, fill=RED)
        yield img


def audio(item: dict, path: Path) -> None:
    t = np.arange(int(SR * DUR)) / SR
    mix = np.zeros_like(t)
    rng = np.random.default_rng(sum(map(ord, item["id"])))

    def add(sig, at):
        i = int(at * SR)
        j = min(len(mix), i + len(sig))
        mix[i:j] += sig[: j - i]

    def thud(gain):
        tt = np.arange(int(0.45 * SR)) / SR
        return (np.sin(2 * np.pi * 60 * tt) * 0.9 + rng.uniform(-1, 1, len(tt)) * 0.35 * np.exp(-tt * 40)) * np.exp(-tt * 9) * gain

    def click():
        tt = np.arange(int(0.012 * SR)) / SR
        return rng.uniform(-1, 1, len(tt)) * np.exp(-tt * 420) * 0.35 + np.sin(2 * np.pi * 1800 * tt) * np.exp(-tt * 600) * 0.15

    add(thud(1.0), 0.01)
    add(click(), ROW_TIMES[0][0])
    add(thud(0.6), ROW_TIMES[1][0])
    value, (start, dur) = item["rows"][2]["value"], ROW_TIMES[2]
    for i in range(len(value)):
        add(click(), start + dur * (i + 1) / len(value))
    bt = np.arange(int(1.4 * SR)) / SR
    add((np.sin(2 * np.pi * 988 * bt) + 0.5 * np.sin(2 * np.pi * 1976 * bt)) * np.exp(-bt * 3.2) * 0.3, FOOTER_T)
    tick = np.arange(int(0.02 * SR)) / SR
    for k in np.arange(0.5, DUR, 0.5):
        add(np.sin(2 * np.pi * 2600 * tick) * np.exp(-tick * 300) * 0.05, k)
    mix *= np.clip((DUR - t) / 0.3, 0, 1)
    mix = mix / max(1e-9, float(np.max(np.abs(mix)))) * 0.89
    pcm = (np.repeat(mix[:, None], 2, axis=1) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())


def probe(path: Path) -> dict:
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)], text=True
    )
    return json.loads(out)


def check_video(path: Path) -> dict:
    """Instagram Reels requirements we rely on: H.264 + AAC, 1080x1920, 3-90 s, < 300 MB."""
    info = probe(path)
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    a = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
    dur = float(info["format"]["duration"])
    size = int(info["format"]["size"])
    problems = []
    if (v["codec_name"], v["width"], v["height"], v["pix_fmt"]) != ("h264", 1080, 1920, "yuv420p"):
        problems.append(f"video stream {v['codec_name']} {v['width']}x{v['height']} {v['pix_fmt']}")
    if a is None or a["codec_name"] != "aac":
        problems.append("audio must be AAC")
    if not 3 <= dur <= 90:
        problems.append(f"duration {dur}")
    if size >= 300 * 1024 * 1024:
        problems.append(f"size {size}")
    if problems:
        raise RuntimeError("Rendered video fails checks: " + "; ".join(problems))
    return {"duration": dur, "size": size}


def render_reel(item: dict, out_dir: Path) -> dict:
    validate(item)
    out_dir.mkdir(parents=True, exist_ok=True)
    wav = out_dir / "audio.wav"
    mp4 = out_dir / "reel.mp4"
    cover = out_dir / "cover.jpg"
    audio(item, wav)
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
           "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{VW}x{VH}", "-r", str(FPS), "-i", "-",
           "-i", str(wav), "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-shortest", "-movflags", "+faststart", str(mp4)]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    last = None
    try:
        for frame in frames(item):
            proc.stdin.write(frame.tobytes())
            last = frame
    finally:
        proc.stdin.close()
    if proc.wait() != 0:
        raise RuntimeError("ffmpeg failed")
    last.save(cover, quality=92)
    wav.unlink()
    meta = check_video(mp4)
    return {"video": mp4, "cover": cover, **meta}


if __name__ == "__main__":
    import sys

    queue = json.loads((ROOT / "queue" / "queue.json").read_text(encoding="utf-8"))
    wanted = sys.argv[1:] or [q["id"] for q in queue["items"]]
    for q in queue["items"]:
        if q["id"] in wanted:
            res = render_reel(q, ROOT / "preview" / q["id"])
            print(q["id"], res["video"], f"{res['duration']:.2f}s", res["size"], "bytes")
