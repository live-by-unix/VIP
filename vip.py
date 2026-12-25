#!/usr/bin/env python3
"""VIP Editor 3.0.0 — a safer single-buffer terminal text editor.

Run: python3 VIP.py [FILE]
Only the Python standard library is required.
"""
from __future__ import annotations

import argparse
import curses
import hashlib
import locale
import os
import re
import signal
import stat
import sys
import tempfile
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

VERSION = "3.0.0"
TAB_SIZE = 4
MIN_HEIGHT, MIN_WIDTH = 3, 20
AUTOSAVE_SECONDS = 2.0
MAX_UNDO = 1000
MENU = "^S Save  ^Q Quit  ^F Find  ^Z Undo  ^R Redo  Arrows Move  Tab Insert"
KEYWORDS = set("False None True and as assert async await break class continue def del elif else except finally for from global if import in is lambda nonlocal not or pass raise return try while with yield".split())


class EditorError(Exception):
    pass


@dataclass
class Snapshot:
    lines: list[str]
    seps: list[str]
    final_newline: bool
    x: int
    y: int


@dataclass
class Document:
    path: str
    lines: list[str]
    seps: list[str]
    encoding: str = "utf-8"
    bom: bytes = b""
    final_newline: bool = False
    mode: Optional[int] = None
    original: Optional[bytes] = None
    original_stat: Optional[tuple[int, int, int, int]] = None
    x: int = 0
    y: int = 0
    preferred_sep: str = "\n"
    modified: bool = False
    binary: bool = False

    @staticmethod
    def _stat_signature(st: os.stat_result):
        return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)

    @classmethod
    def load(cls, path: str) -> "Document":
        try:
            st = os.stat(path, follow_symlinks=True)
            if not stat.S_ISREG(st.st_mode):
                raise EditorError(
                    f"Not a regular file (pipes/devices are not supported): {path}"
                )
            with open(path, "rb") as f:
                raw = f.read()
        except FileNotFoundError:
            return cls(path, [""], [], original=None)
        except OSError as exc:
            raise EditorError(f"Cannot read {path}: {exc}") from exc

        bom, payload, enc = b"", raw, "utf-8"

        # UTF-32 BOMs must be checked before UTF-16.
        if raw.startswith(b"\xff\xfe\x00\x00"):
            bom, payload, enc = raw[:4], raw[4:], "utf-32-le"
        elif raw.startswith(b"\x00\x00\xfe\xff"):
            bom, payload, enc = raw[:4], raw[4:], "utf-32-be"
        elif raw.startswith(b"\xef\xbb\xbf"):
            bom, payload, enc = raw[:3], raw[3:], "utf-8"
        elif raw.startswith(b"\xff\xfe"):
            bom, payload, enc = raw[:2], raw[2:], "utf-16-le"
        elif raw.startswith(b"\xfe\xff"):
            bom, payload, enc = raw[:2], raw[2:], "utf-16-be"
        else:
            if b"\x00" in raw:
                raise EditorError(
                    "This appears to be a binary file; refusing to edit it as text."
                )
            try:
                payload.decode("utf-8")
            except UnicodeDecodeError:
                enc = "latin-1"

        try:
            text = payload.decode(enc)
        except UnicodeDecodeError as exc:
            raise EditorError(
                f"Cannot decode {path} ({enc}): {exc}"
            ) from exc

        parts = re.split(r"(\r\n|\n|\r)", text)
        lines, seps = [], []

        for i in range(0, len(parts), 2):
            lines.append(parts[i])
            if i + 1 < len(parts):
                seps.append(parts[i + 1])

        final = bool(seps and len(lines) == len(seps))

        if final:
            lines.pop()

        if not lines:
            lines = [""]

        counts = {
            s: seps.count(s)
            for s in ("\n", "\r\n", "\r")
        }

        preferred = max(counts, key=counts.get) if seps else "\n"

        return cls(
            path,
            lines,
            seps,
            enc,
            bom,
            final,
            stat.S_IMODE(st.st_mode),
            raw,
            cls._stat_signature(st),
            preferred_sep=preferred,
        )

    def snapshot(self) -> Snapshot:
        return Snapshot(
            self.lines.copy(),
            self.seps.copy(),
            self.final_newline,
            self.x,
            self.y,
        )

    def restore(self, s: Snapshot):
        self.lines = s.lines.copy()
        self.seps = s.seps.copy()
        self.final_newline = s.final_newline
        self.x, self.y = s.x, s.y
        self.clamp()
        self.modified = True

    def clamp(self):
        if not self.lines:
            self.lines = [""]

        self.y = max(0, min(self.y, len(self.lines) - 1))
        self.x = max(0, min(self.x, len(self.lines[self.y])))

    def serialized_text(self) -> str:
        out = []

        for i, line in enumerate(self.lines):
            out.append(line)

            if i < len(self.lines) - 1:
                out.append(
                    self.seps[i]
                    if i < len(self.seps)
                    else self.preferred_sep
                )

        if self.final_newline:
            out.append(
                self.seps[-1]
                if len(self.seps) >= len(self.lines)
                else self.preferred_sep
            )

        return "".join(out)

    def serialized(self) -> bytes:
        return self.bom + self.serialized_text().encode(self.encoding)

    def insert(self, text: str) -> bool:
        if not text:
            return False

        # Pasted text is inserted as a block.
        # No automatic indentation is applied.
        text = text.replace("\r\n", "\n").replace("\r", "\n")

        before = self.lines[self.y][:self.x]
        after = self.lines[self.y][self.x:]

        chunks = text.split("\n")

        if len(chunks) == 1:
            self.lines[self.y] = before + text + after
            self.x += len(text)
        else:
            replacement = (
                [before + chunks[0]]
                + chunks[1:-1]
                + [chunks[-1] + after]
            )

            self.lines[self.y:self.y + 1] = replacement

            self.seps[self.y:self.y] = (
                [self.preferred_sep] * (len(replacement) - 1)
            )

            self.y += len(replacement) - 1
            self.x = len(chunks[-1])

        self.modified = True
        return True

    def insert_newline(self):
        line = self.lines[self.y]

        left, right = line[:self.x], line[self.x:]

        indent = re.match(r"[ \t]*", left).group(0)

        self.lines[self.y:self.y + 1] = [
            left,
            (indent + right) if right.strip() else right,
        ]

        self.seps.insert(self.y, self.preferred_sep)

        self.y += 1
        self.x = len(indent) if right.strip() else 0

        self.modified = True

    @staticmethod
    def prev_grapheme(s: str, i: int) -> int:
        if i <= 0:
            return 0

        i -= 1

        while i > 0 and (
            unicodedata.combining(s[i])
            or s[i] == "\u200d"
            or s[i - 1] == "\u200d"
            or 0xFE00 <= ord(s[i]) <= 0xFE0F
            or 0x1F3FB <= ord(s[i]) <= 0x1F3FF
        ):
            i -= 1

        return i

    @staticmethod
    def next_grapheme(s: str, i: int) -> int:
        if i >= len(s):
            return len(s)

        i += 1

        while i < len(s) and (
            unicodedata.combining(s[i])
            or s[i] == "\u200d"
            or s[i - 1] == "\u200d"
            or 0xFE00 <= ord(s[i]) <= 0xFE0F
            or 0x1F3FB <= ord(s[i]) <= 0x1F3FF
        ):
            i += 1

        return i

    def backspace(self):
        if self.x:
            line = self.lines[self.y]
            start = self.prev_grapheme(line, self.x)

            self.lines[self.y] = (
                line[:start] + line[self.x:]
            )

            self.x = start

        elif self.y:
            prev = self.lines[self.y - 1]

            self.x = len(prev)
            self.lines[self.y - 1] = prev + self.lines[self.y]

            del self.lines[self.y]
            del self.seps[self.y - 1]

            self.y -= 1

        else:
            return False

        self.modified = True
        return True

    def delete(self):
        line = self.lines[self.y]

        if self.x < len(line):
            end = self.next_grapheme(line, self.x)

            self.lines[self.y] = (
                line[:self.x] + line[end:]
            )

        elif self.y < len(self.lines) - 1:
            self.lines[self.y] += self.lines.pop(self.y + 1)
            del self.seps[self.y]

        else:
            return False

        self.modified = True
        return True

    def move(self, dx=0, dy=0, preferred_col=None):
        if dx < 0:
            if self.x:
                self.x = self.prev_grapheme(
                    self.lines[self.y], self.x
                )
            elif self.y:
                self.y -= 1
                self.x = len(self.lines[self.y])

        elif dx > 0:
            if self.x < len(self.lines[self.y]):
                self.x = self.next_grapheme(
                    self.lines[self.y], self.x
                )
            elif self.y < len(self.lines) - 1:
                self.y += 1
                self.x = 0

        if dy:
            target = max(
                0,
                min(len(self.lines) - 1, self.y + dy),
            )

            col = self.x if preferred_col is None else preferred_col

            self.y = target
            self.x = min(col, len(self.lines[target]))

    def save(self, force=False):
        target = os.path.abspath(self.path)
        data = self.serialized()

        try:
            try:
                st = os.stat(target, follow_symlinks=True)
            except FileNotFoundError:
                st = None

            if st is not None:
                if not stat.S_ISREG(st.st_mode):
                    raise EditorError(
                        "Refusing to overwrite a non-regular file."
                    )

                if not force:
                    current = Path(target).read_bytes()

                    if self.original is None or current != self.original:
                        raise EditorError(
                            "File changed on disk since opening. "
                            "Save cancelled; reload or use forced save."
                        )

                    if self.mode is not None and not (
                        self.mode & (
                            stat.S_IWUSR
                            | stat.S_IWGRP
                            | stat.S_IWOTH
                        )
                    ):
                        raise EditorError(
                            "File is read-only. Change permissions "
                            "or explicitly force the save."
                        )

                # In-place writing preserves the inode, hard links,
                # ownership and existing extended attributes.
                with open(target, "r+b") as f:
                    f.seek(0)
                    f.write(data)
                    f.truncate()
                    f.flush()
                    os.fsync(f.fileno())

            else:
                parent = os.path.dirname(target) or "."

                fd, tmp = tempfile.mkstemp(
                    prefix=".vip-",
                    dir=parent,
                )

                try:
                    with os.fdopen(fd, "wb") as f:
                        f.write(data)
                        f.flush()
                        os.fsync(f.fileno())

                    os.replace(tmp, target)

                finally:
                    if os.path.exists(tmp):
                        os.unlink(tmp)

            st2 = os.stat(target)

            self.original = data
            self.original_stat = self._stat_signature(st2)
            self.mode = stat.S_IMODE(st2.st_mode)
            self.path = target
            self.modified = False

        except EditorError:
            raise

        except OSError as exc:
            raise EditorError(
                f"Cannot save {target}: {exc}"
            ) from exc


