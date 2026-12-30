"""
History and Storage Manager for Web Test Automation.
Provides run folder discovery, test case folder hierarchy, metadata calculation,
and bulk storage cleanup for screenshots and logs.
"""
from __future__ import annotations

import datetime
import glob
import os
import re
import shutil


def _scan_tree_bytes_and_count(dir_path: str) -> tuple[int, int]:
    """Counts total files and bytes recursively using fast os.scandir() directory entries."""
    total_bytes = 0
    total_files = 0
    if not os.path.exists(dir_path):
        return 0, 0
    stack = [dir_path]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total_bytes += entry.stat(follow_symlinks=False).st_size
                            total_files += 1
                    except OSError:
                        pass
        except OSError:
            pass
    return total_bytes, total_files


def _scan_runs(screenshots_dir: str = "screenshots") -> tuple[list[dict], int, int]:
    """Single-pass os.scandir() scan over screenshots/ returning (runs, total_bytes, total_files)."""
    runs: list[dict] = []
    sc_bytes = 0
    sc_files = 0
    if not os.path.exists(screenshots_dir):
        return runs, sc_bytes, sc_files

    try:
        top_entries = list(os.scandir(screenshots_dir))
    except OSError:
        return runs, sc_bytes, sc_files

    for entry in top_entries:
        try:
            if entry.is_file(follow_symlinks=False):
                sc_bytes += entry.stat(follow_symlinks=False).st_size
                sc_files += 1
                continue
            if not entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue

        run_name = entry.name
        run_path = entry.path
        if not run_name.startswith("run_"):
            b, cnt = _scan_tree_bytes_and_count(run_path)
            sc_bytes += b
            sc_files += cnt
            continue

        try:
            run_mtime = entry.stat(follow_symlinks=False).st_mtime
        except OSError:
            run_mtime = 0.0

        m = re.match(r"run_(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})", run_name)
        if m:
            date_str = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
            time_str = f"{m.group(4)}:{m.group(5)}:{m.group(6)}"
        else:
            mtime_dt = datetime.datetime.fromtimestamp(run_mtime or 0.0)
            date_str = mtime_dt.strftime("%Y-%m-%d")
            time_str = mtime_dt.strftime("%H:%M:%S")

        tc_folders: list[str] = []
        screenshot_count = 0
        run_bytes = 0
        run_files = 0
        has_log = False
        log_path = os.path.join(run_path, "execution.log")

        try:
            with os.scandir(run_path) as sub_it:
                for sub_e in sub_it:
                    try:
                        if sub_e.is_file(follow_symlinks=False):
                            fsize = sub_e.stat(follow_symlinks=False).st_size
                            run_bytes += fsize
                            run_files += 1
                            if sub_e.name == "execution.log":
                                has_log = True
                        elif sub_e.is_dir(follow_symlinks=False):
                            tc_folders.append(sub_e.name)
                            with os.scandir(sub_e.path) as tc_it:
                                for f_e in tc_it:
                                    try:
                                        if f_e.is_file(follow_symlinks=False):
                                            run_bytes += f_e.stat(follow_symlinks=False).st_size
                                            run_files += 1
                                            if f_e.name.lower().endswith(".png"):
                                                screenshot_count += 1
                                    except OSError:
                                        pass
                    except OSError:
                        pass
        except OSError:
            pass

        sc_bytes += run_bytes
        sc_files += run_files

        runs.append({
            "name": run_name,
            "path": os.path.abspath(run_path),
            "date": date_str,
            "time": time_str,
            "datetime_label": f"{date_str} {time_str}",
            "tc_count": len(tc_folders),
            "tc_folders": tc_folders,
            "screenshot_count": screenshot_count,
            "size_bytes": run_bytes,
            "size_mb": round(run_bytes / (1024 * 1024), 2),
            "has_log": has_log,
            "log_path": log_path if has_log else "",
            "mtime": run_mtime,
        })

    runs.sort(key=lambda r: r["mtime"], reverse=True)
    return runs, sc_bytes, sc_files


