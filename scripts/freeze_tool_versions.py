import importlib.metadata
import platform
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SEVEN_ZIP_NAME = {"Windows": "7zz.exe", "Linux": "7zz", "Darwin": "7zz"}
FASTGMAD_NAME = {
    "Windows": "fastgmad.exe",
    "Linux": "fastgmad",
    "Darwin": "fastgmad",
}


def seven_zip_banner():
    system = platform.system()
    binary = ROOT / "resources" / "bin" / system / SEVEN_ZIP_NAME[system]
    try:
        result = subprocess.run(
            [str(binary), "--help"],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
    except OSError, subprocess.SubprocessError:
        return "7-Zip N/A"
    first_line = next((line for line in result.stdout.splitlines() if line.strip()), "")
    match = re.search(r"\d+(?:\.\d+)+", first_line)
    return f"7-Zip {match.group(0) if match else 'N/A'}"


def fastgmad_banner():
    system = platform.system()
    binary = ROOT / "resources" / "bin" / system / FASTGMAD_NAME[system]
    try:
        result = subprocess.run(
            [str(binary), "--version"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except OSError, subprocess.SubprocessError:
        return "Fastgmad N/A"
    first_line = next(
        (line.strip() for line in result.stdout.splitlines() if line.strip()), ""
    )
    if result.returncode != 0 or not first_line.lower().startswith("fastgmad "):
        return "Fastgmad N/A"
    return first_line


def main():
    versions = (
        f"PyInstaller {importlib.metadata.version('pyinstaller')}",
        f"Rich {importlib.metadata.version('rich')}",
        seven_zip_banner(),
        fastgmad_banner(),
    )
    text = "\n".join(versions) + "\n"
    (ROOT / "build_tools.txt").write_text(text, encoding="utf-8", newline="")
    build_date = datetime.now(UTC).strftime("%Y-%m-%d (%A, %B %d) UTC")
    (ROOT / "build_date.txt").write_text(
        build_date + "\n", encoding="utf-8", newline=""
    )
    print(text, end="")


if __name__ == "__main__":
    main()
