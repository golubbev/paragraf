from dataclasses import dataclass
from functools import lru_cache
from io import BytesIO
import logging
from math import floor, sin, tau
from pathlib import Path
from random import Random
from shutil import which
import subprocess
from tempfile import TemporaryDirectory

from PIL import Image, ImageDraw, ImageFilter


FPS = 60
SECONDS = 3
RADII = (0.85, 1.24, 1.75, 2.45, 3.65)
BLURS = (0.38, 0.26, 0.44, 0.65, 1.18)
ALPHAS = (111, 158, 195, 175, 118)
INKS = ((195, 213, 230), (221, 234, 246), (234, 244, 251), (225, 238, 249), (211, 227, 241))
TILE = 14
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Flake:
    x: float
    y: float
    phase: float
    sway: float
    fall: float
    wind: float
    depth: int


def field(width, height):
    rng = Random(53)
    return [Flake(
        x=rng.uniform(-22, width + 15), y=rng.uniform(-185, height + 12), phase=rng.random(),
        sway=rng.uniform(3, 18), fall=rng.uniform(99, 194) * (0.75 + depth * 0.17),
        wind=rng.uniform(11, 39) * (0.70 + depth * 0.22), depth=depth,
    ) for depth in rng.choices(range(len(RADII)), weights=(35, 44, 28, 12, 4), k=max(110, height * 3 // 13))]


@lru_cache(maxsize=96)
def shape(depth, sub_x, sub_y):
    # Subpixel positions preserve motion even for distant flakes that travel less than one pixel per frame.
    oversample = 4
    radius = RADII[depth] * oversample
    x = TILE * oversample / 2 + sub_x
    y = TILE * oversample / 2 + sub_y
    mask = Image.new("L", (TILE * oversample, TILE * oversample))
    draw = ImageDraw.Draw(mask)
    draw.ellipse((x-radius, y-radius, x+radius, y+radius), fill=255)
    return mask.filter(ImageFilter.GaussianBlur(BLURS[depth] * oversample)).resize(
        (TILE, TILE), Image.Resampling.LANCZOS)


@lru_cache(maxsize=1360)
def opacity_mask(depth, sub_x, sub_y, opacity):
    alpha = ALPHAS[depth] * opacity / (16 * 255)
    return shape(depth, sub_x, sub_y).point(lambda pixel: round(pixel * alpha))


def frames(base, fps):
    width, height = base.size
    flakes = field(width, height)
    for index in range(fps * SECONDS):
        frame = base.copy()
        for flake in flakes:
            phase = (flake.phase + index / (fps * SECONDS)) % 1
            x = flake.x + flake.wind * phase + sin(tau * (phase + flake.phase)) * flake.sway
            y = flake.y + flake.fall * phase
            if not (-TILE < x < width + TILE and -TILE < y < height + TILE):
                continue
            fade = min(1.0, phase * 7, (1 - phase) * 7)
            fade = fade * fade * (3 - 2 * fade)
            # Soften the flakes over lesson text, while preserving motion across the entire card.
            inset = max(0, min(1, (x/width - 0.05) * 16, (0.97 - x/width) * 16, (y/height - 0.14) * 10))
            fade *= 1 - 0.38 * inset
            opacity = round(fade * 16)
            if not opacity:
                continue
            px, py = floor(x), floor(y)
            mask = opacity_mask(flake.depth, int((x-px)*4), int((y-py)*4), opacity)
            left, top = px - TILE//2, py - TILE//2
            frame.paste(INKS[flake.depth], (left, top, left+TILE, top+TILE), mask)
        yield frame


def prepared(image, max_width=1080):
    width = min(max_width, image.width) & ~1
    height = round(image.height * width / image.width) & ~1
    return image.resize((width, height), Image.Resampling.LANCZOS)


def video(base, ffmpeg):
    with TemporaryDirectory(prefix="paragraph-snow-") as directory:
        target = Path(directory) / "snow.mp4"
        size = f"{base.width}x{base.height}"
        command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "rawvideo", "-pixel_format", "rgb24",
                   "-video_size", size, "-framerate", str(FPS), "-i", "pipe:0", "-an", "-c:v", "libx264",
                   "-threads", "2", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p",
                   "-movflags", "+faststart", str(target)]
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as process:
            try:
                with process.stdin as stream:
                    for frame in frames(base, FPS):
                        stream.write(frame.tobytes())
                if process.wait(timeout=12) != 0:
                    raise OSError("FFmpeg не смог закодировать снегопад")
            finally:
                if process.poll() is None:
                    process.kill()
        return target.read_bytes()


def gif(image):
    base = prepared(image, max_width=800)
    palette = base.quantize(colors=256)
    animation = [frame.quantize(palette=palette, dither=Image.Dither.NONE) for frame in frames(base, 50)]
    stream = BytesIO()
    animation[0].save(stream, "GIF", save_all=True, append_images=animation[1:], duration=20, loop=0, optimize=True)
    return stream.getvalue()


def encode(image):
    if ffmpeg := which("ffmpeg"):
        try:
            return video(prepared(image), ffmpeg)
        except (OSError, subprocess.SubprocessError) as error:
            logger.warning("Schedule video encoder unavailable: %s", type(error).__name__)
    return gif(image)
