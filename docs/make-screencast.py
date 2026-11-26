#!/usr/bin/env python3
"""Record docs/screencast.gif from a real Wisp session.

Wisp runs in a pseudo-terminal and gets real keystrokes at human speed. Every
change to the screen is captured through a VT100 emulator (pyte), painted with
a Nerd Font and assembled into a GIF with ffmpeg. Nothing is hand-drawn: if the
UI changes, the next recording shows the change.

    python3 docs/make-screencast.py --wisp target/release/wisp

Needs `pyte` and `pillow` (`pip install pyte pillow`), `ffmpeg`, and the
JetBrainsMono Nerd Font Mono. The session runs on a copy of this repository
(`git archive HEAD`) under a throwaway $HOME, so neither your config nor your
paths show up in the recording.
"""

from __future__ import annotations

import argparse
import fcntl
import os
import pty
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import time
from pathlib import Path

import pyte
from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from bench import answer_queries  # noqa: E402

REPO = Path(__file__).resolve().parent.parent

ROWS, COLS = 30, 110
FONT_SIZE = 15
BACKGROUND = (13, 17, 23)
FOREGROUND = (201, 209, 217)
PADDING = 14

# The 16 ANSI slots. pyte reports SGR 30-37/90-97 by name and `38;5;0-15` as
# xterm's hex defaults; both are mapped here. Other 256-colour and truecolour
# cells come through as hex strings and are used verbatim.
PALETTE = {
    "black": "484f58", "red": "ff7b72", "green": "7ee787", "brown": "e3b341",
    "yellow": "e3b341", "blue": "2f81f7", "magenta": "d2a8ff", "cyan": "56d4dd",
    "white": "b1bac4",
    "brightblack": "6e7681", "brightred": "ffa198", "brightgreen": "56d364",
    "brightbrown": "f2cc60", "brightyellow": "f2cc60", "brightblue": "a5d6ff",
    "brightmagenta": "e2c5ff", "brightcyan": "b3f0ff", "brightwhite": "f0f6fc",
}
_SLOTS = ["black", "red", "green", "yellow", "blue", "magenta", "cyan", "white"]
PALETTE.update(
    zip(pyte.graphics.FG_BG_256[:16], [PALETTE[n] for n in _SLOTS + ["bright" + n for n in _SLOTS]])
)

# What happens on screen. Each step is (keys, pause after, seconds per key).
# Keys use the same <Name> syntax as scripts/screen.py.
SCRIPT: list[tuple[str, float, float]] = [
    ("", 1.8, 0),            # first paint
    ("jjj", 1.0, 0.45),      # walk the files; the preview follows
    ("jj", 1.6, 0.45),       # README.md
    ("gg", 0.9, 0.2),        # back to the top (with the which-key popup)
    ("l", 0.9, 0),           # into crates/
    ("l", 0.9, 0),           # into crates/cli/
    ("j", 0.6, 0),           # src/
    ("l", 1.0, 0),           # into src/
    ("jjjj", 1.4, 0.4),      # syntax-highlighted previews
    ("T", 2.0, 0),           # maximise the preview
    ("T", 0.8, 0),
    ("hhh", 1.0, 0.35),      # back to the root
    ("/", 0.5, 0),           # incremental find
    ("con", 0.6, 0.22),
    ("<Enter>", 1.2, 0),
    ("<Tab>", 2.4, 0),       # spot: details of the hovered file
    ("<Esc>", 0.6, 0),
    ("S", 0.6, 0),           # content search across the tree
    ("yazi", 0.5, 0.22),
    ("<Enter>", 1.6, 0),
    ("jjj", 1.6, 0.4),       # browse the hits
    ("<Esc>", 1.2, 0),
]

SPECIAL = {
    "Esc": b"\x1b", "Enter": b"\r", "Tab": b"\t", "Space": b" ", "BS": b"\x7f",
    "Up": b"\x1b[A", "Down": b"\x1b[B", "Right": b"\x1b[C", "Left": b"\x1b[D",
}


def parse_keys(s: str) -> list[bytes]:
    out, i = [], 0
    while i < len(s):
        if s[i] == "<" and ">" in s[i:]:
            j = s.index(">", i)
            tok = s[i + 1 : j]
            if tok in SPECIAL:
                out.append(SPECIAL[tok])
            elif tok.startswith("C-") and len(tok) == 3:
                out.append(bytes([ord(tok[2].lower()) & 0x1F]))
            i = j + 1
        else:
            out.append(s[i].encode())
            i += 1
    return out


def find_font(style: str) -> str:
    out = subprocess.run(
        ["fc-match", "-f", "%{file}", f"JetBrainsMono Nerd Font Mono:style={style}"],
        capture_output=True, text=True, check=True,
    ).stdout
    if "JetBrainsMono" not in out:
        sys.exit("JetBrainsMono Nerd Font Mono is required (https://www.nerdfonts.com)")
    return out


