from __future__ import annotations

import os
import shutil
import subprocess
import sys
from typing import Final
from urllib.parse import urlsplit

from scripts.dev_environment.compose import ComposeError
from scripts.dev_environment.diagnostics import Reason

_OPENER_FAILURE_WINDOW_SECONDS: Final = 5


def open_loopback_ui(url: str) -> bool:
    parsed = urlsplit(url)
    if (
        parsed.scheme != "http"
        or parsed.hostname != "127.0.0.1"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port is None
        or not 1 <= parsed.port <= 65535
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ComposeError("UI endpoint is not admitted", reason=Reason.INVALID_PROVIDER_RESPONSE)
    if sys.platform == "darwin":
        opener = shutil.which("open")
    elif sys.platform == "linux" and (
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    ):
        opener = shutil.which("xdg-open")
    else:
        return False
    if opener is None:
        return False
    try:
        # A desktop opener may keep the browser as its own child. In a separate
        # session the browser outlives this supervised command.
        process = subprocess.Popen(  # noqa: S603 - fixed opener and admitted loopback URL
            [opener, url],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return False
    try:
        return process.wait(timeout=_OPENER_FAILURE_WINDOW_SECONDS) == 0
    except subprocess.TimeoutExpired:
        # A foreground opener returns only when its browser exits.
        return True
