import logging
import platform
import shlex
import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from rich.console import Console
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
        "app.title": "cyan",
        "app.border": "cyan",
        "muted": "grey58",
        "success": "green",
        "warning": "yellow",
        "error": "red",
        "info": "cyan",
        "prompt": "yellow",
        "table.header": "cyan",
        "table.label": "cyan",
        "table.value": "white",
        "menu.label": "white",
        "ok": "green",
        "missing": "red",
        "progress.bin": "blue",
        "progress.gma": "green",
        "progress.archive": "cyan",
        "log.time": "grey58",
        "log.info": "cyan",
        "log.warning": "yellow",
        "log.error": "red",
        "log.debug": "grey58",
        "log.message": "white",
    }
)

console = Console(theme=THEME)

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


class CleanRichHandler(RichHandler):
    def emit(self, record):
        try:
            timestamp = datetime.fromtimestamp(record.created).strftime("%H:%M:%S")
            level_style = _LOG_STYLES.get(record.levelname, "log.message")

            line = Text()
            line.append(f"[{timestamp} ", style="log.time")
            line.append(record.levelname, style=level_style)
            line.append("]: ", style="log.time")
            line.append(record.getMessage(), style="log.message")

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


def render_message(message, style="white"):
    console.print(Text(message, style=style))


def render_rule(title):
    console.rule(Text(title, style="info"))


def _panel_title(text, style="app.title"):
    return Text(text, style=style)


def _key_value_table(rows):
    table = Table(show_header=False, box=None, padding=(0, 1))
    table.add_column(style="table.label", no_wrap=True)
    table.add_column(style="table.value")

    for label, value in rows:
        table.add_row(
            Text(label, style="table.label"),
            Text(str(value), style="table.value"),
        )

    return table


def _add_outcome_rows(table, label, items, style):
    for item in items:
        table.add_row(
            Text(f"{label}: {item['file'].name}", style=style),
            Text(item.get("message") or item.get("error") or "Unknown cause."),
        )


def _summary_panel(title, rows, failures, warnings):
    border_style = "success"
    panel_title = title

    if failures:
        border_style = "error"
        panel_title = "COMPLETED WITH FAILURES"
    elif warnings:
        border_style = "warning"
        panel_title = "COMPLETED WITH WARNINGS"

    table = _key_value_table(rows)
    table.add_row(
        Text("Warnings", style="table.label"),
        Text(str(len(warnings)), style="warning" if warnings else None),
    )
    table.add_row(
        Text("Failures", style="table.label"),
        Text(str(len(failures)), style="error" if failures else None),
    )

    _add_outcome_rows(table, "Warning", warnings, "warning")
    _add_outcome_rows(table, "Failed", failures, "error")

    if any(isinstance(item, dict) and item.get("quarantined") for item in failures):
        table.add_row(
            Text("Failed-Extracts", style="table.label"),
            Text(
                "Failed files and their partial output were moved to 'Failed-Extracts' "
                "beside each source. A log there records the reason and the time.",
                style="muted",
            ),
        )

    console.print(
        Panel(
            table,
            title=_panel_title(panel_title, style=border_style),
            border_style=border_style,
            expand=False,
        )
    )


def render_banner(app_version):
    text = Text()
    text.append("Workshop Decompressor ", style="app.title")
    text.append(app_version, style="muted")
    text.append("\nGarry's Mod addon and archive extractor", style="muted")

    console.print(Panel.fit(text, border_style="app.border"))


def render_update_notice(tag, url):
    text = Text()
    text.append("Update available: ", style="info")
    text.append(tag, style="ok")
    text.append("  ")
    text.append(url, style=f"link {url}")

    console.print(text)


def render_build_info(info):
    console.print(
        Panel(
            _key_value_table(info.items()),
            title=_panel_title("BUILD INFORMATION"),
            border_style="app.border",
            expand=False,
        )
    )


def _render_item_panel(items, title):
    table = Table(show_header=False, box=None, padding=(0, 1))
    table.add_column(style="info", no_wrap=True)
    table.add_column(style="menu.label")
    table.add_column(style="muted")

    for choice, label, description in items:
        table.add_row(
            Text(f"[{choice}]", style="info"),
            Text(label, style="menu.label"),
            Text(description, style="muted"),
        )

    console.print(
        Panel(
            table,
            title=_panel_title(title),
            border_style="app.border",
            expand=False,
        )
    )


def render_menu(items):
    _render_item_panel(items, "MAIN MENU")


