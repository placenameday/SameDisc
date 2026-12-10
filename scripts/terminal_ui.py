"""Small, dependency-free presentation helpers for the terminal."""

from collections import defaultdict
from contextlib import contextmanager
import os
import shutil
from unicodedata import category, east_asian_width


TONES = {"title": "1;36", "good": "1;32", "warning": "1;33", "bad": "1;31", "muted": "2", "strong": "1"}
DISC_NAME_COLUMNS = 48


def text_value(value):
    value = str(value)
    return value if value.isprintable() else repr(value)


def _cell_width(char):
    if category(char) in ("Mn", "Me"):
        return 0
    return 2 if east_asian_width(char) in ("F", "W") else 1


def _shorten_disc_name(name, limit, ellipsis):
    label = text_value(name)
    widths = [_cell_width(char) for char in label]
    if sum(widths) <= limit:
        return label

    # Leave the beginning and ending visible, including common extensions and version numbers.
    remaining = limit - 1
    tail_budget = min(14, remaining // 3)
    dot = label.rfind(".")
    if 0 < dot < len(label) - 1:
        extension_width = sum(widths[dot:])
        if extension_width <= min(10, remaining - 2):
            tail_budget = max(tail_budget, extension_width)
    tail = len(label)
    while tail > 0 and widths[tail - 1] <= tail_budget:
        tail -= 1
        tail_budget -= widths[tail]
    while tail < len(label) and widths[tail] == 0:
        tail += 1

    head_budget = remaining - sum(widths[tail:])
    head = 0
    while head < tail and widths[head] <= head_budget:
        head_budget -= widths[head]
        head += 1
    return label[:head] + ellipsis + label[tail:]


def byte_size(size):
    if size >= 1024 ** 3:
        return f"{size / 1024 ** 3:.2f} GiB"
    if size >= 1024 ** 2:
        return f"{size / 1024 ** 2:.1f} MiB"
    if size >= 1024:
        return f"{size / 1024:.1f} KiB"
    return f"{size:,} B"


def elapsed_time(seconds):
    minutes, seconds = divmod(max(0, int(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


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

    def heading(self, title=None):
        self.line()
        brand = self.style(f"{self.symbol('◉', '*')}  SameDisc", "title")
        suffix = f"  /  {self.style(title, 'strong')}" if title else ""
        self.line(f" {brand}{suffix}")

    def section(self, title):
        self.line()
        self.line(" " + self.style(title, "strong"))

    def rows(self, *rows):
        width = max(len(label) for label, _ in rows)
        for label, value in rows:
            self.line(f"   {self.style(label.ljust(width), 'muted')}  {text_value(value)}")

    def _inline(self, fields):
        indent = "   "
        separator = self.symbol(" · ", " / ")
        row, columns = "", len(indent)
        for plain, styled in fields:
            width = sum(map(_cell_width, plain))
            if row and columns + len(separator) + width >= self.width:
                self.line(indent + row)
                row, columns = "", len(indent)
            if row:
                row += self.style(separator, "muted")
                columns += len(separator)
            row += styled
            columns += width
        if row:
            self.line(indent + row)

    def details(self, *parts, emphasize_first=False):
        self._inline([(label, self.style(label, "strong" if emphasize_first and index == 0 else "muted"))
                      for index, label in enumerate(map(text_value, parts))])

    @contextmanager
    def temporary_notice(self, message):
        if not self.live:
            self.line(f"   {message}", flush=True)
            yield
            return
        marker = self.style(self.symbol("…", "."), "title")
        label = self.style(message[:max(0, self.width - 7)], "muted")
        print(f"   {marker}  {label}", file=self.stream, end="", flush=True)
        try:
            yield
        finally:
            try:
                print("\r\033[K", file=self.stream, end="", flush=True)
            except (OSError, ValueError):
                pass

    def status(self, message, tone="good", *, details=()):
        marks = {"good": ("✓", "+"), "warning": ("!", "!"), "bad": ("×", "x")}
        marker = self.symbol(*marks[tone])
        message = text_value(message)
        fields = [(f"{marker} {message}", f"{self.style(marker, tone)} {self.style(message, 'strong')}")]
        fields.extend((label, label) for label in map(text_value, details))
        self._inline(fields)

    def selected_name(self, name):
        marker = self.style(self.symbol("•", "-"), "title")
        self.line(f"   {marker}  {text_value(name)}")

    def bar(self, percent, width=18):
        return self._bar(percent * width // 100, width)

    def _bar(self, filled, width):
        fill = self.symbol("━", "=") * filled
        rest = self.symbol("─", "-") * (width - filled)
        return f"{self.style(fill, 'title')}{self.style(rest, 'muted')}"

    def disc_space(self, *, used, recorded, free, label_width=None):
        prefix = indent = "   "
        if label_width is not None:
            label_width = max(len("Space"), label_width)
            prefix += self.style("Space".ljust(label_width), "muted") + "  "
            indent += " " * (label_width + 2)
        separator = self.symbol(" · ", " / ")
        occupied = f"{byte_size(used)} used" if used is not None else None
        if occupied is None and recorded is not None:
            occupied = f"{byte_size(recorded)} recorded"
        available = "Writable unknown" if free is None else f"{byte_size(free)} writable"
        parts = [occupied, available] if occupied else [available]
        legend = separator.join(parts)

        width = self.width - 1 - len(indent)
        if used is not None and free is not None and used + free > 0:
            bar_width = max(1, min(18, width))
            total = used + free
            filled = (used * bar_width + total // 2) // total
            if used and free and bar_width > 1:
                filled = min(bar_width - 1, max(1, filled))
            bar = self._bar(filled, bar_width)
            if bar_width + 2 + len(legend) <= width:
                self.line(prefix + bar + "  " + legend)
                return
            self.line(prefix + bar)
            prefix = indent
        if len(legend) <= width or len(parts) == 1:
            self.line(prefix + legend)
        else:
            self.line(prefix + parts[0])
            self.line(indent + parts[1])

    def directory(self, listing):
        children = defaultdict(list)
        ellipsis = self.symbol("…", ".")
        widest_row = 28
        for path, is_dir, size in listing:
            parent, _, name = path.rpartition("/")
            children[parent].append((path, name, is_dir, size))
            if not is_dir:
                columns = min(DISC_NAME_COLUMNS, sum(map(_cell_width, text_value(name))))
                widest_row = max(widest_row, 8 + 3 * path.count("/") + columns + len(byte_size(size)))
        right_column = min(68, self.width - 1, widest_row)

        def branch(parent, indent):
            entries = sorted(children[parent], key=lambda entry: (not entry[2], entry[1].casefold(), entry[1]))
            for index, (path, name, is_dir, size) in enumerate(entries):
                last = index == len(entries) - 1
                joint = self.symbol("└─", "`-") if last else self.symbol("├─", "|-")
                size_label = "" if is_dir else byte_size(size)
                suffix_width = 1 if is_dir else 2 + len(size_label)
                edge = self.width - 1 if is_dir else right_column
                limit = max(1, min(DISC_NAME_COLUMNS, edge - len(indent) - 6 - suffix_width))
                label = _shorten_disc_name(name, limit, ellipsis)
                if is_dir:
                    suffix = self.style("/", "muted")
                else:
                    padding = max(2, right_column - len(indent) - 6 - sum(map(_cell_width, label)) - len(size_label))
                    suffix = " " * padding + self.style(size_label, "muted")
                self.line(f"   {indent}{self.style(joint, 'muted')} {label}{suffix}")
                if is_dir:
                    branch(path, indent + ("   " if last else self.symbol("│  ", "|  ")))

        branch("", "")


class ProgressLine:
    def __init__(self, stream):
        self.ui = Terminal(stream)
        self.active = False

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

    def show(self, message, percent=None, *, remaining=None):
        clock = " --:--:--" if remaining is None else f"~{elapsed_time(remaining)}"
        self._render(message, min(99, percent or 0), clock)

    def complete(self):
        self._render("Complete", 100, " 00:00:00")

    def _render(self, message, percent, clock):
        number = f"{percent:3d}%"
        try:
            if not self.live:
                self.ui.line(f" {number}  {message}  {clock}", flush=True)
                return
            columns = max(1, self.ui.width - 1)
            available = columns - len(number) - len(clock) - 4
            if available < 1:
                row = f"{number}  {clock}"[:columns]
            else:
                phase_width = min(16, available)
                phase = message
                if len(phase) > phase_width:
                    phase = phase[:phase_width - 1] + self.ui.symbol("…", ".")
                phase = phase.ljust(phase_width)
                bar_width = min(18, available - phase_width - 2)
                row = f"{number}  {phase}  {clock}"
                if bar_width > 0:
                    row = f"{self.ui.bar(percent, bar_width)}  {row}"
            print(f"\r{row}\033[K", file=self.ui.stream, end="", flush=True)
            self.active = True
        except (OSError, ValueError):
            # Terminal output can disappear while the drive is still running.
            pass
