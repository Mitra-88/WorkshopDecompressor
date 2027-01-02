import logging
import platform
import shlex
import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from textwrap import fill

from rich import box
from rich.console import Console, Group
from rich.logging import RichHandler
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    DownloadColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TaskProgressColumn,
    TextColumn,
    TimeElapsedColumn,
    TransferSpeedColumn,
)
from rich.prompt import Prompt
from rich.table import Table
from rich.text import Text
from rich.theme import Theme

from .utils import env_flag

THEME = Theme(
    {
        "app.title": "bold cyan",
        "app.border": "cyan",
        "section.title": "bold cyan",
        "panel.title": "bold cyan",
        "panel.success": "bold green",
        "panel.warning": "bold yellow",
        "panel.error": "bold red",
        "panel.muted": "bold grey58",
        "muted": "grey58",
        "success": "green",
        "warning": "yellow",
        "error": "red",
        "info": "cyan",
        "prompt": "bold yellow",
        "table.header": "bold cyan",
        "table.label": "cyan",
        "menu.key": "bold cyan",
        "menu.label": "bold",
        "menu.description": "grey58",
        "ok": "bold green",
        "missing": "bold red",
        "progress.bin": "magenta",
        "progress.gma": "green",
        "progress.archive": "cyan",
        "log.time": "grey58",
        "log.info": "cyan",
        "log.warning": "yellow",
        "log.error": "bold red",
        "log.debug": "grey58",
    }
)

console = Console(theme=THEME, emoji=False, highlight=False)

_PROGRESS_STYLES = {
    "bin": "progress.bin",
    "gma": "progress.gma",
    "archive": "progress.archive",
}

_LOG_STYLES = {
    "DEBUG": "log.debug",
    "INFO": "log.info",
    "WARNING": "log.warning",
    "ERROR": "log.error",
    "CRITICAL": "log.error",
}


def _unicode_output():
    encoding = (console.encoding or "utf-8").replace("-", "").replace("_", "").lower()
    return encoding.startswith("utf8")


def _glyph(unicode_text, ascii_text):
    return unicode_text if _unicode_output() else ascii_text


def _box():
    return box.ROUNDED if _unicode_output() else box.ASCII


def _table_box():
    return box.SIMPLE_HEAD if _unicode_output() else box.ASCII


class CleanRichHandler(RichHandler):
    def emit(self, record):
        try:
            timestamp = datetime.fromtimestamp(record.created).strftime("%H:%M:%S")
            level_style = _LOG_STYLES.get(record.levelname, "log.info")

            line = Text()
            line.append(f"{timestamp}  ", style="log.time")
            line.append(f"{record.levelname:<8}", style=level_style)
            line.append("  ")
            line.append(record.getMessage())

            self.console.print(line)
        except Exception:  # noqa: BLE001
            self.handleError(record)


DIAGNOSTICS_ENV = "WORKSHOP_DECOMPRESSOR_DIAGNOSTICS"


def configure_logging():
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(CleanRichHandler(console=console, markup=False, show_path=False))
    root.setLevel(logging.DEBUG if env_flag(DIAGNOSTICS_ENV) else logging.INFO)
    return logging.getLogger("workshop")


def set_cli_title(title):
    system = platform.system()

    if system == "Windows":
        import ctypes

        ctypes.windll.kernel32.SetConsoleTitleW(title)
    elif sys.stdout is not None and sys.stdout.isatty():
        sys.stdout.write(f"\033]0;{title}\007")
        sys.stdout.flush()


def render_spacer():
    console.print()


def render_message(message, style=None):
    console.print(Text(message, style=style))


def render_rule(title):
    console.rule(
        Text(title.upper(), style="section.title"),
        characters=_glyph("─", "-"),
        style="app.border",
        align="left",
    )


def _panel_title(text, style="panel.title"):
    return Text(text, style=style)


