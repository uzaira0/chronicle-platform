"""Operator screens: the one renderer for every message the self-host command line prints.

Every message is defined once in chronicle_ops.text (title, what to do, why) and rendered here two
ways with the same words:

* Rich, on a colour terminal: the layout the user approved on 9 Dec 2026
  (.work/schema-review-20261208/operator-ui/screens.py in the canonical checkout);
* plain text, when the stream is not a terminal, NO_COLOR is set or TERM=dumb: no escape codes,
  one line per paragraph or step, so a log, a pipe or a test reads exactly the words a terminal shows.

Rich is vendored as an unmodified wheel (vendor/requirements.txt pins its digest). The modules
imported below load no other third-party package (tests/selfhost-py/test_operator_ui.py proves it in
an isolated interpreter); if the wheel is missing or does not match its digest, output is plain.

The bash launcher reaches this module through `python3 -m chronicle_ops.ui MESSAGE_ID key=value ...`.
"""
from __future__ import annotations

import hashlib
import os
import re
import sys
from pathlib import Path
from typing import Dict, Iterable, List, NamedTuple, Optional, Sequence, Tuple, Union

VENDOR = Path(__file__).resolve().parent / "vendor"
RICH_WHEEL = "rich-15.0.0-py3-none-any.whl"

# The three states and their badges, the same on every screen.
STATE = {
    "ok": ("green4", "✔", "ALL GOOD"),
    "action": ("dark_orange", "▲", "ACTION NEEDED"),
    "alarm": ("red", "✖", "ALARM — ACT NOW"),
}
# One meaning per colour, the same on every screen (the user's rule 4).
STYLES = {
    "cmd": "bold bright_cyan on grey15",   # a command to type
    "file": "bold dodger_blue2",           # a file or folder, with its full folder path
    "key": "bold dark_orange",             # a key to press
    "secret": "bold black on gold1",       # a secret the operator must save
    "code": "bold magenta",                # a code to compare by eye, or a setting name
    "warn": "bold red",                    # a warning inside a sentence
    "step": "dodger_blue2",                # a step number
    "b": "bold",
    "dim": "dim",
}
CALM = "Nothing has been lost. The study's data on this computer is not affected."
WIDE = 68  # minimum width for a three-column table
COMMAND_INDENT = 7  # plain text: a command line starts after seven spaces

Step = Union[str, Tuple[str, Optional[str]]]


class Message(NamedTuple):
    """One operator message. Text fields are templates: {name} is filled from the caller's fields,
    and [cmd]…[/], [file]…[/], [key]…[/], [secret]…[/], [code]…[/], [warn]…[/], [b]…[/] mark meaning.

    form: screen (title, badge, body), line (one row of a check list), heading, text, question.
    """
    id: str
    title: str
    state: Optional[str] = None
    form: str = "screen"
    calm: bool = False
    lead: Tuple[str, ...] = ()
    steps: Tuple[Step, ...] = ()
    why: Tuple[Tuple[str, str], ...] = ()
    keys: Tuple[Tuple[str, str], ...] = ()
    notes: Tuple[str, ...] = ()
    steps_title: Optional[str] = None


class OperatorError(ValueError):
    """A refusal the operator can act on. A ValueError, so every existing handler still applies;
    str() is the plain text (title, then the detail), so callers that embed it read the same words."""

    def __init__(self, message_id: str, **fields):
        self.message_id = message_id
        self.fields = fields
        super().__init__(one_line(message_id, **fields))


# ------------------------------------------------------------------------------------- markup
TAG = re.compile(r"\[(/?)(cmd|file|key|secret|code|warn|b|dim|)\]")


def segments(template: str, fields: Dict[str, object]) -> List[Tuple[str, Optional[str]]]:
    """(text, style name) pieces of a template. Tags are parsed before {fields} are filled, so a value
    that contains brackets is shown as written and never read as a tag."""
    out: List[Tuple[str, Optional[str]]] = []
    stack: List[str] = []
    position = 0
    for match in TAG.finditer(template):
        if match.start() > position:
            out.append((fill(template[position:match.start()], fields), stack[-1] if stack else None))
        closing, name = match.groups()
        if closing:
            if stack:
                stack.pop()
        elif name:
            stack.append(name)
        position = match.end()
    if position < len(template):
        out.append((fill(template[position:], fields), stack[-1] if stack else None))
    return [(text, style) for text, style in out if text]