class History:
    """Bounded patch history."""

    def __init__(self, initial: Snapshot):
        self.undo_stack = []
        self.redo_stack = []
        self.last = initial

    @staticmethod
    def _delta(old: Snapshot, new: Snapshot):
        prefix = 0

        limit = min(len(old.lines), len(new.lines))

        while (
            prefix < limit
            and old.lines[prefix] == new.lines[prefix]
        ):
            prefix += 1

        suffix = 0

        while (
            suffix < len(old.lines) - prefix
            and suffix < len(new.lines) - prefix
            and old.lines[-1 - suffix] == new.lines[-1 - suffix]
        ):
            suffix += 1

        oe = len(old.lines) - suffix
        ne = len(new.lines) - suffix

        old_seps = old.seps[prefix:max(prefix, oe - 1)]
        new_seps = new.seps[prefix:max(prefix, ne - 1)]

        return (
            prefix,
            old.lines[prefix:oe],
            new.lines[prefix:ne],
            old_seps,
            new_seps,
            (old.final_newline, old.x, old.y),
            (new.final_newline, new.x, new.y),
        )

    @staticmethod
    def _apply(base: Snapshot, delta, forward: bool) -> Snapshot:
        (
            pos,
            old_lines,
            new_lines,
            old_seps,
            new_seps,
            old_meta,
            new_meta,
        ) = delta

        remove_lines, add_lines = (
            (old_lines, new_lines)
            if forward
            else (new_lines, old_lines)
        )

        remove_seps, add_seps = (
            (old_seps, new_seps)
            if forward
            else (new_seps, old_seps)
        )

        lines = base.lines.copy()
        seps = base.seps.copy()

        lines[pos:pos + len(remove_lines)] = add_lines
        seps[pos:pos + len(remove_seps)] = add_seps

        meta = new_meta if forward else old_meta

        return Snapshot(
            lines,
            seps,
            meta[0],
            meta[1],
            meta[2],
        )

    def record(self, state: Snapshot):
        self.undo_stack.append(
            self._delta(self.last, state)
        )

        if len(self.undo_stack) > MAX_UNDO:
            del self.undo_stack[0]

        self.redo_stack.clear()
        self.last = state

    def undo(self, current: Snapshot):
        if not self.undo_stack:
            return None

        delta = self.undo_stack.pop()

        state = self._apply(
            self.last,
            delta,
            False,
        )

        self.redo_stack.append(delta)
        self.last = state

        return state

    def redo(self, current: Snapshot):
        if not self.redo_stack:
            return None

        delta = self.redo_stack.pop()

        state = self._apply(
            self.last,
            delta,
            True,
        )

        self.undo_stack.append(delta)
        self.last = state

        return state


