import subprocess
import sys

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows clipboard only")


def set_clipboard(text):
    subprocess.run(["powershell", "-NoProfile", "-Command", f"Set-Clipboard -Value '{text}'"], check=True)


def test_reads_text_and_sees_new_copies():
    from isle_vulnona_tracker import WindowsClipboard

    clipboard = WindowsClipboard()
    code = "-396,757.688, -20,889.048, 27,760.469"
    before = clipboard.sequence()
    set_clipboard(code)
    assert clipboard.sequence() != before
    assert clipboard.read_text().strip() == code
