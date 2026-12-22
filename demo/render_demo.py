#!/usr/bin/env python3
"""Render a local, silent RSVP sample. No database, API or credentials needed.

This deliberately isolated prototype demonstrates the presentation technique,
not the original production renderer or full publishing pipeline.
"""
from __future__ import annotations

import argparse
import re
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image, ImageDraw, ImageFont

SAMPLE = "One script becomes a short video. Each word appears in sequence. Important words gain emphasis. Local rendering needs no API credentials."
WIDTH, HEIGHT, FPS = 720, 1280, 30
BG, FG, ACCENT = "#0c1422", "#edf3fa", "#51e6ba"
FONTS = ("DejaVuSans-Bold.ttf", "Arial Bold.ttf", "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
         "C:/Windows/Fonts/arialbd.ttf")


def font(size: int):
    for name in FONTS:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            pass
    return ImageFont.load_default(size=size)


def word_plan(text: str, wpm: int):
    words = text.split()
    if not words:
        raise ValueError("Script must contain at least one word.")
    if len(words) > 80 or len(text) > 600:
        raise ValueError("Use up to 80 words and 600 characters for this demo.")
    base = 60 / wpm
    for i, word in enumerate(words):
        emphasized = i == 0 or bool(re.search(r"\d", word)) or i % 7 == 0
        duration = base * (1.14 if emphasized else 1)
        if word.endswith((".", "!", "?")):
            duration += 0.18
        yield word, emphasized, max(1, round(duration * FPS))


def center(draw, text, y, size, color, max_width=620):
    f = font(size)
    while size > 14 and draw.textbbox((0, 0), text, font=f)[2] > max_width:
        size -= 2
        f = font(size)
    draw.text((WIDTH / 2, y), text, anchor="mm", font=f, fill=color)


def make_frame(word: str, emphasized: bool, i: int, total: int):
    image = Image.new("RGB", (WIDTH, HEIGHT), BG)
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((36, 38, WIDTH - 36, HEIGHT - 38), radius=32, outline="#33455e", width=2)
    center(draw, "ADORA STUDIOS", 115, 27, ACCENT)
    center(draw, "LOCAL RSVP DEMO", 170, 16, "#a8bed5")
    center(draw, word, HEIGHT // 2, 100 if emphasized else 88, ACCENT if emphasized else FG)
    if emphasized:
        draw.rounded_rectangle((WIDTH // 2 - 52, HEIGHT // 2 + 68, WIDTH // 2 + 52,
                                HEIGHT // 2 + 73), radius=2, fill=ACCENT)
    center(draw, "Script → word frames → MP4", HEIGHT - 164, 25, FG)
    draw.rounded_rectangle((86, HEIGHT - 113, WIDTH - 86, HEIGHT - 101), radius=6, fill="#33455e")
    draw.rounded_rectangle((86, HEIGHT - 113, 86 + round((WIDTH - 172) * ((i+1)/total)),
                            HEIGHT - 101), radius=6, fill=ACCENT)
    return image


def render(text: str, out: Path, wpm: int):
    if not shutil.which("ffmpeg"):
        raise RuntimeError("FFmpeg was not found on PATH. Install it before rendering.")
    items = list(word_plan(text, wpm))
    if out.suffix.lower() != ".mp4":
        raise ValueError("Output filename must end in .mp4.")
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="adora-rsvp-") as tmp:
        # One PNG per word, repeated via image2 concat demuxer durations.
        folder = Path(tmp)
        playlist = ["ffconcat version 1.0"]
        for i, (word, emph, frames) in enumerate(items):
            filename = f"word_{i:03d}.png"
            make_frame(word, emph, i, len(items)).save(folder / filename)
            playlist.extend([f"file '{filename}'", f"duration {frames/FPS:.9f}"])
        # The final duplicate lets FFmpeg honour the last duration.
        playlist.append(f"file 'word_{len(items)-1:03d}.png'")
        (folder / "frames.ffconcat").write_text("\n".join(playlist) + "\n", encoding="utf-8")
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                        "-f", "concat", "-safe", "1", "-i", str(folder / "frames.ffconcat"),
                        "-vf", f"fps={FPS}", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                        "-movflags", "+faststart", str(out.resolve())], check=True)
    print(f"Created {out} ({len(items)} words; {sum(x[2] for x in items)/FPS:.1f}s planned)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--text", default=SAMPLE, help="Plain text, up to 80 words.")
    parser.add_argument("--wpm", type=int, default=150, choices=range(80, 241), metavar="80..240")
    parser.add_argument("--output", type=Path, default=Path("rsvp-demo.mp4"))
    args = parser.parse_args()
    try:
        render(args.text, args.output, args.wpm)
    except (ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"Demo error: {exc}\n")


if __name__ == "__main__":
    main()