def char_width(ch: str) -> int:
    cat = unicodedata.category(ch)

    if unicodedata.combining(ch) or cat in (
        "Cc", "Cf", "Mn", "Me"
    ):
        return 0

    return (
        2
        if unicodedata.east_asian_width(ch) in ("W", "F")
        else 1
    )


def visual_column(text: str, tab_size=TAB_SIZE, start_col=0) -> int:
    col = start_col

    for ch in text:
        col += (
            tab_size - col % tab_size
            if ch == "\t"
            else char_width(ch)
        )

    return col


def expand_tabs(text: str, start_col=0) -> str:
    out = []
    col = start_col

    for ch in text:
        if ch == "\t":
            n = TAB_SIZE - col % TAB_SIZE
            out.append(" " * n)
            col += n
        else:
            out.append(ch)
            col += char_width(ch)

    return "".join(out)


def display_safe(s: str) -> str:
    out = []

    for ch in s:
        if unicodedata.category(ch) == "Cc":
            out.append("�")
        else:
            out.append(ch)

    return "".join(out)


def syntax_runs(line: str):
    import io
    import tokenize

    spans = []

    try:
        for tok in tokenize.generate_tokens(
            io.StringIO(line + "\n").readline
        ):
            kind, value, start, end, _ = tok
            color = 0

            if kind == tokenize.NAME and value in KEYWORDS:
                color = curses.color_pair(3)
            elif kind == tokenize.NUMBER:
                color = curses.color_pair(4)
            elif kind == tokenize.STRING:
                color = curses.color_pair(5)
            elif kind == tokenize.COMMENT:
                color = curses.color_pair(6)

            if color:
                spans.append(
                    (start[1], end[1], color)
                )

    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass

    return spans