class _Fields(dict):
    def __missing__(self, key):
        return "{" + key + "}"


def fill(text: str, fields: Dict[str, object]) -> str:
    return text.format_map(_Fields({key: "" if value is None else value for key, value in fields.items()}))


def plain(template: str, fields: Dict[str, object]) -> str:
    return "".join(text for text, _ in segments(template, fields))


def command_line(template: str, fields: Dict[str, object]) -> str:
    text = plain(template, fields)
    if not text.startswith("chronicle "):
        return text
    launcher = fields.get("launcher")
    state = os.environ.get("CHRONICLE_OPS_STATE")
    if launcher is None and state:
        from .path_command import operator_launcher
        launcher = operator_launcher(Path(state), Path.cwd())
    return re.sub(r"^chronicle ", lambda _: str(launcher or "chronicle") + " ", text, flags=re.MULTILINE)


def is_command_paragraph(template: str) -> bool:
    return template.startswith("[cmd]") and template.endswith("[/]") and template.count("[cmd]") == 1


# ------------------------------------------------------------------------------------ catalog
def message(message_id: str) -> Message:
    from .text import MESSAGES
    try:
        return MESSAGES[message_id]
    except KeyError:
        raise KeyError(f"no operator message named {message_id!r}") from None


def is_message(message_id) -> bool:
    from .text import MESSAGES
    return isinstance(message_id, str) and message_id in MESSAGES


def one_line(message_id: str, **fields) -> str:
    """Title and detail on one line, for exceptions and log lines."""
    try:
        text = plain(message(message_id).title, fields)
    except KeyError:
        text = message_id
    detail = fields.get("detail")
    return f"{text} ({detail})" if detail else text


def placeholders(msg: Message) -> List[str]:
    """Every {name} the message's text uses, in order of first use."""
    import string
    texts = [msg.title, *msg.lead, *msg.notes, *(text for text, _ in msg.why), *(head for _, head in msg.why),
             *(text for _, text in msg.keys)]
    for text, command in _steps(msg.steps):
        texts += [text, command or ""]
    names: List[str] = []
    for text in texts:
        for _, name, _, _ in string.Formatter().parse(text):
            if name and name not in names:
                names.append(name)
    return names


# ---------------------------------------------------------------------------- output decision
def wants_plain(stream) -> bool:
    """Plain text unless the stream is a terminal that accepts colour (no-color.org: NO_COLOR set to
    any non-empty value; TERM=dumb)."""
    if os.environ.get("NO_COLOR", "") != "" or os.environ.get("TERM", "") == "dumb":
        return True
    return not _is_terminal(stream)


def _is_terminal(stream):
    try:
        return stream.isatty()
    except (AttributeError, ValueError, OSError):
        return False


_RICH = None


def load_rich():
    """The vendored Rich package, or None when the wheel is absent or differs from its pin."""
    global _RICH
    if _RICH is not None:
        return _RICH or None
    _RICH = False
    wheel = VENDOR / RICH_WHEEL
    try:
        pins = (VENDOR / "requirements.txt").read_text("ascii")
        pin = re.search(r"^rich==15\.0\.0 --hash=sha256:([0-9a-f]{64})$", pins, re.M)
        if not pin or not wheel.is_file() or hashlib.sha256(wheel.read_bytes()).hexdigest() != pin.group(1):
            return None
        if str(wheel) not in sys.path:
            sys.path.insert(0, str(wheel))
        import rich  # noqa: F401
        _RICH = True
        return True
    except (OSError, ImportError):
        return None