def _panel(
    renderable,
    title=None,
    *,
    border_style="app.border",
    title_style="panel.title",
    subtitle=None,
    padding=(1, 2),
):
    return Panel(
        renderable,
        title=_panel_title(title, style=title_style) if title else None,
        title_align="left",
        subtitle=Text(subtitle, style="muted") if subtitle else None,
        subtitle_align="left",
        border_style=border_style,
        box=_box(),
        expand=False,
        padding=padding,
    )


def _key_value_table(rows):
    table = Table(show_header=False, box=None, padding=(0, 1), pad_edge=False)
    table.add_column(style="table.label", no_wrap=True)
    table.add_column(overflow="fold", max_width=50)

    for label, value in rows:
        table.add_row(
            Text(str(label), style="table.label"),
            Text(str(value)),
        )

    return table


def _summary_panel(title, rows, failures, warnings):
    if failures:
        border_style = "error"
        title_style = "panel.error"
        panel_title = "COMPLETED WITH FAILURES"
    elif warnings:
        border_style = "warning"
        title_style = "panel.warning"
        panel_title = "COMPLETED WITH WARNINGS"
    else:
        border_style = "success"
        title_style = "panel.success"
        panel_title = title

    table = _key_value_table(rows)
    table.add_row(
        Text("Warnings", style="table.label"),
        Text(str(len(warnings)), style="warning" if warnings else "muted"),
    )
    table.add_row(
        Text("Failures", style="table.label"),
        Text(str(len(failures)), style="error" if failures else "muted"),
    )

    sections = [table]
    if warnings or failures:
        sections.append(Text())
        details = Table(show_header=False, box=None, padding=(0, 1), pad_edge=False)
        details.add_column(overflow="fold", max_width=32)
        details.add_column(overflow="fold", max_width=60)

        for item in warnings:
            label = Text()
            label.append(f"{_glyph('!', '!')} Warning  ", style="warning")
            label.append(item["file"].name, style="bold")
            details.add_row(label, Text(item.get("message") or "Unknown cause."))

        for item in failures:
            label = Text()
            label.append(f"{_glyph('✗', 'X')} Failed  ", style="error")
            label.append(item["file"].name, style="bold")
            details.add_row(
                label,
                Text(item.get("message") or item.get("error") or "Unknown cause."),
            )

        sections.append(details)

    if any(isinstance(item, dict) and item.get("quarantined") for item in failures):
        sections.append(Text())
        note = Text()
        note.append("Failed-Extracts  ", style="table.label")
        note.append(
            fill(
                "Failed files and partial output were moved to 'Failed-Extracts' "
                "beside each source. The log there records the reason and time.",
                width=54,
                subsequent_indent=" " * 17,
            ),
            style="muted",
        )
        sections.append(note)

    content = sections[0] if len(sections) == 1 else Group(*sections)
    console.print(
        _panel(
            content,
            title=panel_title,
            border_style=border_style,
            title_style=title_style,
        )
    )


def render_banner(app_version):
    text = Text()
    text.append("Workshop Decompressor", style="app.title")
    text.append("  ")
    text.append(app_version, style="muted")
    text.append("\nGarry's Mod addon and archive extractor", style="muted")

    console.print(_panel(text))


def render_update_notice(tag, url):
    text = Text()
    text.append(f"{_glyph('↑', '!')} ", style="warning")
    text.append("Update available: ", style="warning")
    text.append(tag, style="ok")
    text.append("  ")
    text.append(url, style=f"link {url}")

    console.print(text)


def render_build_info(info):
    console.print(
        _panel(
            _key_value_table(info.items()),
            title="BUILD INFORMATION",
        )
    )


def _render_item_panel(items, title, subtitle=None):
    table = Table(show_header=False, box=None, padding=(0, 1), pad_edge=False)
    table.add_column(no_wrap=True)
    table.add_column(no_wrap=True)
    table.add_column(overflow="fold")

    for choice, label, description in items:
        table.add_row(
            Text(f"[{choice}]", style="menu.key"),
            Text(label, style="menu.label"),
            Text(description, style="menu.description"),
        )

    console.print(_panel(table, title=title, subtitle=subtitle))


def render_menu(items):
    hint = f"Type a number ({items[0][0]}-{items[-1][0]}) and press Enter"
    _render_item_panel(items, "MAIN MENU", hint)


