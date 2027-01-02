import logging
import sys

from . import ui, utils
from .extract_addons import main as extract_addons
from .extract_archives import main as extract_archives
from .update_check import start as start_update_check
from .update_check import take_notice
from .utils import (
    app_version,
    build_date,
    get_system_info,
    python_version,
    tool_versions,
)

logger = logging.getLogger("workshop.cli")


def _menu_items():
    strict_state = "on" if utils.strict_enabled() else "off"

    return (
        ("1", "Extract Addons", "Unpack GMA and BIN addon files"),
        ("2", "Extract Archives", "Unpack ZIP, RAR, and 7Z archives"),
        ("3", "Help", "Show usage guide and tips"),
        ("4", "Build Info", "Show version and system details"),
        (
            "5",
            "Strict Mode",
            f"Treat warnings as failures (currently {strict_state})",
        ),
        ("6", "Exit", "Close the program"),
    )


def _build_info():
    return {
        "Program": f"Workshop Decompressor {app_version}",
        "Build Date": build_date,
        "Operating System": get_system_info(),
        "Python": python_version,
        "Dependencies": tool_versions,
    }


def handle_choice(choice):
    match choice:
        case "1":
            extract_addons()
        case "2":
            extract_archives()
        case "3":
            ui.render_help()
        case "4":
            ui.render_build_info(_build_info())
        case "5":
            utils.strict_mode = not utils.strict_mode
            state = "on" if utils.strict_mode else "off"
            ui.render_message(f"Strict mode is now {state}.", "success")
        case "6":
            ui.render_message("Goodbye.", "success")
            sys.exit(0)

    ui.pause()


def main():
    ui.configure_logging()
    ui.set_cli_title(f"Workshop Decompressor {app_version}")

    try:
        start_update_check()
        ui.render_banner(app_version)

        while True:
            notice = take_notice()

            if notice:
                ui.render_update_notice(*notice)

            ui.render_spacer()
            ui.render_menu(_menu_items())

            choice = ui.prompt_choice(("1", "2", "3", "4", "5", "6"))

            ui.render_spacer()

            try:
                handle_choice(choice)
            except SystemExit:
                raise
            except KeyboardInterrupt, EOFError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.error("Something failed unexpectedly: %s", exc)
                logger.error(
                    "Check that the folder is writable and that files are not open or in use."
                )
                ui.pause()

    except KeyboardInterrupt:
        ui.render_spacer()
        ui.render_message("Cancelled.", "warning")
        sys.exit(130)
    except EOFError:
        ui.render_spacer()
        ui.render_message("Input closed. Exiting.", "warning")
        sys.exit(1)


if __name__ == "__main__":
    main()
