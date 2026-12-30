"""
Writes results back into a COPY of the original workbook's layout (so QA
sees results in the exact sheet shape they already know), plus a separate
diagnostic report with the full step trail and screenshot paths.
"""
import openpyxl
from openpyxl.styles import Font, PatternFill

from core.models import TestCaseResult


def write_back_to_original(original_path: str, out_path: str, results: list[TestCaseResult]) -> None:
    wb = openpyxl.load_workbook(original_path)
    ws = wb.active

    header_row = None
    for r in range(1, min(ws.max_row, 30) + 1):
        vals = [str(ws.cell(row=r, column=c).value or "").strip().lower() for c in range(1, ws.max_column + 1)]
        if "testcase name" in vals and "step no" in vals:
            header_row = r
            break
    if header_row is None:
        raise ValueError("Could not find header row in original workbook for write-back")

    name_col = None
    for c in range(1, ws.max_column + 1):
        if str(ws.cell(row=header_row, column=c).value or "").strip().lower() == "testcase name":
            name_col = c
            break

    status_col = ws.max_column + 1
    ws.cell(row=header_row, column=status_col, value="Status").font = Font(bold=True)

    results_queues: dict[str, list[TestCaseResult]] = {}
    for res_item in results:
        results_queues.setdefault(res_item.test_case, []).append(res_item)
    current_status = None
    green = PatternFill(start_color="C6EFCE", end_color="C6EFCE", fill_type="solid")
    red = PatternFill(start_color="FFC7CE", end_color="FFC7CE", fill_type="solid")
    gray = PatternFill(start_color="D9D9D9", end_color="D9D9D9", fill_type="solid")

    for r in range(header_row + 1, ws.max_row + 1):
        name = ws.cell(row=r, column=name_col).value
        if name:
            q = results_queues.get(str(name).strip())
            res = q.pop(0) if q else None
            current_status = res.status if res else "NOT RUN"
        cell = ws.cell(row=r, column=status_col, value=current_status)
        cell.fill = {"PASS": green, "FAIL": red}.get(current_status, gray)

    wb.save(out_path)


def write_diagnostic_report(results: list[TestCaseResult], out_path: str) -> None:
    import os
    from openpyxl.drawing.image import Image

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Diagnostics & Screenshots"
    headers = ["Test Case", "Status", "Duration (s)", "Step No", "Action", "Step Status",
               "Locator Tier", "Detail/Error", "Screenshot Image", "Screenshot Path"]
    for c, h in enumerate(headers, start=1):
        ws.cell(row=1, column=c, value=h).font = Font(bold=True)

    r = 2
    for tc in results:
        if not tc.step_results:
            ws.cell(row=r, column=1, value=tc.test_case)
            ws.cell(row=r, column=2, value=tc.status)
            ws.cell(row=r, column=8, value=tc.error)
            r += 1
            continue
        for step in tc.step_results:
            ws.cell(row=r, column=1, value=tc.test_case)
            ws.cell(row=r, column=2, value=tc.status)
            ws.cell(row=r, column=3, value=tc.duration_seconds)
            ws.cell(row=r, column=4, value=step.step_no)
            ws.cell(row=r, column=5, value=step.action_type)
            ws.cell(row=r, column=6, value=step.status)
            ws.cell(row=r, column=7, value=step.locator_tier_used)
            ws.cell(row=r, column=8, value=step.detail)
            ws.cell(row=r, column=10, value=step.screenshot_path)

            if step.screenshot_path and os.path.exists(step.screenshot_path):
                try:
                    img = Image(step.screenshot_path)
                    img.width = 160
                    img.height = 90
                    ws.add_image(img, f"I{r}")
                    ws.row_dimensions[r].height = 72
                except Exception:
                    ws.cell(row=r, column=9, value="[Image Error]")

            r += 1

    for col, width in zip("ABCDEFGHIJ", [30, 10, 12, 8, 15, 10, 18, 45, 24, 40]):
        ws.column_dimensions[col].width = width

    wb.save(out_path)


def create_screenshots_zip(results: list[TestCaseResult], zip_out_path: str, log_file_path: str | None = None) -> str:
    import os
    import zipfile

    with zipfile.ZipFile(zip_out_path, "w", zipfile.ZIP_DEFLATED) as zf:
        # Include overall suite execution log if available
        actual_log = log_file_path
        if not actual_log or not os.path.exists(actual_log):
            default_log = os.path.join("logs", "latest_execution.log")
            if os.path.exists(default_log):
                actual_log = default_log
        if actual_log and os.path.exists(actual_log):
            zf.write(actual_log, arcname="Live_Execution_Logs.log")

        seen_tc_dirs: dict[str, int] = {}
        seen_arc_names: set[str] = set()

        def _unique_arc(candidate: str) -> str:
            if candidate not in seen_arc_names:
                seen_arc_names.add(candidate)
                return candidate
            base, ext = os.path.splitext(candidate)
            idx = 2
            while f"{base}_{idx}{ext}" in seen_arc_names:
                idx += 1
            unique_name = f"{base}_{idx}{ext}"
            seen_arc_names.add(unique_name)
            return unique_name

        for tc in results:
            base_clean = "".join(c if c.isalnum() or c in ("_", "-") else "_" for c in tc.test_case) or "TestCase"
            tc_ord = seen_tc_dirs.get(base_clean, 0) + 1
            seen_tc_dirs[base_clean] = tc_ord
            tc_clean = base_clean if tc_ord == 1 else f"{base_clean}__{tc_ord}"
            # Include individual test case log file if generated
            if getattr(tc, "log_file_path", None) and os.path.exists(tc.log_file_path):
                zf.write(tc.log_file_path, arcname=_unique_arc(f"{tc_clean}/test_case.log"))
            for step in tc.step_results:
                if step.screenshot_path and os.path.exists(step.screenshot_path):
                    arc_name = _unique_arc(f"{tc_clean}/Step_{step.step_no}_{step.action_type}_{step.status}.png")
                    zf.write(step.screenshot_path, arcname=arc_name)
            if tc.screenshot_path and os.path.exists(tc.screenshot_path):
                arc_name = _unique_arc(f"{tc_clean}/FAILURE_{tc_clean}.png")
                zf.write(tc.screenshot_path, arcname=arc_name)
    return zip_out_path