class Recorder:
    def __init__(self, cmd: list[str], cwd: Path, env: dict[str, str]) -> None:
        self.screen = pyte.Screen(COLS, ROWS)
        self.stream = pyte.Stream(self.screen)
        self.frames: list[tuple[float, list]] = []
        self.start = time.monotonic()
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            os.chdir(cwd)
            os.execvpe(cmd[0], cmd, env)
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLS, 0, 0))

    def snapshot(self) -> None:
        s = self.screen
        cells = [[s.buffer[y][x] for x in range(COLS)] for y in range(ROWS)]
        cursor = None if s.cursor.hidden else (s.cursor.x, s.cursor.y)
        frame = (cells, cursor)
        if self.frames and self.frames[-1][1] == frame:
            return
        self.frames.append((time.monotonic() - self.start, frame))

    def pump(self, secs: float) -> None:
        end = time.monotonic() + secs
        while (left := end - time.monotonic()) > 0:
            r, _, _ = select.select([self.fd], [], [], min(left, 0.02))
            if not r:
                continue
            try:
                data = os.read(self.fd, 1 << 16)
            except OSError:
                return
            if not data:
                return
            answer_queries(self.fd, data)
            self.stream.feed(data.decode("utf-8", "replace"))
            self.snapshot()

    def send(self, key: bytes) -> None:
        os.write(self.fd, key)

    def stop(self) -> None:
        try:
            os.write(self.fd, b"q")
            time.sleep(0.2)
            os.kill(self.pid, 9)
        except (OSError, ProcessLookupError):
            pass


def colour(value: str, default: tuple[int, int, int]) -> tuple[int, int, int]:
    if value == "default":
        return default
    hexa = PALETTE.get(value, value)
    try:
        return tuple(int(hexa[i : i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]
    except ValueError:
        return default


def paint(frame, fonts, cell_w: int, cell_h: int) -> Image.Image:
    cells, cursor = frame
    img = Image.new("RGB", (COLS * cell_w + 2 * PADDING, ROWS * cell_h + 2 * PADDING), BACKGROUND)
    draw = ImageDraw.Draw(img)
    for y, row in enumerate(cells):
        for x, c in enumerate(row):
            fg = colour(c.fg, FOREGROUND)
            bg = colour(c.bg, BACKGROUND)
            if c.reverse:
                fg, bg = bg, fg
            if cursor == (x, y):
                fg, bg = BACKGROUND, FOREGROUND
            px, py = PADDING + x * cell_w, PADDING + y * cell_h
            if bg != BACKGROUND:
                draw.rectangle([px, py, px + cell_w - 1, py + cell_h - 1], fill=bg)
            if c.data and c.data != " ":
                font = fonts["bold" if c.bold else "regular"]
                draw.text((px, py), c.data, font=font, fill=fg)
            if c.underscore:
                draw.line([px, py + cell_h - 2, px + cell_w - 1, py + cell_h - 2], fill=fg)
    return img


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--wisp", default=str(REPO / "target/release/wisp"))
    ap.add_argument("--out", default=str(REPO / "docs/screencast.gif"))
    ap.add_argument("--keep-frames", action="store_true")
    a = ap.parse_args()
    wisp = shutil.which(a.wisp) or a.wisp
    if not os.access(wisp, os.X_OK):
        sys.exit(f"no wisp binary at {wisp}; build it or pass --wisp")

    work = Path(tempfile.mkdtemp(prefix="wisp-screencast-"))
    home = work / "home"
    project = home / "wisp"
    project.mkdir(parents=True)
    archive = subprocess.run(["git", "archive", "HEAD"], cwd=REPO, capture_output=True, check=True)
    subprocess.run(["tar", "-x", "-C", str(project)], input=archive.stdout, check=True)
    env = {
        "HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin"), "TERM": "xterm-256color",
        "COLORTERM": "truecolor", "LANG": "C.UTF-8", "PWD": str(project),
        "XDG_CONFIG_HOME": str(home / ".config"), "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_STATE_HOME": str(home / ".local/state"), "XDG_DATA_HOME": str(home / ".local/share"),
    }

    rec = Recorder([wisp], project, env)
    try:
        for keys, pause, per_key in SCRIPT:
            for k in parse_keys(keys):
                rec.send(k)
                rec.pump(per_key or 0.05)
            rec.pump(pause)
    finally:
        end = time.monotonic() - rec.start
        rec.stop()
    if not rec.frames:
        sys.exit("wisp produced no output")

    fonts = {
        "regular": ImageFont.truetype(find_font("Regular"), FONT_SIZE),
        "bold": ImageFont.truetype(find_font("Bold"), FONT_SIZE),
    }
    asc, desc = fonts["regular"].getmetrics()
    cell_w = round(fonts["regular"].getlength("M"))
    cell_h = asc + desc  # exact, so powerline caps and box lines join up
    frames_dir = work / "frames"
    frames_dir.mkdir()
    concat = []
    times = [t for t, _ in rec.frames] + [end]
    for i, (t, frame) in enumerate(rec.frames):
        path = frames_dir / f"{i:05d}.png"
        paint(frame, fonts, cell_w, cell_h).save(path)
        concat.append(f"file '{path}'\nduration {max(times[i + 1] - t, 0.02):.3f}\n")
    concat.append(f"file '{frames_dir / f'{len(rec.frames) - 1:05d}.png'}'\n")
    (work / "frames.txt").write_text("".join(concat))

    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0",
         "-i", str(work / "frames.txt"),
         "-fps_mode", "vfr", "-vf", "split[a][b];[a]palettegen=stats_mode=diff[p];"
                "[b][p]paletteuse=dither=none:diff_mode=rectangle",
         a.out],
        check=True,
    )
    size = os.path.getsize(a.out) / 1024
    print(f"{a.out}: {len(rec.frames)} screens, {end:.1f} s, {size:.0f} KiB")
    if a.keep_frames:
        print(f"frames kept in {frames_dir}")
    else:
        shutil.rmtree(work)


if __name__ == "__main__":
    main()