def safe_addstr(win, y, x, text, attr=0):
    h, w = win.getmaxyx()

    if 0 <= y < h and 0 <= x < w and text:
        try:
            win.addnstr(
                y,
                x,
                text,
                max(0, w - x),
                attr,
            )
        except curses.error:
            pass


def draw_document(
    stdscr,
    doc,
    top,
    left,
    height,
    width,
    python_mode,
):
    gutter = max(4, len(str(len(doc.lines))) + 2)

    for sy in range(height):
        n = top + sy

        if n >= len(doc.lines):
            break

        safe_addstr(
            stdscr,
            sy + 1,
            0,
            f"{n + 1:>{gutter - 1}} ",
            curses.color_pair(2),
        )

        line = display_safe(
            expand_tabs(doc.lines[n])
        )

        col = 0
        visible = []
        positions = []

        for ch in line:
            cw = max(0, char_width(ch))
            positions.append((col, col + cw))
            col += cw

        for ch, (a, b) in zip(line, positions):
            if b > left and a < left + max(0, width - gutter):
                visible.append(ch)

        safe_addstr(
            stdscr,
            sy + 1,
            gutter,
            "".join(visible),
        )

        if python_mode:
            for start, end, attr in syntax_runs(doc.lines[n]):
                pre = visual_column(doc.lines[n][:start])
                finish = visual_column(doc.lines[n][:end])

                if pre >= left and pre < left + width - gutter:
                    safe_addstr(
                        stdscr,
                        sy + 1,
                        gutter + pre - left,
                        display_safe(
                            expand_tabs(
                                doc.lines[n][start:end]
                            )
                        ),
                        attr,
                    )


