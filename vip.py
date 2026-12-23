#!/usr/bin/env python3
"""VIP Editor 2.1.0 — a safe, single-buffer terminal text editor.

Run with: python3 VIP.py [FILE]
Only the Python standard library is required.
"""

from __future__ import annotations

import curses
import locale
import os
import re
import stat
import sys
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


VERSION = "2.1.0"
MAX_HISTORY = 200
TAB_SIZE = 4
MIN_HEIGHT = 3
MIN_WIDTH = 24

MENU = (
    "^S Save  ^Q Quit  ^F Find  ^Z Undo  ^R Redo  "
    "Arrows Move  Tab Insert"
)

KEYWORDS = {
    "False", "None", "True", "and", "as", "assert", "async", "await",
    "break", "class", "continue", "def", "del", "elif", "else", "except",
    "finally", "for", "from", "global", "if", "import", "in", "is",
    "lambda", "nonlocal", "not", "or", "pass", "raise", "return", "try",
    "while", "with", "yield",
}


class EditorError(Exception):
    """Base error shown to the user."""


@dataclass
class Snapshot:
    lines: list[str]
    x: int
    y: int


@dataclass
class Document:
    path: str
    lines: list[str]
    newline: str = "\n"
    encoding: str = "utf-8"
    bom: bytes = b""
    final_newline: bool = False
    mode: Optional[int] = None
    saved_lines: Optional[list[str]] = None
    x: int = 0
    y: int = 0
    modified: bool = False

    @classmethod
    def load(cls, path: str) -> "Document":
        try:
            with open(path, "rb") as f:
                raw = f.read()
            file_mode = stat.S_IMODE(os.stat(path).st_mode)
        except FileNotFoundError:
            return cls(path=path, lines=[""])
        except OSError as exc:
            raise EditorError(f"Cannot read {path}: {exc}") from exc

        bom = b""
        encoding = "utf-8"
        payload = raw
        if raw.startswith(b"\xef\xbb\xbf"):
            bom, payload, encoding = b"\xef\xbb\xbf", raw[3:], "utf-8"
        elif raw.startswith(b"\xff\xfe"):
            bom, payload, encoding = b"\xff\xfe", raw[2:], "utf-16-le"
        elif raw.startswith(b"\xfe\xff"):
            bom, payload, encoding = b"\xfe\xff", raw[2:], "utf-16-be"
        else:
            try:
                payload.decode("utf-8")
            except UnicodeDecodeError:
                encoding = "latin-1"

        try:
            text = payload.decode(encoding)
        except UnicodeDecodeError as exc:
            raise EditorError(f"Cannot decode {path} ({encoding}): {exc}") from exc

        crlf = text.count("\r\n")
        without_crlf = text.replace("\r\n", "")
        lf = without_crlf.count("\n")
        cr = without_crlf.count("\r")
        newline = "\r\n" if crlf >= lf and crlf >= cr and crlf else (
            "\r" if cr > lf and cr else "\n"
        )
        final_newline = text.endswith(("\n", "\r"))
        if not text:
            lines = [""]
        else:
            lines = re.split(r"\r\n|\n|\r", text)
            if final_newline:
                lines.pop()
            if not lines:
                lines = [""]
        return cls(
            path=path, lines=lines, newline=newline, encoding=encoding,
            bom=bom, final_newline=final_newline, mode=file_mode,
            saved_lines=lines.copy()
        )

    def snapshot(self) -> Snapshot:
        return Snapshot(self.lines.copy(), self.x, self.y)

    def restore(self, state: Snapshot) -> None:
        self.lines = state.lines.copy() or [""]
        self.x, self.y = state.x, state.y
        self.clamp()
        self.modified = self.saved_lines is None or self.lines != self.saved_lines

    def clamp(self) -> None:
        if not self.lines:
            self.lines = [""]
        self.y = max(0, min(self.y, len(self.lines) - 1))
        self.x = max(0, min(self.x, len(self.lines[self.y])))

    def serialized(self) -> str:
        body = self.newline.join(self.lines)
        if self.final_newline:
            body += self.newline
        return body

    def insert(self, value: str) -> bool:
        if not value:
            return False
        line = self.lines[self.y]
        self.lines[self.y] = line[:self.x] + value + line[self.x:]
        self.x += len(value)
        self.modified = True
        return True

    def insert_newline(self) -> None:
        line = self.lines[self.y]
        left, right = line[:self.x], line[self.x:]
        indent = re.match(r"[ \t]*", left).group(0)
        self.lines[self.y:self.y + 1] = [left, indent + right]
        self.y += 1
        self.x = len(indent)
        self.modified = True

    def backspace(self) -> bool:
        if self.x:
            line = self.lines[self.y]
            self.lines[self.y] = line[:self.x - 1] + line[self.x:]
            self.x -= 1
        elif self.y:
            previous = self.lines[self.y - 1]
            self.x = len(previous)
            self.lines[self.y - 1] = previous + self.lines[self.y]
            del self.lines[self.y]
            self.y -= 1
        else:
            return False
        self.modified = True
        return True

    def delete(self) -> bool:
        line = self.lines[self.y]
        if self.x < len(line):
            self.lines[self.y] = line[:self.x] + line[self.x + 1:]
        elif self.y < len(self.lines) - 1:
            self.lines[self.y] += self.lines.pop(self.y + 1)
        else:
            return False
        self.modified = True
        return True

    def move(self, dx: int = 0, dy: int = 0) -> None:
        if dx < 0:
            if self.x:
                self.x -= 1
            elif self.y:
                self.y -= 1
                self.x = len(self.lines[self.y])
        elif dx > 0:
            if self.x < len(self.lines[self.y]):
                self.x += 1
            elif self.y < len(self.lines) - 1:
                self.y += 1
                self.x = 0
        if dy:
            self.y = max(0, min(len(self.lines) - 1, self.y + dy))
            self.x = min(self.x, len(self.lines[self.y]))

    def save(self) -> None:
        target = os.path.realpath(self.path)
        parent = os.path.dirname(target) or "."
        data = self.bom + self.serialized().encode(self.encoding)
        temp_path = None
        try:
            fd, temp_path = tempfile.mkstemp(prefix=".vip-", dir=parent)
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            if self.mode is not None:
                os.chmod(temp_path, self.mode)
            os.replace(temp_path, target)
            temp_path = None
            try:
                dir_fd = os.open(parent, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
            self.path = target
            self.modified = False
            self.saved_lines = self.lines.copy()
            self.mode = stat.S_IMODE(os.stat(target).st_mode)
        except OSError as exc:
            raise EditorError(f"Cannot save {self.path}: {exc}") from exc
        finally:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass


class History:
    def __init__(self, initial: Snapshot):
        self.undo_stack = [initial]
        self.redo_stack: list[Snapshot] = []

    def record(self, state: Snapshot) -> None:
        self.undo_stack.append(state)
        if len(self.undo_stack) > MAX_HISTORY + 1:
            del self.undo_stack[0]
        self.redo_stack.clear()

    def undo(self, current: Snapshot) -> Optional[Snapshot]:
        if len(self.undo_stack) <= 1:
            return None
        self.redo_stack.append(current)
        self.undo_stack.pop()
        return self.undo_stack[-1]

    def redo(self, current: Snapshot) -> Optional[Snapshot]:
        if not self.redo_stack:
            return None
        self.undo_stack.append(current)
        return self.redo_stack.pop()


def char_width(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    if unicodedata.category(ch) in ("Cc", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def visual_column(text: str, tab_size: int = TAB_SIZE) -> int:
    col = 0
    for ch in text:
        col += tab_size - col % tab_size if ch == "\t" else char_width(ch)
    return col


def expand_tabs(text: str, start_col: int = 0) -> str:
    out = []
    col = start_col
    for ch in text:
        if ch == "\t":
            count = TAB_SIZE - col % TAB_SIZE
            out.append(" " * count)
            col += count
        else:
            out.append(ch)
            col += char_width(ch)
    return "".join(out)


def syntax_runs(line: str) -> list[tuple[int, int, int]]:
    """Return (start, end, curses attribute) spans for Python source."""
    spans: list[tuple[int, int, int]] = []
    try:
        import io
        import tokenize
        for token in tokenize.generate_tokens(io.StringIO(line).readline):
            kind, value, start, end, _ = token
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
                spans.append((start[1], end[1], color))
    except (tokenize.TokenError, IndentationError):
        pass
    return spans


def safe_addstr(win, y: int, x: int, text: str, attr: int = 0) -> None:
    height, width = win.getmaxyx()
    if y < 0 or y >= height or x < 0 or x >= width or not text:
        return
    try:
        win.addnstr(y, x, text, max(0, width - x), attr)
    except curses.error:
        pass


def draw_document(stdscr, doc: Document, top: int, left: int,
                  height: int, width: int, python_mode: bool) -> None:
    gutter = max(4, len(str(len(doc.lines))) + 2)
    for screen_y in range(height):
        line_no = top + screen_y
        if line_no >= len(doc.lines):
            break
        safe_addstr(stdscr, screen_y + 1, 0, f"{line_no + 1:>{gutter - 1}} ",
                    curses.color_pair(2))
        line = doc.lines[line_no]
        rendered = expand_tabs(line)
        visible = rendered[left:left + max(0, width - gutter)]
        if not python_mode:
            safe_addstr(stdscr, screen_y + 1, gutter, visible)
            continue
        safe_addstr(stdscr, screen_y + 1, gutter, visible)
        if python_mode:
            for start, end, attr in syntax_runs(line):
                # Tab expansion changes display columns; map source offsets.
                prefix = visual_column(line[:start])
                finish = visual_column(line[:end])
                a, b = max(prefix, left), min(finish, left + width - gutter)
                if a < b:
                    safe_addstr(stdscr, screen_y + 1, gutter + a - left,
                                rendered[a:b], attr)


def find_next(doc: Document, query: str, start_y: int, start_x: int) -> Optional[tuple[int, int]]:
    if not query:
        return None
    needle = query.casefold()
    positions = []
    for y, line in enumerate(doc.lines):
        folded = line.casefold()
        begin = start_x + 1 if y == start_y else 0
        pos = folded.find(needle, begin)
        while pos >= 0:
            positions.append((y, pos))
            pos = folded.find(needle, pos + max(1, len(needle)))
    for y, x in positions:
        if (y, x) >= (start_y, start_x + 1):
            return y, x
    return positions[0] if positions else None


def prompt(stdscr, label: str, initial: str = "") -> Optional[str]:
    curses.curs_set(1)
    curses.echo()
    h, w = stdscr.getmaxyx()
    try:
        safe_addstr(stdscr, h - 1, 0, (label + initial)[:max(0, w - 1)],
                    curses.color_pair(1))
        stdscr.move(h - 1, min(len(label + initial), max(0, w - 1)))
        stdscr.refresh()
        raw = stdscr.getstr(h - 1, min(len(label + initial), max(0, w - 1)),
                            max(1, min(512, w - len(label) - 1)))
        return raw.decode(locale.getpreferredencoding(False), errors="replace")
    except (curses.error, KeyboardInterrupt):
        return None
    finally:
        curses.noecho()


def confirm_discard(stdscr) -> bool:
    h, w = stdscr.getmaxyx()
    message = "Unsaved changes. Quit without saving? (y/N) "
    safe_addstr(stdscr, h - 1, 0, message[:max(0, w - 1)],
                curses.color_pair(7))
    stdscr.refresh()
    try:
        key = stdscr.get_wch()
        return isinstance(key, str) and key.lower() == "y"
    except curses.error:
        return False


def editor(stdscr, path: str) -> None:
    curses.raw()
    curses.noecho()
    stdscr.keypad(True)
    try:
        curses.curs_set(1)
    except curses.error:
        pass
    if curses.has_colors():
        curses.start_color()
        try:
            curses.use_default_colors()
            curses.init_pair(1, curses.COLOR_BLACK, curses.COLOR_CYAN)
            curses.init_pair(2, curses.COLOR_GREEN, -1)
            curses.init_pair(3, curses.COLOR_MAGENTA, -1)
            curses.init_pair(4, curses.COLOR_YELLOW, -1)
            curses.init_pair(5, curses.COLOR_BLUE, -1)
            curses.init_pair(6, curses.COLOR_RED, -1)
            curses.init_pair(7, curses.COLOR_WHITE, curses.COLOR_RED)
            curses.init_pair(8, curses.COLOR_WHITE, curses.COLOR_BLUE)
        except curses.error:
            pass

    doc = Document.load(path)
    history = History(doc.snapshot())
    status = "Ready"
    status_error = False
    top = left = 0
    python_mode = path.lower().endswith(".py")
    query = ""

    while True:
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        if h < MIN_HEIGHT or w < MIN_WIDTH:
            safe_addstr(stdscr, 0, 0, "Terminal too small — resize or Ctrl+Q to quit.",
                        curses.color_pair(7))
            stdscr.refresh()
            try:
                key = stdscr.get_wch()
            except curses.error:
                continue
            if key in ("\x11", "\x03"):
                if not doc.modified or confirm_discard(stdscr):
                    return
            continue

        gutter = max(4, len(str(len(doc.lines))) + 2)
        view_h, view_w = h - 2, max(1, w - gutter)
        doc.clamp()
        if doc.y < top:
            top = doc.y
        elif doc.y >= top + view_h:
            top = doc.y - view_h + 1
        cursor_visual = visual_column(doc.lines[doc.y][:doc.x])
        if cursor_visual < left:
            left = cursor_visual
        elif cursor_visual >= left + view_w:
            left = cursor_visual - view_w + 1

        title = f" VIP {VERSION} | {'*' if doc.modified else ' '} {os.path.basename(path)} "
        position = f"Ln {doc.y + 1}, Col {doc.x + 1} "
        header = (title + " " * max(1, w - len(title) - len(position)) + position)[:w]
        safe_addstr(stdscr, 0, 0, header, curses.color_pair(1))
        draw_document(stdscr, doc, top, left, view_h, w, python_mode)

        footer = status if status else MENU
        if not status:
            footer = MENU
        safe_addstr(stdscr, h - 1, 0, footer[:w].ljust(w),
                    curses.color_pair(7 if status_error else (8 if status else 1)))
        cursor_x = gutter + cursor_visual - left
        cursor_y = doc.y - top + 1
        if 1 <= cursor_y < h - 1 and gutter <= cursor_x < w:
            try:
                stdscr.move(cursor_y, cursor_x)
            except curses.error:
                pass
        stdscr.refresh()

        try:
            key = stdscr.get_wch()
        except curses.error:
            continue
        status, status_error = "", False

        if key in ("\x11",):  # Ctrl+Q
            if not doc.modified or confirm_discard(stdscr):
                return
            continue
        if key in ("\x13",):  # Ctrl+S
            try:
                doc.save()
                status = "Saved"
            except EditorError as exc:
                status, status_error = str(exc), True
            continue
        if key in ("\x06",):  # Ctrl+F
            found = prompt(stdscr, "Find: ", query)
            if found is not None and found:
                query = found
                match = find_next(doc, query, doc.y, doc.x)
                if match:
                    doc.y, doc.x = match
                    status = f"Found: {query}"
                else:
                    status, status_error = f"Not found: {query}", True
            continue
        if key in ("\x1a",):  # Ctrl+Z
            state = history.undo(doc.snapshot())
            if state:
                doc.restore(state)
                doc.modified = True
                status = "Undo"
            else:
                status, status_error = "Nothing to undo", True
            continue
        if key in ("\x12",):  # Ctrl+R
            state = history.redo(doc.snapshot())
            if state:
                doc.restore(state)
                doc.modified = True
                status = "Redo"
            else:
                status, status_error = "Nothing to redo", True
            continue

        changed = False
        if key in (curses.KEY_LEFT,):
            doc.move(dx=-1)
        elif key in (curses.KEY_RIGHT,):
            doc.move(dx=1)
        elif key in (curses.KEY_UP,):
            doc.move(dy=-1)
        elif key in (curses.KEY_DOWN,):
            doc.move(dy=1)
        elif key == curses.KEY_HOME:
            doc.x = 0
        elif key == curses.KEY_END:
            doc.x = len(doc.lines[doc.y])
        elif key == curses.KEY_PPAGE:
            doc.move(dy=-(h - 2))
        elif key == curses.KEY_NPAGE:
            doc.move(dy=h - 2)
        elif key in (curses.KEY_BACKSPACE, "\x08", "\x7f"):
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
            history.record(doc.snapshot())


def resolve_path(value: str, interactive: bool) -> str:
    value = os.path.expanduser(value.strip())
    if not value:
        raise EditorError("No file path was provided.")
    if os.path.isabs(value):
        return os.path.abspath(value)
    if interactive:
        return os.path.abspath(os.path.join(os.path.expanduser("~"), value))
    return os.path.abspath(value)


def boot() -> int:
    try:
        locale.setlocale(locale.LC_ALL, "")
    except locale.Error:
        pass
    if len(sys.argv) > 1:
        path_input = " ".join(sys.argv[1:])
        interactive = False
    else:
        print(f"VIP Editor {VERSION}")
        try:
            path_input = input("File to create/edit (relative paths start in home): ")
        except (EOFError, KeyboardInterrupt):
            print()
            return 1
        interactive = True
    try:
        path = resolve_path(path_input, interactive)
        if os.path.isdir(path):
            raise EditorError(f"'{path}' is a directory.")
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        curses.wrapper(editor, path)
        return 0
    except (EditorError, OSError, curses.error) as exc:
        print(f"VIP: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nVIP: interrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(boot())
