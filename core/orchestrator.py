"""
Full pipeline: Excel -> interpret -> execute -> results.
Shared entry point for both a CLI/test run and (later) the Streamlit UI.
"""
from __future__ import annotations

import asyncio
import datetime
import http.server
import json
import logging
import os
import shutil
import socket
import socketserver
import sys
import tempfile
import threading
from collections.abc import Callable

from playwright.sync_api import sync_playwright

from .excel_source import ExcelSource
from .interpreter import interpret_test_case
from .models import TestCase, TestCaseResult
from .step_runner import RunContext, run_test_case


from .profile_defaults import DEFAULT_PROFILE
from .browser_session import register_active_browser, terminate_active_browser

logger = logging.getLogger(__name__)


def _prepare_browser_user_dir(browser_name: str) -> str:
    """Creates a clean temporary Chromium/Edge profile directory."""
    user_dir = tempfile.mkdtemp(prefix=f"paw_clean_{browser_name}_")
    default_dir = os.path.join(user_dir, "Default")
    os.makedirs(default_dir, exist_ok=True)
    pref_path = os.path.join(default_dir, "Preferences")
    prefs: dict = {
        "profile": {
            "exit_type": "Normal",
            "exited_cleanly": True,
        },
        "browser": {
            "has_seen_welcome_page": True,
            "efficiency_mode_enabled": False,
        },
        "edge": {
            "sleeping_tabs_enabled": False,
        },
        "performance_tuning": {
            "high_efficiency_mode": {"state": 0},
            "battery_saver_mode": {"state": 0},
        },
        "background_mode": {
            "enabled": True,
        },
    }
    try:
        with open(pref_path, "w", encoding="utf-8") as f:
            json.dump(prefs, f)
    except Exception:
        pass
    return user_dir


def _find_free_port() -> int:
    """Binds port 0 briefly to obtain a conflict-free local ephemeral TCP port for CDP."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _spawn_visible_desktop_browser(
    browser_name: str = "msedge",
    port: int | None = None,
) -> tuple[int | None, str | None, str | None]:
    """Launches Microsoft Edge or Google Chrome on the user's interactive Windows desktop (WinSta0\\Default)
    with Chrome DevTools Protocol (CDP) enabled.
    This guarantees that the browser window pops up visibly on the user's physical monitor."""
    if sys.platform != "win32":
        return None, None, None
    if port is None:
        port = _find_free_port()

    import ctypes
    from ctypes import wintypes

    class STARTUPINFO(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR),
            ("lpTitle", wintypes.LPWSTR),
            ("dwX", wintypes.DWORD),
            ("dwY", wintypes.DWORD),
            ("dwXSize", wintypes.DWORD),
            ("dwYSize", wintypes.DWORD),
            ("dwXCountChars", wintypes.DWORD),
            ("dwYCountChars", wintypes.DWORD),
            ("dwFillAttribute", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("wShowWindow", wintypes.WORD),
            ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.POINTER(wintypes.BYTE)),
            ("hStdInput", wintypes.HANDLE),
            ("hStdOutput", wintypes.HANDLE),
            ("hStdError", wintypes.HANDLE),
        ]

    class PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", wintypes.HANDLE),
            ("hThread", wintypes.HANDLE),
            ("dwProcessId", wintypes.DWORD),
            ("dwThreadId", wintypes.DWORD),
        ]

    local_app = os.environ.get("LOCALAPPDATA", "")
    edge_paths = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    chrome_paths = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    if local_app:
        edge_paths.append(os.path.join(local_app, "Microsoft", "Edge", "Application", "msedge.exe"))
        chrome_paths.append(os.path.join(local_app, "Google", "Chrome", "Application", "chrome.exe"))

    exe_path = None
    if browser_name == "chrome":
        for p in chrome_paths:
            if os.path.exists(p):
                exe_path = p
                break
    else:
        for p in edge_paths:
            if os.path.exists(p):
                exe_path = p
                break

    if not exe_path:
        return None, None, None

    # Generate a fresh, isolated temporary user data directory for a clean slate
    user_dir = _prepare_browser_user_dir(browser_name)

    si = STARTUPINFO()
    si.cb = ctypes.sizeof(STARTUPINFO)
    si.lpDesktop = r"WinSta0\Default"
    si.dwFlags = 1  # STARTF_USESHOWWINDOW
    si.wShowWindow = 3  # SW_MAXIMIZE

    pi = PROCESS_INFORMATION()

    private_flag = "--inprivate" if browser_name == "msedge" else "--incognito"
    cmd = (
        f'"{exe_path}" --remote-debugging-port={port} '
        f'--user-data-dir="{user_dir}" '
        f'{private_flag} '
        f'--start-maximized '
        f'--no-first-run --no-default-browser-check '
        f'--restore-last-session=false '
        f'--disable-session-crashed-bubble --hide-crash-restore-bubble '
        f'--disable-features=SessionRestore,CalculateNativeWinOcclusion,RestoreSessionState,IntensiveWakeUpThrottling,msEdgeSleepingTabs,SleepingTabs,UseEcoQoSForBackgroundProcess '
        f'--disable-save-password-bubble --password-store=basic '
        f'--disable-backgrounding-occluded-windows --disable-renderer-backgrounding '
        f'--disable-background-timer-throttling --disable-hang-monitor '
        f'--disable-ipc-flooding-protection --disable-background-media-suspend '
        f'--no-service-autorun'
    )
    kernel32 = ctypes.windll.kernel32
    success = kernel32.CreateProcessW(
        None, cmd, None, None, False, 0, None, None, ctypes.byref(si), ctypes.byref(pi)
    )
    if success:
        pid = pi.dwProcessId
        kernel32.CloseHandle(pi.hProcess)
        kernel32.CloseHandle(pi.hThread)
        return pid, f"http://127.0.0.1:{port}", user_dir
    return None, None, None