def render_help():
    getting_started = Text(
        fill(
            "Place this program in your addon folder (for example, "
            "steamapps/workshop/content/4000). It scans the current folder and its "
            "subfolders automatically.",
            width=64,
        )
    )

    menu_table = Table(
        show_header=True,
        box=None,
        header_style="table.header",
        padding=(0, 1),
        pad_edge=False,
    )
    menu_table.add_column("Key", no_wrap=True)
    menu_table.add_column("Option", no_wrap=True)
    menu_table.add_column("What it does", max_width=48, overflow="fold")

    menu_rows = (
        (
            "[1]",
            "Extract Addons",
            (
                "Unpack .bin and .gma files into Extracted-Addons. Originals move "
                "to Leftover; failures and partial output move to Failed-Extracts "
                "with a log."
            ),
        ),
        (
            "[2]",
            "Extract Archives",
            (
                "Unpack .zip, .rar, and .7z archives into a folder named after "
                "each archive, with the same Leftover and Failed-Extracts handling."
            ),
        ),
        ("[3]", "Help", "Show this guide."),
        (
            "[4]",
            "Build Info",
            "Show version, build date, system, and tool details for bug reports.",
        ),
        (
            "[5]",
            "Strict Mode",
            (
                "Treat warnings as failures for this session, rejecting cut-off "
                "archives and checksum mismatches. Off by default."
            ),
        ),
        ("[6]", "Exit", "Close the program."),
    )
    for key, option, description in menu_rows:
        menu_table.add_row(
            Text(key, style="menu.key"),
            Text(option, style="menu.label"),
            Text(description),
        )

    sections = [
        Text("Getting started", style="section.title"),
        getting_started,
        Text(),
        Text("Menu options", style="section.title"),
        menu_table,
        Text(),
        Text("Tips", style="section.title"),
    ]

    tips = (
        "Close any program using these files before extracting.",
        "If a required tool is missing, the program offers to download it or asks for its path.",
        "Drag and drop a file into this window to enter its path.",
        "An extraction with a warning is complete but needs a look; the summary explains what happened.",
        "Empty directories are cleaned up automatically after extraction.",
    )
    bullet = _glyph("•", "-")
    for tip in tips:
        line = Text()
        line.append(f"{bullet} ", style="info")
        line.append(fill(tip, width=64, subsequent_indent="  "))
        sections.append(line)

    console.print(_panel(Group(*sections), title="HELP GUIDE"))


def prompt_choice(choices):
    first, last = choices[0], choices[-1]
    return Prompt.ask(
        Text(f"Select an option ({first}-{last})", style="prompt"),
        choices=list(choices),
        show_choices=False,
    )


def pause():
    console.print(Text("Press Enter to return to the menu...", style="muted"))
    input()


def confirm_continue(title, lines, cancel_message="Operation cancelled."):
    body = Text("\n".join(lines))
    console.print(
        _panel(
            body,
            title=title.upper(),
            border_style="warning",
            title_style="panel.warning",
        )
    )

    response = Prompt.ask(
        Text("Continue?", style="prompt"),
        choices=["y", "n"],
        default="n",
        case_sensitive=False,
    ).lower()

    if response == "y":
        return True

    render_message(cancel_message, "muted")
    return False


def render_tool_status(rows):
    table = Table(
        box=_table_box(),
        show_header=True,
        header_style="table.header",
        show_edge=False,
        pad_edge=False,
        padding=(0, 2),
    )
    table.add_column("Tool", style="table.label", no_wrap=True)
    table.add_column("Status", no_wrap=True)
    table.add_column("Expected Location", overflow="fold")

    for row in rows:
        if row.get("found"):
            status = Text(f"{_glyph('✓', 'OK')} Found", style="ok")
        else:
            status = Text(f"{_glyph('✗', 'X')} Missing", style="missing")

        table.add_row(
            Text(str(row.get("name")), style="table.label"),
            status,
            Text(str(row.get("path"))),
        )

    console.print(table)