def load_history_overview(screenshots_dir: str = "screenshots", logs_dir: str = "logs") -> tuple[dict, list[dict]]:
    """Computes storage usage summary and sorted run metadata in a single fast pass."""
    runs, sc_bytes, sc_files = _scan_runs(screenshots_dir)
    log_bytes, log_files = _scan_tree_bytes_and_count(logs_dir)
    total_bytes = sc_bytes + log_bytes
    storage = {
        "screenshots_bytes": sc_bytes,
        "logs_bytes": log_bytes,
        "total_bytes": total_bytes,
        "screenshots_mb": round(sc_bytes / (1024 * 1024), 2),
        "logs_mb": round(log_bytes / (1024 * 1024), 2),
        "total_mb": round(total_bytes / (1024 * 1024), 2),
        "total_runs": len(runs),
        "total_files": sc_files + log_files,
    }
    return storage, runs


def get_storage_usage(screenshots_dir: str = "screenshots", logs_dir: str = "logs") -> dict:
    """Calculates disk usage for screenshots and logs directories."""
    storage, _ = load_history_overview(screenshots_dir, logs_dir)
    return storage


def get_all_run_folders(
    screenshots_dir: str = "screenshots",
    logs_dir: str = "logs",
    date_filter: str | None = None,
    name_filter: str | None = None,
) -> list[dict]:
    """Scans screenshots_dir for all run_* folders, extracting metadata and applying filters."""
    runs, _, _ = _scan_runs(screenshots_dir)
    if not date_filter and not (name_filter and name_filter.strip()):
        return runs

    kw = name_filter.strip().lower() if name_filter and name_filter.strip() else ""
    return [
        r for r in runs
        if (not date_filter or date_filter == "All Dates" or r["date"] == date_filter)
        and (not kw or kw in r["name"].lower() or kw in r["date"].lower())
    ]


def get_test_case_folders(run_folder_path: str, name_filter: str | None = None) -> list[dict]:
    """Scans inside a specific run folder for test case metadata without preloading screenshot files."""
    tc_list = []
    if not os.path.exists(run_folder_path):
        return tc_list

    kw = name_filter.strip().lower() if name_filter and name_filter.strip() else ""
    try:
        entries = sorted(os.scandir(run_folder_path), key=lambda e: e.name)
    except OSError:
        return tc_list

    for entry in entries:
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        if kw and kw not in entry.name.lower():
            continue

        shot_count = 0
        tc_bytes = 0
        has_log = False
        log_p = os.path.join(entry.path, "test_case.log")

        try:
            with os.scandir(entry.path) as it:
                for f_e in it:
                    try:
                        if f_e.is_file(follow_symlinks=False):
                            tc_bytes += f_e.stat(follow_symlinks=False).st_size
                            if f_e.name == "test_case.log":
                                has_log = True
                            elif f_e.name.lower().endswith(".png"):
                                shot_count += 1
                    except OSError:
                        pass
        except OSError:
            pass

        tc_list.append({
            "name": entry.name,
            "path": os.path.abspath(entry.path),
            "screenshots": [],
            "screenshot_count": shot_count,
            "has_log": has_log,
            "log_path": log_p if has_log else "",
            "size_bytes": tc_bytes,
            "size_kb": round(tc_bytes / 1024, 1),
            "size_mb": round(tc_bytes / (1024 * 1024), 2),
        })

    return tc_list


def get_test_case_screenshots(tc_folder_path: str) -> list[dict]:
    """Returns sorted screenshot file metadata inside a specific test case folder via os.scandir()."""
    shots: list[dict] = []
    if not tc_folder_path or not os.path.exists(tc_folder_path):
        return shots
    try:
        entries = sorted(os.scandir(tc_folder_path), key=lambda e: e.name)
    except OSError:
        return shots

    for entry in entries:
        try:
            if not entry.is_file(follow_symlinks=False) or not entry.name.lower().endswith(".png"):
                continue
            st_res = entry.stat(follow_symlinks=False)
            shots.append({
                "name": entry.name,
                "path": os.path.abspath(entry.path),
                "size_kb": round(st_res.st_size / 1024, 1),
                "mtime_ns": getattr(st_res, "st_mtime_ns", int(st_res.st_mtime * 1e9)),
                "is_failure": "fail" in entry.name.lower(),
            })
        except OSError:
            pass
    return shots