# ------------------------------------------------------------------------------- plain render
def render_plain(msg: Message, fields: Dict[str, object]) -> str:
    """The message as plain text. This is also the format tests/selfhost-py check with the operator
    text checker: badge line, title, paragraphs, "What to do now:", "  1. " steps, commands on their own
    line after seven spaces, "Why this matters:" with "  - Heading: text" bullets."""
    detail = fields.get("detail")
    p = lambda template: plain(template, fields)  # noqa: E731
    lines: List[str] = []
    if msg.form == "line":
        symbol = STATE[msg.state][1] if msg.state else "•"
        lines.append(f"  {symbol} {p(msg.title)}")
        for paragraph in msg.lead:
            lines.append("    " + p(paragraph))
        for number, (text, command) in enumerate(_steps(msg.steps), 1):
            prefix = f"    {number}. " if len(msg.steps) > 1 else "    "
            lines.append(prefix + p(text) if text else "")
            if command:
                lines.extend(" " * COMMAND_INDENT + line for line in command_line(command, fields).splitlines())
        for note in msg.notes:
            lines.append("    " + p(note))
        if detail:
            # detail_label: a check list whose technical line a script reads keeps that line's own label
            # (verify's "FAIL", read by chronicle_ops.verify.failed_checks).
            lines.append(f"    {fields.get('detail_label') or 'Details:'} {detail}")
        return "\n".join(line for line in lines if line != "") + "\n"
    if msg.form == "heading":
        return "\n" + p(msg.title) + "\n"
    if msg.form == "text":
        body = [p(msg.title)] if msg.title else []
        body += [command_line(paragraph, fields) if is_command_paragraph(paragraph) else p(paragraph)
                 for paragraph in msg.lead]
        out = "\n\n".join(body)
        for note in msg.notes:
            out += "\n" + p(note)
        if detail:
            out += f"\nDetails: {detail}"
        return out + "\n"
    if msg.state:
        _, symbol, label = STATE[msg.state]
        lines.append(f"{symbol}  {label}")
    lines.append(p(msg.title))
    if msg.calm:
        lines.append(CALM)  # directly under the title (the user's rule 14)
    for paragraph in msg.lead:
        lines += ["", p(paragraph)]
    previous = None
    for item_id, item_fields in _list_items(fields):
        item = item_id if isinstance(item_id, Message) else message(item_id)
        if previous is None or _apart(previous, item):
            lines.append("")
        lines += render_plain(item, item_fields).rstrip("\n").split("\n")
        previous = item
    if msg.steps:
        lines += ["", (msg.steps_title or _steps_title(msg)) + ":"]
        for number, (text, command) in enumerate(_steps(msg.steps), 1):
            if number > 1:
                lines.append("")
            lines.append(f"  {number}. {p(text)}")
            if command:
                lines.extend(" " * COMMAND_INDENT + line for line in command_line(command, fields).splitlines())
    if msg.keys:
        lines.append("")
        for index, (key, text) in enumerate(msg.keys):
            if index:
                lines.append("")
            lines.append(f"  [{key}] {p(text)}")
    if msg.why:
        lines += ["", "Why this matters:"]
        for head, text in msg.why:
            lines.append(f"  - {p(head)}: {p(text)}")
    for note in msg.notes:
        lines += ["", p(note)]
    if detail:
        lines += ["", f"Details: {detail}"]
    return "\n".join(lines) + "\n"


def _steps(steps: Sequence[Step]) -> Iterable[Tuple[str, Optional[str]]]:
    for step in steps:
        yield (step, None) if isinstance(step, str) else (step[0], step[1])


def _steps_title(msg: Message) -> str:
    return "What to do now" if msg.state in ("action", "alarm") else "Next"


def _list_items(fields: Dict[str, object]) -> Sequence[Tuple[str, Dict[str, object]]]:
    """A screen's check rows: fields["list_items"] is a list of (message id or Message, fields), shown
    as line rows after the screen's opening paragraphs (chronicle doctor's list of checks)."""
    return fields.get("list_items") or ()  # type: ignore[return-value]


def _apart(previous: Message, item: Message) -> bool:
    """A blank line between two rows unless both are short ✔ rows of one list."""
    short = lambda m: m.form == "line" and m.state == "ok" and not (m.lead or m.steps or m.notes)  # noqa: E731
    return not (short(previous) and short(item)) and item.form != "heading"


# -------------------------------------------------------------------------------- rich render
def _text(template: str, fields: Dict[str, object], base: str = ""):
    from rich.text import Text
    # Keep full paths and URLs when this text is rendered in a table cell.
    text = Text(style=base, overflow="fold")
    for piece, style in segments(template, fields):
        text.append(piece, STYLES.get(style, "") if style else None)
    return text