def find_next(doc, query, start_y, start_x):
    if not query:
        return None

    needle = query.casefold()

    for off in range(len(doc.lines)):
        y = (start_y + off) % len(doc.lines)
        line = doc.lines[y].casefold()

        begin = start_x + 1 if off == 0 else 0

        pos = line.find(needle, begin)

        if pos >= 0:
            return y, pos

    return None


def prompt(stdscr, label, initial=""):
    """Resize-safe editable prompt. Esc cancels."""
    value = list(initial)
    cursor = len(value)

    while True:
        h, w = stdscr.getmaxyx()

        stdscr.move(max(0, h - 1), 0)

        safe_addstr(
            stdscr,
            h - 1,
            0,
            " " * max(0, w - 1),
            curses.color_pair(1),
        )

        shown = label + "".join(value)

        safe_addstr(
            stdscr,
            h - 1,
            0,
            shown[max(0, len(shown) - max(1, w - 1)):],
            curses.color_pair(1),
        )

        try:
            cx = min(
                max(0, w - 1),
                len(label) + cursor,
            )

            stdscr.move(max(0, h - 1), cx)
            stdscr.refresh()

            key = stdscr.get_wch()

        except curses.error:
            continue

        if key in ("\n", "\r", curses.KEY_ENTER):
            return "".join(value)

        if key == "\x1b":
            return None

        if key == curses.KEY_LEFT:
            cursor = max(0, cursor - 1)

        elif key == curses.KEY_RIGHT:
            cursor = min(len(value), cursor + 1)

        elif key == curses.KEY_HOME:
            cursor = 0

        elif key == curses.KEY_END:
            cursor = len(value)

        elif key in (
            curses.KEY_BACKSPACE,
            "\x7f",
            "\x08",
        ):
            if cursor:
                cursor -= 1
                value.pop(cursor)

        elif isinstance(key, str) and key.isprintable():
            value.insert(cursor, key)
            cursor += 1


def recovery_path(path):
    key = hashlib.sha256(
        os.path.abspath(path).encode()
    ).hexdigest()[:20]

    return os.path.join(
        os.path.expanduser("~"),
        ".vip-recovery-" + key,
    )