def render_missing_tools_panel(missing):
    text = Text()
    text.append("The following tools were not found: ", style="warning")
    text.append(", ".join(missing), style="error")
    text.append("\n\nYou can either:\n")
    text.append("  1. Put the missing files in the expected folder shown above.\n")
    text.append(
        "  2. Download them when prompted, or provide their absolute paths.\n\n"
    )
    text.append(
        "Tip: Drag and drop a file into this window to enter its path.",
        style="muted",
    )

    console.print(
        _panel(
            text,
            title="TOOLS MISSING",
            border_style="error",
            title_style="panel.error",
        )
    )


def render_cpu_requirement_panel(reasons):
    text = Text()
    text.append("These tools were found, but this CPU cannot run them.\n\n")
    text.append(
        "The bundled builds are made for x86-64-v3 CPUs, which need AVX2. That means "
        "roughly an Intel CPU from 2013 or an AMD CPU from 2015 and newer.\n\n",
        style="muted",
    )

    bullet = _glyph("•", "-")
    for name, reason in reasons.items():
        line = Text()
        line.append(f"{bullet} ", style="info")
        line.append(f"{name}: ", style="table.label")
        line.append(reason)
        text.append_text(line)
        text.append("\n")

    text.append("\nNothing can be extracted while a tool cannot run.\n")
    text.append(
        "In the next step you can point the tool at your own builds, as long as "
        "they run on this CPU.\n"
    )
    text.append("If you have nothing to point at, press Ctrl+C to stop.", style="muted")

    console.print(
        _panel(
            text,
            title="CPU REQUIREMENT",
            border_style="warning",
            title_style="panel.warning",
        )
    )


def render_tool_failure_panel(reasons):
    text = Text()
    text.append("These tools were found, but they could not start.\n\n")

    bullet = _glyph("•", "-")
    for name, reason in reasons.items():
        line = Text()
        line.append(f"{bullet} ", style="info")
        line.append(f"{name}: ", style="table.label")
        line.append(reason)
        text.append_text(line)
        text.append("\n")

    text.append(
        "\nCheck that each file is a working executable and that it is not blocked "
        "or still being scanned.\n"
    )
    text.append(
        "In the next step you can point the tool at another build.", style="muted"
    )
    console.print(
        _panel(
            text,
            title="TOOL STARTUP FAILED",
            border_style="warning",
            title_style="panel.warning",
        )
    )


def render_directory_status(bin_dir):
    display = bin_dir.as_posix()

    if not bin_dir.exists():
        render_message(f"The expected folder '{display}/' does not exist.", "muted")
        return

    if not bin_dir.is_dir():
        render_message(f"'{display}' exists but is not a folder.", "muted")
        return

    try:
        files = sorted(entry.name for entry in bin_dir.iterdir() if entry.is_file())
    except PermissionError:
        render_message(f"Could not read '{display}/' (permission denied).", "muted")
        return

    if files:
        render_message(f"Files currently in '{display}/': {', '.join(files)}", "muted")
    else:
        render_message(f"The folder '{display}/' is currently empty.", "muted")


def _clean_prompt_path(raw_path):
    raw = raw_path.strip()
    if platform.system() != "Windows":
        try:
            parsed = shlex.split(raw)
        except ValueError:
            parsed = []
        if len(parsed) == 1:
            raw = parsed[0]
        else:
            raw = raw.strip('"').strip("'")
    else:
        raw = raw.strip('"').strip("'")
    return raw.strip()


def _invalid_path_message(clean_path):
    if not clean_path:
        return "Path cannot be empty."

    path_obj = Path(clean_path)
    if not path_obj.is_absolute():
        return "Path must be absolute. Enter the full path to the executable."

    if not path_obj.exists():
        return f"Nothing exists at '{clean_path}'. Check for typos and try again."

    if path_obj.is_dir():
        return "That path is a folder, not a file. Point to the executable file."

    if not path_obj.is_file():
        return "That path is not a valid file. Please try again."

    return None