def load_profile(profile_name: str = "default") -> dict:
    if not profile_name:
        profile_name = "default"
    base = os.path.join(os.path.dirname(__file__), "..", "profiles")
    path = os.path.join(base, f"{profile_name}.json")
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                res = dict(DEFAULT_PROFILE)
                res.update(loaded)
                return res
        except Exception as exc:
            # FIX F14: log the warning instead of silently swallowing parse errors
            logger.warning(
                "Failed to load profile %r from %s: %s. Falling back to default profile.",
                profile_name, path, exc,
            )
    return dict(DEFAULT_PROFILE)


def list_available_profiles() -> list[str]:
    """Returns a list of available profile names found in the profiles/ directory."""
    base = os.path.join(os.path.dirname(__file__), "..", "profiles")
    profiles = ["default"]  # always available (built-in defaults)
    if os.path.isdir(base):
        for fname in sorted(os.listdir(base)):
            if fname.endswith(".json"):
                name = fname[:-5]  # strip .json
                if name not in profiles:
                    profiles.append(name)
    return profiles


def run_test_suite(
    excel_path: str,
    app_profile: str = "default",
    base_url: str = "",
    username: str = "",
    password: str = "",
    show_browser: bool = False,
    screenshot_dir: str = "screenshots",
    on_progress: Callable[[str, str], None] | None = None,
    auth_timeout_seconds: int = 60,
    process_timeout_minutes: int = 200,
    test_cases: list[TestCase] | None = None,
    profile_override: dict | None = None,
    on_log: Callable[[str], None] | None = None,
    browser_channel: str = "msedge",
    stop_checker: Callable[[], bool] | None = None,
) -> list[TestCaseResult]:
    profile = load_profile(app_profile)
    if auth_timeout_seconds:
        profile["auth_timeout_ms"] = int(auth_timeout_seconds) * 1000
    if process_timeout_minutes:
        proc_ms = int(process_timeout_minutes) * 60 * 1000
        profile["process_timeout_ms"] = proc_ms
        profile["verify_timeout_ms"] = proc_ms
        profile["execution_wait_ms"] = proc_ms
    profile["on_log"] = on_log
    profile["stop_checker"] = stop_checker
    if profile_override:
        profile.update(profile_override)

    if not test_cases:
        source = ExcelSource(excel_path)
        test_cases = source.load_test_cases()
        for tc in test_cases:
            interpret_test_case(tc, app_profile)

    results: list[TestCaseResult] = []

    run_stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    base_run_dir = os.path.join(screenshot_dir, f"run_{run_stamp}")
    os.makedirs(base_run_dir, exist_ok=True)
    suite_log_path = os.path.join(base_run_dir, "execution.log")

    original_on_log = on_log
    secret_pw = str(password or "")
    def suite_logger(msg: str):
        safe_msg = msg.replace(secret_pw, "***") if secret_pw and len(secret_pw) >= 3 and secret_pw in msg else msg
        try:
            with open(suite_log_path, "a", encoding="utf-8") as f:
                f.write(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] {safe_msg}\n")
        except Exception:
            pass
        if original_on_log:
            try:
                original_on_log(safe_msg)
            except Exception:
                pass
    on_log = suite_logger
    profile["on_log"] = on_log

    linux_headless_host = sys.platform.startswith("linux") and not (
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    )
    if linux_headless_host:
        if show_browser and on_log:
            on_log("⚠️ Visible browser windows aren't available on this host; using headless Chromium.")
        show_browser = False
        browser_channel = "chromium"

    if on_log:
        on_log(f"🚀 Initializing Playwright browser (show_browser={show_browser}, channel={browser_channel})...")
        on_log(f"📋 Loaded {len(test_cases)} test case(s) for execution")
        on_log(f"⏱️ Authentication timeout: {auth_timeout_seconds}s | Process execution timeout: {process_timeout_minutes} mins")

    # Windows Playwright asyncio compatibility:
    # Playwright sync_api uses asyncio subprocesses to communicate with the browser driver.
    # On Windows, subprocesses require ProactorEventLoop. Streamlit threads often run with
    # SelectorEventLoop or no loop set, which raises NotImplementedError.
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is None or loop.is_closed() or not isinstance(loop, asyncio.ProactorEventLoop):
            new_loop = asyncio.ProactorEventLoop()
            asyncio.set_event_loop(new_loop)

    with sync_playwright() as p:
        browser_args = [
            "--start-maximized",
            "--window-size=1920,1080",
            "--window-position=0,0",
            "--no-sandbox",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-session-crashed-bubble",
            "--hide-crash-restore-bubble",
            "--disable-save-password-bubble",
            "--password-store=basic",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "--disable-background-timer-throttling",
            "--disable-hang-monitor",
            "--disable-ipc-flooding-protection",
            "--disable-background-media-suspend",
            "--disable-features=SessionRestore,CalculateNativeWinOcclusion,RestoreSessionState,IntensiveWakeUpThrottling,msEdgeSleepingTabs,SleepingTabs,UseEcoQoSForBackgroundProcess",
        ]

        # Launch preferred browser (Edge, Chrome, or bundled Chromium)
        browser = None
        desktop_pid = None
        channel_norm = (browser_channel or "msedge").lower().strip()
        if channel_norm in ("edge", "msedge", "microsoft edge"):
            channel_norm = "msedge"
        elif channel_norm in ("chrome", "google chrome", "google-chrome"):
            channel_norm = "chrome"
        else:
            channel_norm = "chromium"

        # On Windows, when show_browser is enabled, spawn the browser directly on the
        # user's interactive desktop (WinSta0\Default) with CDP so the window is guaranteed
        # to appear visibly in front of the user's screen in a clean, isolated profile.
        temp_user_dir = None
        fallback_user_dir = None
        persistent_context = None
        if show_browser and sys.platform == "win32" and channel_norm in ("msedge", "chrome"):
            try:
                cdp_port = _find_free_port()
                pid, cdp_url, temp_user_dir = _spawn_visible_desktop_browser(
                    channel_norm,
                    port=cdp_port,
                )
                if cdp_url:
                    import urllib.request
                    import time
                    for _ in range(25):
                        time.sleep(0.2)
                        try:
                            with urllib.request.urlopen(f"{cdp_url}/json/version", timeout=0.5) as r:
                                if r.status == 200:
                                    browser = p.chromium.connect_over_cdp(cdp_url)
                                    desktop_pid = pid
                                    register_active_browser(
                                        desktop_pid=pid,
                                        user_dir=temp_user_dir,
                                        port=cdp_port,
                                        browser_channel=channel_norm,
                                    )
                                    b_name = "Microsoft Edge (InPrivate)" if channel_norm == "msedge" else "Google Chrome (Incognito)"
                                    if on_log:
                                        on_log(f"🌐 Active clean & isolated browser window: {b_name} (PID: {pid})")
                                    break
                        except Exception:
                            pass
            except Exception as d_exc:
                logger.warning("CDP desktop launch failed (%s), falling back...", d_exc)

        if browser is None and show_browser:
            channels_to_try = [channel_norm] + [c for c in ("chrome", "msedge", "chromium") if c != channel_norm]
            for ch in channels_to_try:
                try:
                    fallback_user_dir = _prepare_browser_user_dir(ch)
                    launch_kw = {
                        "headless": False,
                        "args": browser_args,
                        "no_viewport": True,
                    }
                    if ch in ("msedge", "chrome"):
                        launch_kw["channel"] = ch
                    persistent_context = p.chromium.launch_persistent_context(fallback_user_dir, **launch_kw)
                    if on_log:
                        on_log(f"🌐 Active browser ({ch})")
                    break
                except Exception as fb_exc:
                    if fallback_user_dir and os.path.exists(fallback_user_dir):
                        shutil.rmtree(fallback_user_dir, ignore_errors=True)
                    fallback_user_dir = None
                    logger.warning("Failed persistent visible launch for %s (%s), trying next...", ch, fb_exc)

        if browser is None and persistent_context is None and channel_norm in ("msedge", "chrome"):
            try:
                browser = p.chromium.launch(
                    channel=channel_norm,
                    headless=not show_browser,
                    args=browser_args,
                )
                b_name = "Microsoft Edge" if channel_norm == "msedge" else "Google Chrome"
                if on_log:
                    on_log(f"🌐 Active browser: {b_name} (channel='{channel_norm}')")
            except Exception as b_exc:
                logger.warning("Failed to launch %s (%s), falling back...", channel_norm, b_exc)
                if on_log:
                    on_log(f"⚠️ Could not launch {channel_norm} ({b_exc}), trying fallback...")

        # Fallback to other browser if preferred failed
        if browser is None and persistent_context is None and channel_norm != "chrome":
            try:
                browser = p.chromium.launch(
                    channel="chrome",
                    headless=not show_browser,
                    args=browser_args,
                )
                if on_log:
                    on_log("🌐 Active browser: Google Chrome (channel='chrome')")
            except Exception:
                pass

        if browser is None and persistent_context is None and channel_norm != "msedge":
            try:
                browser = p.chromium.launch(
                    channel="msedge",
                    headless=not show_browser,
                    args=browser_args,
                )
                if on_log:
                    on_log("🌐 Active browser: Microsoft Edge (channel='msedge')")
            except Exception:
                pass

        # Final fallback to bundled Chromium
        if browser is None and persistent_context is None:
            browser = p.chromium.launch(
                headless=not show_browser,
                args=browser_args,
            )
            if on_log:
                on_log("🌐 Active browser: Bundled Chromium")

        # Single browser context and window reused across all test cases in the suite
        # Auto-Maximized to Full Screen: When show_browser is True, no_viewport=True allows the page
        # to expand 100% to the user's physical monitor without artificial letterboxing or scrollbars.
        if persistent_context is not None:
            context = persistent_context
        elif desktop_pid and browser.contexts:
            context = browser.contexts[0]
        else:
            context = browser.new_context(
                no_viewport=True if show_browser else False,
                viewport=None if show_browser else {"width": 1920, "height": 1080},
            )
        page = context.pages[0] if context.pages else context.new_page()
        try:
            context.clear_cookies()
            context.clear_permissions()
        except Exception:
            pass
        if show_browser:
            try:
                page.bring_to_front()
            except Exception:
                pass
        seen_tc_folders: dict[str, int] = {}
        try:
            for tc_idx, tc in enumerate(test_cases):
                if stop_checker and stop_checker():
                    if on_log:
                        on_log("🛑 Execution stopped by user. Finalizing results...")
                    break

                unresolved = [
                    s for s in tc.steps
                    if (any(sub.action_type.value == "UNKNOWN" for sub in s.substeps) if s.substeps else s.action_type.value == "UNKNOWN")
                ]
                if unresolved:
                    result = TestCaseResult(
                        test_case=tc.name,
                        client=app_profile,
                        status="SKIPPED",
                        error=f"{len(unresolved)} step(s) not interpreted -- needs review before running",
                    )
                    if on_log:
                        on_log(f"⚠️ [{tc.name}] Skipped: {len(unresolved)} uninterpreted step(s)")
                else:
                    base_tc_folder = "".join(c if c.isalnum() or c in ("_", "-") else "_" for c in tc.name) or f"tc_{tc_idx + 1}"
                    folder_num = seen_tc_folders.get(base_tc_folder, 0) + 1
                    seen_tc_folders[base_tc_folder] = folder_num
                    tc_folder = base_tc_folder if folder_num == 1 else f"{base_tc_folder}__{folder_num}"
                    tc_screenshot_dir = os.path.join(base_run_dir, tc_folder)
                    os.makedirs(tc_screenshot_dir, exist_ok=True)

                    # Re-open page if previously closed
                    if hasattr(page, "is_closed") and callable(page.is_closed) and page.is_closed() is True:
                        page = context.new_page()

                    ctx = RunContext(
                        page=page,
                        profile=profile,
                        base_url=base_url,
                        username=username,
                        password=password,
                        client=app_profile,
                        screenshot_dir=tc_screenshot_dir,
                        on_log=on_log,
                        stop_checker=stop_checker,
                    )
                    result = run_test_case(tc, ctx, is_subsequent=(tc_idx > 0))
                results.append(result)
                if on_progress:
                    on_progress(tc.name, result.status)

                if stop_checker and stop_checker():
                    if on_log:
                        on_log("🛑 Execution stopped by user. Finalizing results...")
                    break
        finally:
            try:
                context.close()
            except Exception:
                pass
            if browser is not None:
                try:
                    browser.close()
                except Exception:
                    pass
            terminate_active_browser()
            if fallback_user_dir and os.path.exists(fallback_user_dir):
                shutil.rmtree(fallback_user_dir, ignore_errors=True)

    passed = sum(1 for r in results if r.status == "PASS")
    failed = sum(1 for r in results if r.status == "FAIL")
    if on_log:
        on_log(f"🎉 Suite execution finished: {passed} Passed, {failed} Failed out of {len(results)} total.")

    return results


