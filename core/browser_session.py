"""
Browser session tracking and immediate termination helper.
Allows the UI (e.g. Stop Testing button) or any background handler to immediately
kill the open browser window on the user's desktop at that exact moment.
"""
import os
import sys
import subprocess
import logging

logger = logging.getLogger(__name__)

_ACTIVE_SESSION: dict = {
    "desktop_pid": None,
    "user_dir": None,
    "port": 9222,
    "browser_channel": "msedge",
}


def register_active_browser(
    desktop_pid: int | None = None,
    user_dir: str | None = None,
    port: int = 9222,
    browser_channel: str = "msedge"
) -> None:
    """Registers the active browser session details so it can be terminated on demand."""
    _ACTIVE_SESSION["desktop_pid"] = desktop_pid
    _ACTIVE_SESSION["user_dir"] = user_dir
    _ACTIVE_SESSION["port"] = port
    _ACTIVE_SESSION["browser_channel"] = browser_channel
    logger.info("Registered active browser session (PID: %s, user_dir: %s)", desktop_pid, user_dir)


def get_active_browser_info() -> dict:
    return dict(_ACTIVE_SESSION)


def terminate_active_browser() -> None:
    """Immediately kills and closes any open browser window associated with the current test run.
    Safe to call from any thread (e.g. Stop button HTTP handler).
    Uses OS-level process tree termination to guarantee the browser window closes immediately.
    """
    pid = _ACTIVE_SESSION.get("desktop_pid")
    user_dir = _ACTIVE_SESSION.get("user_dir")
    logger.info("terminate_active_browser called (PID: %s, user_dir: %s)", pid, user_dir)

    if sys.platform == "win32":
        # 1. Kill the specific desktop browser process tree by PID
        if pid:
            try:
                subprocess.run(f"taskkill /F /T /PID {pid}", shell=True, capture_output=True, timeout=5)
            except Exception as e:
                logger.warning("taskkill PID %s failed: %s", pid, e)

        # 2. Kill any Chrome or Edge child processes tied ONLY to this exact temp user_dir
        try:
            if user_dir:
                safe_dir = os.path.basename(user_dir)
                if safe_dir:
                    safe_ps = safe_dir.replace("'", "''")
                    cmd = [
                        "powershell", "-NoProfile", "-Command",
                        f"Get-CimInstance Win32_Process | Where-Object {{ ($_.Name -like '*chrome*' -or $_.Name -like '*msedge*') -and $_.CommandLine -like '*{safe_ps}*' }} | ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force }}"
                    ]
                    subprocess.run(cmd, capture_output=True, timeout=5)
        except Exception as e:
            logger.warning("user_dir process cleanup failed: %s", e)

    # 4. Clean up the temp user data directory
    if user_dir and os.path.exists(user_dir):
        try:
            import shutil
            shutil.rmtree(user_dir, ignore_errors=True)
        except Exception:
            pass

    _ACTIVE_SESSION["desktop_pid"] = None
    _ACTIVE_SESSION["user_dir"] = None