def write_recovery(doc):
    if not doc.modified:
        return

    target = recovery_path(doc.path)
    tmp = target + ".tmp"

    try:
        payload = doc.serialized()

        with open(tmp, "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())

        os.replace(tmp, target)

    except OSError:
        pass


def clear_recovery(path):
    try:
        os.unlink(recovery_path(path))
    except OSError:
        pass


def confirm(stdscr, message):
    h, w = stdscr.getmaxyx()

    safe_addstr(
        stdscr,
        h - 1,
        0,
        message[:max(0, w - 1)],
        curses.color_pair(7),
    )

    stdscr.refresh()

    try:
        key = stdscr.get_wch()
    except curses.error:
        return False

    return isinstance(key, str) and key.lower() == "y"


def editor(stdscr, path):
    curses.raw()
    curses.noecho()
    stdscr.keypad(True)
    stdscr.timeout(250)

    try:
        os.write(1, b"\x1b[?2004h")
    except OSError:
        pass

    try:
        curses.curs_set(1)
    except curses.error:
        pass

    if curses.has_colors():
        curses.start_color()

        try:
            curses.use_default_colors()

            for i, fg, bg in [
                (1, curses.COLOR_BLACK, curses.COLOR_CYAN),
                (2, curses.COLOR_GREEN, -1),
                (3, curses.COLOR_MAGENTA, -1),
                (4, curses.COLOR_YELLOW, -1),
                (5, curses.COLOR_BLUE, -1),
                (6, curses.COLOR_RED, -1),
                (7, curses.COLOR_WHITE, curses.COLOR_RED),
                (8, curses.COLOR_WHITE, curses.COLOR_BLUE),
            ]:
                curses.init_pair(i, fg, bg)

        except curses.error:
            pass

    doc = Document.load(path)
    rp = recovery_path(path)

    if os.path.exists(rp):
        if confirm(stdscr, "Recovery file exists. Recover it? (y/N) "):
            try:
                recovered = Document.load(rp)

                doc.lines = recovered.lines
                doc.seps = recovered.seps
                doc.final_newline = recovered.final_newline
                doc.modified = True

            except EditorError:
                pass

    hist = History(doc.snapshot())

    status = "Ready"
    error = False

    top = left = 0
    preferred_col = None
    query = ""
    last_auto = time.monotonic()

    python_mode = path.lower().endswith(".py")

    while True:
        stdscr.erase()

        h, w = stdscr.getmaxyx()

        if h < MIN_HEIGHT or w < MIN_WIDTH:
            safe_addstr(
                stdscr,
                0,
                0,
                "Terminal too small — resize to continue.",
                curses.color_pair(7),
            )

            stdscr.refresh()

            key = stdscr.get_wch()

            if key == "\x11" and (
                not doc.modified
                or confirm(stdscr, "Unsaved changes. Quit? (y/N) ")
            ):
                if doc.modified:
                    clear_recovery(path)
                return

            continue

        gutter = max(4, len(str(len(doc.lines))) + 2)

        vh = h - 2
        vw = max(1, w - gutter)

        doc.clamp()

        if doc.y < top:
            top = doc.y
        elif doc.y >= top + vh:
            top = doc.y - vh + 1

        cv = visual_column(
            doc.lines[doc.y][:doc.x]
        )

        if cv < left:
            left = cv
        elif cv >= left + vw:
            left = cv - vw + 1

        line_width = visual_column(
            doc.lines[doc.y]
        )

        if line_width <= vw:
            left = 0

        title = (
            f" VIP {VERSION} | "
            f"{'*' if doc.modified else ' '} "
            f"{os.path.basename(path)} "
        )

        pos = f"Ln {doc.y + 1}, Col {doc.x + 1} "

        safe_addstr(
            stdscr,
            0,
            0,
            (
                title
                + " " * max(1, w - len(title) - len(pos))
                + pos
            )[:w],
            curses.color_pair(1),
        )

        draw_document(
            stdscr,
            doc,
            top,
            left,
            vh,
            w,
            python_mode,
        )

        safe_addstr(
            stdscr,
            h - 1,
            0,
            (status or MENU)[:w].ljust(w),
            curses.color_pair(
                7 if error else (8 if status else 1)
            ),
        )

        cx = gutter + cv - left
        cy = doc.y - top + 1

        if 1 <= cy < h - 1 and gutter <= cx < w:
            try:
                stdscr.move(cy, cx)
            except curses.error:
                pass

        stdscr.refresh()

        if (
            doc.modified
            and time.monotonic() - last_auto >= AUTOSAVE_SECONDS
        ):
            write_recovery(doc)
            last_auto = time.monotonic()

        try:
            key = stdscr.get_wch()
        except curses.error:
            continue

        status = ""
        error = False
        changed = False

        if key == "\x1b":
            # Recognize bracketed paste sequences.
            seq = ""
            stdscr.timeout(35)

            try:
                for _ in range(5):
                    part = stdscr.get_wch()

                    if not isinstance(part, str):
                        break

                    seq += part

                    if seq.endswith("[200~"):
                        break

            except curses.error:
                pass

            if seq.endswith("[200~"):
                paste = []
                tail = ""

                stdscr.timeout(-1)

                while True:
                    try:
                        ch = stdscr.get_wch()
                    except curses.error:
                        break

                    if not isinstance(ch, str):
                        continue

                    tail += ch

                    if tail.endswith("\x1b[201~"):
                        tail = tail[:-6]
                        paste.append(tail)
                        break

                    if len(tail) > 6:
                        paste.append(tail[:-6])
                        tail = tail[-6:]

                if tail:
                    paste.append(tail)

                changed = doc.insert("".join(paste))

                stdscr.timeout(250)

                if changed:
                    hist.record(doc.snapshot())
                    write_recovery(doc)
                    last_auto = time.monotonic()

                continue

            stdscr.timeout(250)
            continue

        if key == "\x11":
            if not doc.modified:
                clear_recovery(path)
                return

            if confirm(
                stdscr,
                "Unsaved changes. Quit without saving? (y/N) ",
            ):
                clear_recovery(path)
                return

            continue

        if key == "\x13":
            try:
                doc.save()
                clear_recovery(path)
                status = "Saved"

            except EditorError as exc:
                status = str(exc)
                error = True

            continue

        if key == "\x06":
            found = prompt(stdscr, "Find: ", query)

            if found is not None:
                query = found

                match = find_next(
                    doc,
                    query,
                    doc.y,
                    doc.x,
                )

                if match:
                    doc.y, doc.x = match
                    preferred_col = None
                    status = f"Found: {query}"

                elif query:
                    status = f"Not found: {query}"
                    error = True

            continue

        if key == "\x1a":
            state = hist.undo(doc.snapshot())

            if state:
                doc.restore(state)
                status = "Undo"
            else:
                status = "Nothing to undo"
                error = True

            continue

        if key == "\x12":
            state = hist.redo(doc.snapshot())

            if state:
                doc.restore(state)
                status = "Redo"
            else:
                status = "Nothing to redo"
                error = True

            continue

        if key == curses.KEY_LEFT:
            doc.move(dx=-1)
            preferred_col = None

        elif key == curses.KEY_RIGHT:
            doc.move(dx=1)
            preferred_col = None

        elif key in (curses.KEY_UP, curses.KEY_DOWN):
            if preferred_col is None:
                preferred_col = doc.x

            doc.move(
                dy=-1 if key == curses.KEY_UP else 1,
                preferred_col=preferred_col,
            )

        elif key == curses.KEY_HOME:
            doc.x = 0
            preferred_col = None

        elif key == curses.KEY_END:
            doc.x = len(doc.lines[doc.y])
            preferred_col = None

        elif key == curses.KEY_PPAGE:
            doc.move(dy=-(h - 2))
            preferred_col = None

        elif key == curses.KEY_NPAGE:
            doc.move(dy=h - 2)
            preferred_col = None

        elif key in (
            curses.KEY_BACKSPACE,
            "\x08",
            "\x7f",
        ):
            changed = doc.backspace()

        elif key == curses.KEY_DC:
            changed = doc.delete()

        elif key in ("\n", "\r", curses.KEY_ENTER):
            doc.insert_newline()
            changed = True

        elif key == "\t":
            changed = doc.insert("\t")

        elif isinstance(key, str) and key.isprintable():
            changed = doc.insert(key)

        if changed:
            hist.record(doc.snapshot())
            write_recovery(doc)
            last_auto = time.monotonic()
            preferred_col = None


def main(argv=None):
    try:
        locale.setlocale(locale.LC_ALL, "")
    except locale.Error:
        for candidate in ("C.UTF-8", "en_US.UTF-8"):
            try:
                locale.setlocale(locale.LC_ALL, candidate)
                break
            except locale.Error:
                continue

    parser = argparse.ArgumentParser(
        prog="VIP.py",
        description="VIP terminal text editor",
    )

    parser.add_argument(
        "file",
        nargs="?",
        help="file to edit",
    )

    args = parser.parse_args(argv)

    path = args.file

    if path is None:
        print(f"VIP Editor {VERSION}")

        try:
            path = input("File to create/edit: ")
        except (EOFError, KeyboardInterrupt):
            print()
            return 1

    if not path:
        return 1

    path = os.path.abspath(
        os.path.expanduser(path)
    )

    if os.path.isdir(path):
        print(
            f"VIP: '{path}' is a directory",
            file=sys.stderr,
        )
        return 1

    if not os.path.exists(path):
        parent = os.path.dirname(path)

        if not os.path.isdir(parent):
            print(
                f"VIP: parent directory does not exist: {parent}",
                file=sys.stderr,
            )
            return 1

    try:
        curses.wrapper(editor, path)
        return 0

    except (EditorError, OSError, curses.error) as exc:
        print(f"VIP: {exc}", file=sys.stderr)
        return 1

    except KeyboardInterrupt:
        print(
            "\nVIP: interrupted; recovery file retained.",
            file=sys.stderr,
        )
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
