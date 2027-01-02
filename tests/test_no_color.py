import io
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from rich.console import Console
from rich.text import Text

from workshop_decompressor import ui


class NoColorTests(unittest.TestCase):
    def test_no_color_env_strips_ansi_colors(self):
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            console = Console(
                file=io.StringIO(),
                force_terminal=True,
                color_system="truecolor",
                theme=ui.THEME,
            )
            console.print(Text("plain text", style="red"))

        out = console.file.getvalue()
        self.assertIn("plain text", out)
        self.assertNotIn("\x1b[", out)

    def test_without_no_color_ansi_colors_stay(self):
        env = {k: v for k, v in os.environ.items() if k != "NO_COLOR"}

        with mock.patch.dict(os.environ, env, clear=True):
            console = Console(
                file=io.StringIO(),
                force_terminal=True,
                color_system="truecolor",
                theme=ui.THEME,
            )
            console.print(Text("plain text", style="red"))

        self.assertIn("\x1b[", console.file.getvalue())

    def test_app_console_respects_no_color(self):
        self.assertIs(ui.console.no_color, os.environ.get("NO_COLOR", "") != "")

    def test_unicode_tool_status_uses_symbols(self):
        with (
            mock.patch.object(ui, "_unicode_output", return_value=True),
            ui.console.capture() as capture,
        ):
            ui.render_tool_status(
                [
                    {"name": "7z", "path": "x", "found": True},
                    {"name": "fastgmad", "path": "y", "found": False},
                ]
            )

        output = capture.get()
        self.assertIn("✓ Found", output)
        self.assertIn("✗ Missing", output)

    def test_ui_glyphs_are_ascii_safe_on_cp1252(self):
        project_root = Path(__file__).resolve().parents[1]
        env = os.environ.copy()
        env.update(
            {
                "PYTHONUTF8": "0",
                "PYTHONIOENCODING": "cp1252",
                "PYTHONPATH": str(project_root),
            }
        )
        code = (
            "from workshop_decompressor import ui; "
            "ui.render_tool_status(["
            "{'name':'7z','path':'x','found':True},"
            "{'name':'fastgmad','path':'y','found':False}]); "
            "ui.render_help()"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            env=env,
            capture_output=True,
            text=True,
            encoding="cp1252",
            errors="replace",
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("OK Found", result.stdout)
        self.assertIn("X Missing", result.stdout)


if __name__ == "__main__":
    unittest.main()