def badge(state: str):
    from rich.text import Text
    color, symbol, label = STATE[state]
    ink = "bright_white" if state in ("alarm", "ok") else "black"  # dark red and green need light text
    style = f"bold {ink} on {color}"
    # The symbol is its own segment so a renderer that draws it wider cannot shift the words.
    return Text.assemble((f" {symbol}", style + " not dim"), (f"  {label} ", style))


def _header(title, state):
    from rich.table import Table
    header = Table.grid(expand=True, padding=(0, 2))
    header.add_column(ratio=1)
    header.add_column(no_wrap=True)  # left-justified: right-justify strips the badge's end padding
    header.add_row(title, badge(state) if state else "")
    return header


def _command(console, command: str, fields, indent: int):
    """A command on its own line, never wrapped by the renderer: the terminal folds a long line
    itself, and a mouse selection then copies one command, not pieces of one."""
    from rich.text import Text
    for text in command_line(command, fields).splitlines():
        line = Text(" " * indent)
        line.append(text, STYLES["cmd"])
        console.print(line, soft_wrap=True, crop=False, overflow="ignore", no_wrap=True)


def _step_rows(console, steps, fields, indent: int = 0):
    from rich.padding import Padding
    from rich.table import Table
    from rich.text import Text
    items = list(_steps(steps))
    number_width = len(f"{len(items)}.")
    for number, (text, command) in enumerate(items, 1):
        if number > 1:
            console.print()
        grid = Table.grid(padding=(0, 1))
        grid.add_column(no_wrap=True, justify="right", width=number_width)
        grid.add_column(ratio=1)
        grid.add_row(Text(f"{number}.", style=STYLES["step"]), _text(text, fields))
        console.print(Padding(grid, (0, 0, 0, indent)) if indent else grid)
        if command:
            _command(console, command, fields, indent + number_width + 1 + 2)


def _why(points, state, fields):
    from rich import box
    from rich.padding import Padding
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text
    from rich.console import Group
    color = "red" if state in ("alarm", "action") else "dark_orange"
    grid = Table.grid(padding=(0, 1))
    grid.add_column(no_wrap=True, style=f"bold {color}")
    grid.add_column(ratio=1)
    for index, (head, text) in enumerate(points):
        body = Group(_text(head, fields, "bold"), _text(text, fields))
        grid.add_row("•", Padding(body, (0, 0, 0 if index == len(points) - 1 else 1, 0)))
    return Panel(grid, title=Text("Why this matters", style="bold"), title_align="left",
                 border_style=color, box=box.HORIZONTALS, padding=(0, 0))


def _keys(console, keys, fields, indent: int = 0):
    from rich.padding import Padding
    from rich.table import Table
    from rich.text import Text
    grid = Table.grid(padding=(0, 2))
    grid.add_column(no_wrap=True)
    grid.add_column(ratio=1)
    for index, (key, text) in enumerate(keys):
        if index:
            grid.add_row("", "")
        grid.add_row(Text(f"[{key}]", style=STYLES["key"]), _text(text, fields))
    console.print(Padding(grid, (0, 0, 0, indent)) if indent else grid)


