"""Small, dependency-free presentation helpers for the terminal."""

from collections import defaultdict
import os
import shutil


TONES = {"title": "1;36", "good": "1;32", "warning": "1;33", "bad": "1;31", "muted": "2", "strong": "1"}


def text_value(value):
    value = str(value)
    return value if value.isprintable() else repr(value)


def byte_size(size):
    if size >= 1024 ** 3:
        return f"{size / 1024 ** 3:.2f} GiB"
    if size >= 1024 ** 2:
        return f"{size / 1024 ** 2:.1f} MiB"
    if size >= 1024:
        return f"{size / 1024:.1f} KiB"
    return f"{size:,} B"


class Terminal:
    def __init__(self, stream):
        self.stream = stream
        self.live = stream.isatty() and os.environ.get("TERM", "") != "dumb"
        self.color = self.live and "NO_COLOR" not in os.environ
        self.width = shutil.get_terminal_size().columns

    def symbol(self, rich, plain):
        if self.live:
            try:
                rich.encode(self.stream.encoding or "utf-8")
            except UnicodeEncodeError:
                return plain
            return rich
        return plain

    def style(self, text, tone):
        return f"\033[{TONES[tone]}m{text}\033[0m" if self.color else text

    def line(self, text="", *, flush=False):
        print(text, file=self.stream, flush=flush)

    def heading(self, title):
        self.line()
        brand = self.style(f"{self.symbol('◉', '*')}  SameDisc", "title")
        self.line(f" {brand}  /  {self.style(title, 'strong')}")
        self.line(" " + self.style(self.symbol("─", "-") * max(12, min(56, self.width - 2)), "muted"))

    def section(self, title):
        self.line()
        self.line(" " + self.style(title, "strong"))

    def rows(self, *rows):
        width = max(len(label) for label, _ in rows)
        for label, value in rows:
            self.line(f"   {self.style(label.ljust(width), 'muted')}  {text_value(value)}")

    def status(self, message, tone="good"):
        marks = {"good": ("✓", "+"), "warning": ("!", "!"), "bad": ("×", "x")}
        marker = self.symbol(*marks[tone])
        self.line(" " + self.style(f"{marker}  {text_value(message)}", tone))

    def bar(self, percent, width=18):
        filled = percent * width // 100
        fill = self.symbol("━", "=") * filled
        rest = self.symbol("─", "-") * (width - filled)
        return f"{self.style(fill, 'title')}{self.style(rest, 'muted')}"

    def directory(self, listing):
        children = defaultdict(list)
        for path, is_dir, size in listing:
            parent, _, name = path.rpartition("/")
            children[parent].append((path, name, is_dir, size))

        def branch(parent, indent):
            entries = sorted(children[parent], key=lambda entry: (not entry[2], entry[1].casefold(), entry[1]))
            for index, (path, name, is_dir, size) in enumerate(entries):
                last = index == len(entries) - 1
                joint = self.symbol("└─", "`-") if last else self.symbol("├─", "|-")
                suffix = "/" if is_dir else "  " + self.style(byte_size(size), "muted")
                self.line(f"   {indent}{self.style(joint, 'muted')} {text_value(name)}{suffix}")
                if is_dir:
                    branch(path, indent + ("   " if last else self.symbol("│  ", "|  ")))

        branch("", "")


class ProgressLine:
    def __init__(self, stream):
        self.ui = Terminal(stream)
        self.active = False
        self.frame = 0

    @property
    def live(self):
        return self.ui.live

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.finish()

    def finish(self):
        if self.active:
            self.active = False
            try:
                self.ui.line(flush=True)
            except (OSError, ValueError):
                pass

    def show(self, message, percent=None):
        try:
            if not self.live:
                suffix = f" · {percent}%" if percent is not None else ""
                arrow = self.ui.symbol("›", ">")
                self.ui.line(f" {self.ui.style(arrow, 'title')}  {message}{suffix}", flush=True)
                return
            width = max(1, min(18, self.ui.width // 3))
            if percent is None:
                segment = min(3, width)
                offset = self.frame % (width - segment + 1)
                fill = self.ui.style(self.ui.symbol("━", "=") * segment, "title")
                rest = self.ui.symbol("─", "-")
                bar = rest * offset + fill + rest * (width - offset - segment)
                label = message
                self.frame += 1
            else:
                bar = self.ui.bar(percent, width)
                label = f"{percent:3d}%  {message}"
            label = label[:max(1, self.ui.width - width - 3)]
            print(f"\r\033[2K {bar}  {label}", file=self.ui.stream, end="", flush=True)
            self.active = True
        except (OSError, ValueError):
            # Terminal output can disappear while the drive is still running.
            pass