def prompt_absolute_paths(missing_names, validator=None):
    while True:
        answers = {}

        for name in missing_names:
            while True:
                header = Text()
                header.append("Missing tool: ", style="muted")
                header.append(name, style="info")
                console.print(header)

                raw_path = Prompt.ask(Text("Enter absolute path", style="prompt"))
                clean_path = _clean_prompt_path(raw_path)
                error = _invalid_path_message(clean_path)
                if error is None and validator is not None:
                    error = validator(name, clean_path)

                if error:
                    render_message(error, "error")
                    continue

                answers[name] = clean_path
                render_message("File verified.", "success")
                break

        console.print(Text("Please confirm the provided paths:", style="info"))
        confirm_table = Table(
            show_header=False, box=None, padding=(0, 1), pad_edge=False
        )
        confirm_table.add_column(style="table.label", no_wrap=True)
        confirm_table.add_column(overflow="fold", max_width=64)
        for name, path in answers.items():
            confirm_table.add_row(Text(name, style="table.label"), Text(path))
        console.print(confirm_table)

        response = Prompt.ask(
            Text("Are these correct?", style="prompt"),
            choices=["y", "n"],
            default="y",
            case_sensitive=False,
        ).lower()

        if response == "y":
            render_message("Paths accepted.", "success")
            return answers

        render_message("Let's try again.", "warning")


@contextmanager
def stage_progress(stage, description, total):
    style = _PROGRESS_STYLES.get(stage, "info")

    with Progress(
        SpinnerColumn(style=style),
        TextColumn("{task.description}", style=style),
        BarColumn(
            bar_width=None,
            complete_style=style,
            finished_style=style,
            pulse_style=style,
        ),
        MofNCompleteColumn(),
        TaskProgressColumn(),
        TimeElapsedColumn(),
        console=console,
        transient=True,
    ) as progress:
        task_id = progress.add_task(description, total=total)
        yield lambda: progress.advance(task_id)


@contextmanager
def download_progress(description, total_bytes):
    with Progress(
        SpinnerColumn(style="info"),
        TextColumn("{task.description}", style="info"),
        BarColumn(
            bar_width=None,
            complete_style="success",
            finished_style="success",
            pulse_style="info",
        ),
        DownloadColumn(),
        TransferSpeedColumn(),
        TimeElapsedColumn(),
        console=console,
        transient=True,
    ) as progress:
        task_id = progress.add_task(description, total=total_bytes)
        yield lambda step: progress.advance(task_id, step)


def render_addon_summary(summary):
    if (
        not summary.get("bin_found", 0)
        and not summary.get("gma_found", 0)
        and not summary.get("warnings")
        and not summary.get("failures")
    ):
        console.print(
            _panel(
                Text("No .bin or .gma files found.", style="muted"),
                title="NOTHING TO DO",
                border_style="muted",
                title_style="panel.muted",
            )
        )
        return

    rows = [
        ("Time", summary.get("elapsed", "")),
        (".bin files", summary.get("bin_processed", 0)),
        (".gma files", summary.get("gma_processed", 0)),
        ("Succeeded", summary.get("succeeded", 0)),
        ("Renamed", summary.get("renamed", 0)),
        ("Dirs cleaned", summary.get("directories_cleaned", 0)),
        ("Output", "Extracted-Addons"),
        ("Moved", summary.get("moved", 0)),
    ]

    _summary_panel(
        "PROCESS COMPLETE",
        rows,
        summary.get("failures", []),
        summary.get("warnings", []),
    )


def render_archive_summary(summary):
    if not summary.get("found", 0):
        console.print(
            _panel(
                Text("No archives found.", style="muted"),
                title="NOTHING TO DO",
                border_style="muted",
                title_style="panel.muted",
            )
        )
        return

    rows = [
        ("Time", summary.get("elapsed", "")),
        ("Processed", summary.get("processed", 0)),
        ("Succeeded", summary.get("succeeded", 0)),
        ("Output", "One folder per archive"),
        ("Directories cleaned", summary.get("directories_cleaned", 0)),
    ]

    _summary_panel(
        "COMPLETE",
        rows,
        summary.get("failures", []),
        summary.get("warnings", []),
    )