def render_rich(console, msg: Message, fields: Dict[str, object]) -> None:
    from rich.padding import Padding
    from rich.rule import Rule
    from rich.text import Text
    detail = fields.get("detail")
    if msg.form == "heading":
        console.print()
        console.print(_text(msg.title, fields, "bold"))
        return
    if msg.form == "text":
        for index, paragraph in enumerate(((msg.title,) if msg.title else ()) + msg.lead):
            if index:
                console.print()
            if is_command_paragraph(paragraph):
                _command(console, paragraph, fields, 0)
            else:
                console.print(_text(paragraph, fields))
        for note in msg.notes:
            console.print(_text(note, fields, "dim"))
        if detail:
            console.print(Text(f"Details: {detail}", style="dim"))
        return
    if msg.form == "line":
        color, symbol = (STATE[msg.state][0], STATE[msg.state][1]) if msg.state else ("", "•")
        from rich.table import Table
        grid = Table.grid(padding=(0, 1))
        grid.add_column(no_wrap=True, width=1, style=f"bold {color}")
        grid.add_column(ratio=1)
        grid.add_row(symbol, _text(msg.title, fields))
        console.print(Padding(grid, (0, 0, 0, 2)))
        for paragraph in msg.lead:
            console.print(Padding(_text(paragraph, fields), (0, 0, 0, 4)))
        if msg.steps:
            if len(msg.steps) > 1:
                _step_rows(console, msg.steps, fields, indent=4)
            else:
                text, command = next(iter(_steps(msg.steps)))
                if text:
                    console.print(Padding(_text(text, fields), (0, 0, 0, 4)))
                if command:
                    _command(console, command, fields, COMMAND_INDENT)
        for note in msg.notes:
            console.print(Padding(_text(note, fields, "dim"), (0, 0, 0, 4)))
        if detail:
            label = fields.get("detail_label") or "Details:"
            console.print(Padding(Text(f"{label} {detail}", style="dim"), (0, 0, 0, 4)))
        return
    color = STATE[msg.state][0] if msg.state else "grey50"
    framed = msg.form == "screen"
    if framed:
        console.print(Rule(style=color))
        console.print()
    title = _text(msg.title, fields, "bold")
    if framed and msg.state and console.width < 60:
        console.print(badge(msg.state))
        console.print(title)
    else:
        console.print(_header(title, msg.state if framed else None))
    if framed:
        console.print(Rule(style=color))
    if msg.calm:
        console.print()
        console.print(Text(CALM, style="bold"))
    for paragraph in msg.lead:
        console.print()
        console.print(_text(paragraph, fields))
    previous = None
    for item_id, item_fields in _list_items(fields):
        item = item_id if isinstance(item_id, Message) else message(item_id)
        if previous is None or _apart(previous, item):
            console.print()
        render_rich(console, item, item_fields)
        previous = item
    if msg.steps:
        console.print()
        console.print(Text(msg.steps_title or _steps_title(msg), style="bold underline"))
        _step_rows(console, msg.steps, fields)
    if msg.keys:
        console.print()
        _keys(console, msg.keys, fields)
    if msg.why:
        console.print()
        console.print(_why(msg.why, msg.state, fields))
    for note in msg.notes:
        console.print()
        console.print(_text(note, fields, "dim"))
    if detail:
        console.print()
        console.print(Text(f"Details: {detail}", style="dim"))
    if framed:
        console.print()
        console.print(Rule(style=color))


def console_for(stream, width: Optional[int] = None, record: bool = False):
    from rich.console import Console
    plain_terminal = not record and width is None and wants_plain(stream)
    # Rich uses its 80×25 dumb-terminal fallback unless both dimensions are explicit.
    return Console(file=stream, width=width, height=25 if width is not None else None,
                   force_terminal=True if record or width else None,
                   color_system=None if plain_terminal else ("truecolor" if record else "auto"),
                   no_color=False if record else None,
                   record=record, highlight=False, emoji=False, markup=False, soft_wrap=False)


# ------------------------------------------------------------------------------------ public
def render(message_id: str, stream=None, **fields) -> None:
    """Show one message on stream (stdout by default)."""
    stream = sys.stdout if stream is None else stream
    msg = message(message_id)
    if wants_plain(stream) or not load_rich():
        stream.write(render_plain(msg, fields))
        stream.flush()
        return
    render_rich(console_for(stream), msg, fields)
    stream.flush()


def show(message_id: str, **fields) -> None:
    render(message_id, sys.stdout, **fields)


def ask(message_id: str, **fields) -> str:
    """Render the whole question before reading, including when stdin closes."""
    show(message_id, **fields)
    return input("> ").strip()


def tell(message_id: str, **fields) -> None:
    """A message on stderr: warnings, refusals and notes, so stdout keeps what a script reads."""
    render(message_id, sys.stderr, **fields)


def report_error(error: BaseException, stream=None) -> None:
    """The screen for an error that ends a command: its own message for an OperatorError, otherwise
    the general explanation with the error's text as the detail line."""
    stream = sys.stderr if stream is None else stream
    if isinstance(error, OperatorError):
        render(error.message_id, stream, **error.fields)
    else:
        render("general.stopped", stream, detail=str(error) or type(error).__name__)