def render_help():
    help_text = Text()

    help_text.append("Getting started\n", style="info")
    help_text.append(
        "Place this executable in your addon folder (e.g., steamapps/workshop/content/4000).\n"
    )
    help_text.append(
        "It scans the current directory and all subdirectories automatically.\n\n"
    )

    help_text.append("Menu options\n", style="info")
    help_text.append("[1] Extract Addons: ", style="menu.label")
    help_text.append(
        "processes .bin and .gma files into 'Extracted-Addons'. Successful originals move to 'Leftover'; failures move with their partial output to 'Failed-Extracts', with a log beside them.\n"
    )
    help_text.append("[2] Extract Archives: ", style="menu.label")
    help_text.append(
        "unpacks .zip, .rar, .7z, .tar, .tar.gz, .tar.xz, .tar.bz2, .xz and .bz2 files into a folder named after each archive, with the same 'Leftover' and 'Failed-Extracts' handling.\n"
    )
    help_text.append("[3] Help: ", style="menu.label")
    help_text.append("shows this guide.\n")
    help_text.append("[4] Build Info: ", style="menu.label")
    help_text.append(
        "shows version, build date and system details, useful for bug reports.\n"
    )
    help_text.append("[5] Strict Mode: ", style="menu.label")
    help_text.append(
        "turns every extraction warning into a failure for this session, so cut-off archives and checksum mismatches are rejected instead of kept (off by default).\n"
    )
    help_text.append("[6] Exit: ", style="menu.label")
    help_text.append("closes the program.\n\n")

    help_text.append("Tips\n", style="info")
    help_text.append("- Close any programs using these files before extracting.\n")
    help_text.append(
        "- If 7-Zip or fastgmad are missing, the tool will prompt for their paths.\n"
    )
    help_text.append("- Drag and drop a file into this window to enter its path.\n")
    help_text.append(
        "- A warning means the files were extracted but something needs a look; the summary says what happened.\n"
    )
    help_text.append(
        "- Empty directories are cleaned up automatically after extraction."
    )

    console.print(
        Panel(
            help_text,
            title=_panel_title("HELP GUIDE"),
            border_style="app.border",
            expand=False,
        )
    )


def prompt_choice(choices):
    return Prompt.ask(
        Text("Select an option", style="prompt"),
        choices=list(choices),
        show_choices=False,
    )


def pause():
    console.print(Text("Press ENTER to return to menu...", style="muted"))
    input()


def confirm_continue(title, lines, cancel_message="Operation cancelled."):
    text = Text()
    text.append(title, style="warning")
    text.append("\n")

    for line in lines:
        text.append(line + "\n")

    console.print(Panel(text, border_style="warning", expand=False))

    response = Prompt.ask(
        Text("Continue? (y/n)", style="prompt"),
        choices=["y", "n"],
        show_choices=False,
        case_sensitive=False,
    )

    if response == "y":
        return True

    render_message(cancel_message, "muted")
    return False


def render_tool_status(rows):
    table = Table(show_header=True, header_style="table.header", show_lines=False)
    table.add_column("Tool", style="table.label", width=12)
    table.add_column("Status", width=12)
    table.add_column("Expected Location", style="table.value")

    for row in rows:
        status = (
            Text("OK Found", style="ok")
            if row.get("found")
            else Text("X Missing", style="missing")
        )

        table.add_row(
            Text(str(row.get("name")), style="table.label"),
            status,
            Text(str(row.get("path")), style="table.value"),
        )

    console.print(table)


def render_missing_tools_panel(missing):
    text = Text()
    text.append("The following tools were not found: ", style="warning")
    text.append(", ".join(missing), style="error")
    text.append("\n\nYou can either:\n")
    text.append("1. Put the missing files into the expected folder shown above, OR\n")
    text.append("2. Provide their absolute paths manually in the next step.\n")
    text.append(
        "Tip: You can drag and drop the file directly into this window.",
        style="muted",
    )

    console.print(
        Panel(
            text,
            title=_panel_title("TOOLS MISSING", style="error"),
            border_style="error",
            expand=False,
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

    for name, reason in reasons.items():
        line = Text()
        line.append(f"  {name}: ", style="table.label")
        line.append(reason, style="table.value")
        text.append_text(line)
        text.append("\n")

    text.append("\nNothing can be extracted while a tool cannot run.\n")
    text.append(
        "In the next step you can point the tool at your own builds, as long as "
        "they run on this CPU.\n"
    )
    text.append("If you have nothing to point at, press Ctrl+C to stop.", style="muted")

    console.print(
        Panel(
            text,
            title=_panel_title("CPU REQUIREMENT", style="warning"),
            border_style="warning",
            expand=False,
        )
    )


def render_tool_failure_panel(reasons):
    text = Text()
    text.append("These tools were found, but they could not start.\n\n")
    for name, reason in reasons.items():
        line = Text()
        line.append(f"  {name}: ", style="table.label")
        line.append(reason, style="table.value")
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
        Panel(
            text,
            title=_panel_title("TOOL STARTUP FAILED", style="warning"),
            border_style="warning",
            expand=False,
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
                console.print(Text(name, style="info"))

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

        for name, path in answers.items():
            line = Text()
            line.append(f"  {name:10s} -> ", style="table.label")
            line.append(path, style="table.value")
            console.print(line)

        response = Prompt.ask(
            Text("Are these correct? (y/n)", style="prompt"),
            choices=["y", "n"],
            default="y",
            case_sensitive=False,
        ).lower()

        if response == "y":
            render_message("Paths accepted!", "success")
            return answers

        render_message("Let's try again.", "warning")


@contextmanager
def stage_progress(stage, description, total):
    style = _PROGRESS_STYLES.get(stage, "info")

    with Progress(
        SpinnerColumn(),
        TextColumn("{task.description}", style=style),
        BarColumn(bar_width=None, complete_style=style, finished_style=style),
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
        SpinnerColumn(),
        TextColumn("{task.description}", style="info"),
        BarColumn(bar_width=None),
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
            Panel(
                Text("No .bin or .gma files found.", style="muted"),
                title=_panel_title("NOTHING TO DO", style="muted"),
                border_style="muted",
                expand=False,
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
            Panel(
                Text("No archives found.", style="muted"),
                title=_panel_title("NOTHING TO DO", style="muted"),
                border_style="muted",
                expand=False,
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