class BackgroundSuiteRunner:
    """Runs `run_test_suite` on a dedicated background worker thread decoupled from
    Streamlit's WebSocket / ScriptRunner lifecycle so executions keep running even when
    the browser tab is backgrounded, throttled, or temporarily disconnected, stopping
    only on completion, explicit user Stop, or OS sleep/shutdown.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._job: dict | None = None

    def is_running(self) -> bool:
        with self._lock:
            return bool(self._job and self._job.get("running"))

    def clear_finished_job(self) -> None:
        with self._lock:
            if self._job and not self._job.get("running"):
                self._job = None

    def mark_results_synced(self) -> None:
        with self._lock:
            if self._job:
                self._job["results_synced"] = True

    def mark_ui_finalized(self) -> None:
        with self._lock:
            if self._job:
                self._job["ui_finalized"] = True
                self._job["results_synced"] = True

    def request_stop(self) -> None:
        flag_file = None
        with self._lock:
            if self._job and self._job.get("running"):
                self._job["stop_requested"] = True
                flag_file = self._job.get("flag_file")
        if flag_file:
            try:
                with open(flag_file, "w", encoding="utf-8") as f:
                    f.write("STOP")
            except Exception:
                pass
        try:
            terminate_active_browser()
        except Exception:
            pass

    def snapshot(self) -> dict | None:
        with self._lock:
            if not self._job:
                return None
            return {
                "job_id": self._job["job_id"],
                "running": self._job["running"],
                "done": self._job["done"],
                "stop_requested": self._job["stop_requested"],
                "error": self._job["error"],
                "total": self._job["total"],
                "completed": self._job["completed"],
                "last_case": self._job["last_case"],
                "last_status": self._job["last_status"],
                "logs": list(self._job["logs"]),
                "log_file_path": self._job["log_file_path"],
                "results": list(self._job["results"]),
                "server_port": self._job["server_port"],
                "results_synced": self._job["results_synced"],
                "ui_finalized": self._job["ui_finalized"],
            }

    def start_job(
        self,
        *,
        excel_path: str,
        app_profile: str,
        base_url: str,
        username: str,
        password: str,
        show_browser: bool,
        browser_channel: str,
        auth_timeout_seconds: int,
        process_timeout_minutes: int,
        test_cases: list[TestCase],
    ) -> dict:
        with self._lock:
            if self._job and self._job.get("running"):
                return self.snapshot()  # pragma: no cover

        os.makedirs("logs", exist_ok=True)
        run_id = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        log_file_path = os.path.abspath(os.path.join("logs", f"execution_{run_id}.log"))
        latest_log_path = os.path.abspath(os.path.join("logs", "latest_execution.log"))
        try:
            init_hdr = f"=== Live Execution Run Started: {run_id} ===\n"
            with open(log_file_path, "w", encoding="utf-8") as f_l:
                f_l.write(init_hdr)
            with open(latest_log_path, "w", encoding="utf-8") as f_lat:
                f_lat.write(init_hdr)
        except Exception:
            pass

        flag_file = os.path.join(tempfile.gettempdir(), f"paw_stop_requested_{run_id}_{os.getpid()}.flag")
        if os.path.exists(flag_file):
            try:
                os.remove(flag_file)
            except Exception:
                pass

        runner_ref = self

        class _ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
            daemon_threads = True
            allow_reuse_address = True

        class _StopSignalHandler(http.server.BaseHTTPRequestHandler):
            def _handle_stop(self):
                runner_ref.request_stop()
                self.send_response(200)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"STOPPED")

            def do_GET(self):
                self._handle_stop()

            def do_POST(self):
                self._handle_stop()

            def do_OPTIONS(self):
                self.send_response(200)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "*")
                self.end_headers()

            def log_message(self, format, *args):
                pass

        stop_server = _ThreadedTCPServer(("127.0.0.1", 0), _StopSignalHandler)
        server_port = stop_server.server_address[1]
        server_thread = threading.Thread(target=stop_server.serve_forever, daemon=True)
        server_thread.start()

        job: dict = {
            "job_id": run_id,
            "running": True,
            "done": False,
            "stop_requested": False,
            "flag_file": flag_file,
            "error": None,
            "total": len(test_cases),
            "completed": 0,
            "last_case": "",
            "last_status": "",
            "logs": [],
            "log_file_path": log_file_path,
            "latest_log_path": latest_log_path,
            "results": [],
            "server_port": server_port,
            "results_synced": False,
            "ui_finalized": False,
        }
        with self._lock:
            self._job = job

        def is_stop() -> bool:
            with self._lock:
                if job["stop_requested"]:
                    return True
            return os.path.exists(flag_file)

        secret_pw = str(password or "")
        def on_log(msg: str) -> None:
            safe_msg = msg.replace(secret_pw, "***") if secret_pw and len(secret_pw) >= 3 and secret_pw in msg else msg
            now_str = datetime.datetime.now().strftime("%H:%M:%S")
            line = f"[{now_str}] {safe_msg}"
            with self._lock:
                job["logs"].append(line)
            for p_log in (log_file_path, latest_log_path):
                try:
                    with open(p_log, "a", encoding="utf-8") as lf:
                        lf.write(line + "\n")
                except Exception:
                    pass

        def on_progress(name: str, status: str) -> None:
            with self._lock:
                job["completed"] += 1
                job["last_case"] = name
                job["last_status"] = status

        on_log("Ready to execute test suite.")

        def _worker() -> None:
            try:
                res = run_test_suite(
                    excel_path=excel_path,
                    app_profile=app_profile,
                    base_url=base_url,
                    username=username,
                    password=password,
                    show_browser=show_browser,
                    browser_channel=browser_channel,
                    on_progress=on_progress,
                    auth_timeout_seconds=auth_timeout_seconds,
                    process_timeout_minutes=process_timeout_minutes,
                    test_cases=test_cases,
                    on_log=on_log,
                    stop_checker=is_stop,
                )
                with self._lock:
                    job["results"] = res
            except Exception as exc:
                on_log(f"Execution error: {exc}")
                with self._lock:
                    job["error"] = str(exc)
            finally:
                try:
                    terminate_active_browser()
                except Exception:
                    pass
                try:
                    stop_server.shutdown()
                    stop_server.server_close()
                except Exception:
                    pass
                if os.path.exists(flag_file):
                    try:
                        os.remove(flag_file)
                    except Exception:
                        pass
                with self._lock:
                    job["running"] = False
                    job["done"] = True

        worker = threading.Thread(target=_worker, name=f"paw-runner-{run_id}", daemon=True)
        worker.start()
        return self.snapshot()  # type: ignore[return-value]