def delete_run_folder(run_folder_path: str, logs_dir: str = "logs") -> bool:
    """Deletes an individual run folder and any associated log files."""
    if not os.path.exists(run_folder_path):
        return False

    folder_name = os.path.basename(run_folder_path)
    try:
        shutil.rmtree(run_folder_path, ignore_errors=True)
    except Exception:
        return False

    # Also delete corresponding execution_*.log file if matching
    m = re.match(r"run_(\d{8}_\d{6})", folder_name)
    if m and os.path.exists(logs_dir):
        target_log = os.path.join(logs_dir, f"execution_{m.group(1)}.log")
        if os.path.exists(target_log):
            try:
                os.remove(target_log)
            except Exception:
                pass

    return True


def clear_screenshots_storage(screenshots_dir: str = "screenshots") -> dict:
    """Permanently deletes all run folders in screenshots/ to free disk space,
    leaving all log files completely intact."""
    deleted_folders = 0
    deleted_files = 0
    freed_bytes = 0

    if os.path.exists(screenshots_dir):
        for item in os.listdir(screenshots_dir):
            p = os.path.join(screenshots_dir, item)
            try:
                if os.path.isdir(p):
                    for root, _, files in os.walk(p):
                        for f in files:
                            freed_bytes += os.path.getsize(os.path.join(root, f))
                            deleted_files += 1
                    shutil.rmtree(p, ignore_errors=True)
                    deleted_folders += 1
                else:
                    freed_bytes += os.path.getsize(p)
                    os.remove(p)
                    deleted_files += 1
            except Exception:
                pass

    return {
        "deleted_folders": deleted_folders,
        "deleted_files": deleted_files,
        "freed_bytes": freed_bytes,
        "freed_mb": round(freed_bytes / (1024 * 1024), 2),
    }


def clear_logs_storage(logs_dir: str = "logs") -> dict:
    """Permanently deletes all log files in logs/ to free disk space,
    leaving all screenshots completely intact."""
    deleted_files = 0
    freed_bytes = 0

    if os.path.exists(logs_dir):
        for item in os.listdir(logs_dir):
            p = os.path.join(logs_dir, item)
            try:
                if os.path.isdir(p):
                    for root, _, files in os.walk(p):
                        for f in files:
                            freed_bytes += os.path.getsize(os.path.join(root, f))
                            deleted_files += 1
                    shutil.rmtree(p, ignore_errors=True)
                else:
                    freed_bytes += os.path.getsize(p)
                    os.remove(p)
                    deleted_files += 1
            except Exception:
                pass

    return {
        "deleted_files": deleted_files,
        "freed_bytes": freed_bytes,
        "freed_mb": round(freed_bytes / (1024 * 1024), 2),
    }


def clear_all_storage(screenshots_dir: str = "screenshots", logs_dir: str = "logs") -> dict:
    """Permanently deletes all run folders in screenshots/ and log files in logs/
    to free up all application disk storage."""
    deleted_folders = 0
    deleted_files = 0
    freed_bytes = 0

    sc_res = clear_screenshots_storage(screenshots_dir)
    log_res = clear_logs_storage(logs_dir)

    return {
        "deleted_folders": sc_res["deleted_folders"],
        "deleted_files": sc_res["deleted_files"] + log_res["deleted_files"],
        "freed_bytes": sc_res["freed_bytes"] + log_res["freed_bytes"],
        "freed_mb": round((sc_res["freed_bytes"] + log_res["freed_bytes"]) / (1024 * 1024), 2),
    }