def table(columns: Sequence[str], rows: Sequence[Sequence[str]], stream=None, styles: Optional[Dict[str, str]] = None):
    """Keep pipes line-oriented and fit terminal tables to the available width.
    styles maps a cell value (for example "✔ healthy") to a style name or Rich style."""
    stream = sys.stdout if stream is None else stream
    styles = styles or {}
    if not _is_terminal(stream) or not load_rich():
        widths = [max(len(str(c)) for c in column) for column in zip(columns, *rows)] if rows else [len(c) for c in columns]
        for row in [columns, *rows]:
            stream.write("  " + "  ".join(str(cell).ljust(width) for cell, width in zip(row, widths)).rstrip() + "\n")
        stream.flush()
        return
    console_for(stream).print(Responsive(columns, rows, styles))
    stream.flush()


class Responsive:
    """Stack rows when the columns would squeeze paths and disk warnings into fragments."""

    def __init__(self, columns, rows, styles=None):
        self.columns, self.rows, self.styles = list(columns), [list(r) for r in rows], styles or {}

    def _style(self, value):
        style = self.styles.get(value, "")
        return STYLES.get(style, style)

    def __rich_console__(self, console, options):
        from rich import box
        from rich.padding import Padding
        from rich.table import Table
        from rich.text import Text
        if options.max_width >= WIDE + 20 * max(0, len(self.columns) - 3):
            t = Table(box=box.SIMPLE_HEAD, expand=True, show_edge=False, pad_edge=False)
            for index, column in enumerate(self.columns):
                t.add_column(column, style="bold" if index == 0 else None, overflow="fold")
            for row in self.rows:
                t.add_row(*[Text(str(cell), style=self._style(cell)) for cell in row])
            yield t
            return
        for index, row in enumerate(self.rows):
            yield Text(str(row[0]), style="bold")
            g = Table.grid(padding=(0, 2))
            g.add_column(style="dim", no_wrap=True)
            g.add_column(ratio=1, overflow="fold")
            for label, cell in zip(self.columns[1:], row[1:]):
                g.add_row(label, Text(str(cell), style=self._style(cell)))
            yield Padding(g, (0, 0, 0 if index == len(self.rows) - 1 else 1, 2))


def export(message_id: str, width: int, theme: str = "dark", **fields) -> Tuple[str, str]:
    """(ANSI text, HTML) of a message at a fixed width, for snapshots and screenshots."""
    import io
    if not load_rich():
        raise RuntimeError("the vendored Rich wheel is missing or does not match its pin")
    from rich.terminal_theme import DEFAULT_TERMINAL_THEME, MONOKAI
    buffer = io.StringIO()
    console = console_for(buffer, width=width, record=True)
    render_rich(console, message(message_id), fields)
    html = console.export_html(theme=MONOKAI if theme == "dark" else DEFAULT_TERMINAL_THEME, clear=False,
                               inline_styles=True)
    return buffer.getvalue(), html


# ------------------------------------------------------------------------------------ bash use
def main(argv: Optional[Sequence[str]] = None) -> int:
    """python3 -m chronicle_ops.ui [--err] [--exit N] MESSAGE_ID [name=value ...]
    python3 -m chronicle_ops.ui [--err] --table COLUMN ...   (tab-separated rows on stdin)

    Shows one message and exits with N (0 by default). An unknown MESSAGE_ID is shown as the general
    explanation with the given text as its detail, so a launcher can never print nothing."""
    args = list(sys.argv[1:] if argv is None else argv)
    stream, status = sys.stdout, 0
    while args and args[0].startswith("--") and args[0] != "--table":
        option = args.pop(0)
        if option == "--err":
            stream = sys.stderr
        elif option == "--exit" and args:
            status = int(args.pop(0))
        elif option == "--":
            break
    if not args:
        return 2
    if args[0] == "--table":
        rows = [line.rstrip("\n").split("\t") for line in sys.stdin if line.strip()]
        table(args[1:], sorted(rows), stream)
        return status
    message_id, fields = args[0], {}
    for argument in args[1:]:
        name, _, value = argument.partition("=")
        fields[name] = value
    try:
        render(message_id, stream, **fields)
    except KeyError:
        render("general.stopped", stream, detail=" ".join([message_id, *args[1:]]))
    return status


if __name__ == "__main__":
    sys.exit(main())
