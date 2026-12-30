"""
Maps each ActionType to its web_executor call, and runs a full TestCase.
Same pattern as the inherited step_library.py -- new ActionTypes need one
new branch here; new test cases need zero code changes.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import time

from . import web_executor as ui
from .interpreter import extract_process_parameters
from .models import ActionType, Step, TestCase, TestCaseResult, StepResult
from .value_resolver import resolve as resolve_value

logger = logging.getLogger(__name__)

_CONFIRM_STEP_WORDS = ("run", "ok", "param", "execute", "confirm", "submit", "apply")
_BOUNDARY_ACTIONS = (ActionType.NAVIGATE, ActionType.DOUBLE_CLICK, ActionType.LOGIN)


def _extract_step_param_dict(step: Step) -> dict[str, str]:
    """Extracts process parameter {name: value} pairs from a leaf step."""
    val = resolve_value(step.value) if step.value else ""
    target = step.target or ""
    raw = step.raw_text or ""

    params = (
        extract_process_parameters(val)
        or extract_process_parameters(raw)
        or extract_process_parameters(target)
    )
    if params:
        return {k: resolve_value(v) for k, v in params.items()}

    if step.action_type == ActionType.UPDATE_FIELD:
        if not val:
            quoted = re.search(r"['\"\u2018\u2019\u201c\u201d]([^'\"\u2018\u2019\u201c\u201d]+)['\"\u2018\u2019\u201c\u201d]", f"{raw} {target}")
            if quoted:
                val = quoted.group(1).strip()
                if target and quoted.group(0) in target:
                    target = target.replace(quoted.group(0), "").strip()
        if not val and ("=" in target or ":" in target):
            sep = "=" if "=" in target else ":"
            parts = target.split(sep, 1)
            target = parts[0].strip()
            val = resolve_value(parts[1].strip())
        clean_t = target.strip().strip("'\".").strip()
        clean_v = str(val or "").strip().strip("'\".").strip()
        if clean_t and clean_v:
            return {clean_t: clean_v}

    return {}


def _build_tc_timeline(tc: TestCase) -> list[dict]:
    """Flattens all steps and compound substeps in execution order for past/future lookaround."""
    timeline: list[dict] = []

    def _append_leaf(s: Step) -> None:
        timeline.append({
            "timeline_idx": len(timeline),
            "step_no": s.step_no,
            "action_type": s.action_type,
            "target": s.target or "",
            "value": resolve_value(s.value) if s.value else "",
            "raw_text": s.raw_text or "",
            "verify_process": s.verify_process or "",
            "params": _extract_step_param_dict(s),
        })

    for s in tc.steps:
        if s.substeps:
            for sub in s.substeps:
                _append_leaf(sub)
        else:
            _append_leaf(s)
    return timeline


def _is_confirm_step(entry: dict) -> bool:
    act = entry["action_type"]
    txt = f"{entry.get('target', '')} {entry.get('raw_text', '')}".lower()
    if act == ActionType.CONFIRM_POPUP:
        return True
    if act == ActionType.EXECUTE_PROCESS and not entry.get("params"):
        return True
    if act == ActionType.CLICK and any(w in txt for w in _CONFIRM_STEP_WORDS):
        return True
    return False


def _compute_step_scope_context(
    timeline: list[dict],
    current_idx: int,
    consumed_indices: set[int] | None = None,
) -> dict:
    """Computes past and future process/parameter context around timeline[current_idx]."""
    consumed = consumed_indices if consumed_indices is not None else set()
    future_param_steps: list[dict] = []
    past_param_steps: list[dict] = []
    has_upcoming_confirm_click = False
    has_upcoming_verify_step = False
    next_leaf_entry = timeline[current_idx + 1] if (0 <= current_idx + 1 < len(timeline)) else None
    has_immediate_verify_next = bool(
        next_leaf_entry is not None
        and next_leaf_entry["action_type"] in (ActionType.VERIFY_SUCCESS, ActionType.VERIFY_PROCESS)
    )

    # Scan forward up to the next navigation/process-switch boundary
    for j in range(current_idx + 1, len(timeline)):
        entry = timeline[j]
        act = entry["action_type"]
        if act in _BOUNDARY_ACTIONS:
            break
        if act in (ActionType.VERIFY_SUCCESS, ActionType.VERIFY_PROCESS):
            has_upcoming_verify_step = True
            break
        if act == ActionType.UPDATE_FIELD and entry["timeline_idx"] not in consumed:
            future_param_steps.append(entry)
        elif act == ActionType.EXECUTE_PROCESS and entry.get("params") and entry["timeline_idx"] not in consumed:
            future_param_steps.append(entry)
        elif _is_confirm_step(entry):
            if not future_param_steps:
                has_upcoming_confirm_click = True
            elif j == current_idx + 1:
                has_upcoming_confirm_click = True

    # Scan backward to the previous navigation/verification/boundary step for unconsumed past parameters
    for j in range(current_idx - 1, -1, -1):
        entry = timeline[j]
        act = entry["action_type"]
        if act in _BOUNDARY_ACTIONS or act in (ActionType.VERIFY_SUCCESS, ActionType.VERIFY_PROCESS):
            break
        if entry["timeline_idx"] in consumed:
            continue
        if act == ActionType.UPDATE_FIELD or (act == ActionType.EXECUTE_PROCESS and entry.get("params")):
            past_param_steps.insert(0, entry)

    return {
        "future_param_steps": future_param_steps,
        "past_param_steps": past_param_steps,
        "has_upcoming_parameter_step": bool(future_param_steps),
        "has_upcoming_confirm_click": has_upcoming_confirm_click,
        "has_upcoming_verify_step": has_upcoming_verify_step,
        "has_immediate_verify_next": has_immediate_verify_next,
    }


class RunContext:
    def __init__(self, page, profile: dict = None, base_url: str = "", username: str = "", password: str = "",
                 client: str = "", screenshot_dir: str = "screenshots", on_log=None, on_step_complete=None,
                 stop_checker=None):
        self.page = page
        self.profile = profile or {}
        self.base_url = base_url
        self.username = username
        self.password = password
        self.client = client
        self.screenshot_dir = screenshot_dir
        self.on_log = on_log
        self.on_step_complete = on_step_complete
        self.stop_checker = stop_checker
        self.logs: list[str] = []

    def is_stop_requested(self) -> bool:
        if self.stop_checker:
            try:
                return bool(self.stop_checker())
            except Exception:
                return False
        return False

    def log(self, message: str) -> None:
        logger.info(message)
        self.logs.append(message)
        if self.on_log:
            try:
                self.on_log(message)
            except Exception:
                pass


def _safe_take_screenshot(ctx: RunContext, target_path: str, label: str, wait_before_ms: int = 1000) -> str:
    """Captures a step or failure screenshot after a brief settle wait, with retry on transient errors."""
    if ctx.page is None or not target_path:
        return ""
    is_mock = hasattr(ctx.page, "_mock_return_value") or type(ctx.page).__name__ == "MagicMock"
    if wait_before_ms > 0 and not is_mock:
        try:
            if hasattr(ctx.page, "wait_for_timeout"):
                ctx.page.wait_for_timeout(wait_before_ms)
            else:
                time.sleep(wait_before_ms / 1000.0)
        except Exception:
            pass
    last_exc: Exception | None = None
    for attempt in range(2):
        try:
            shot = ui.take_screenshot(ctx.page, target_path)
            if shot and (is_mock or (os.path.exists(shot) and os.path.getsize(shot) > 0)):
                return shot
        except Exception as exc:
            last_exc = exc
        if attempt == 0 and not is_mock:
            try:
                if hasattr(ctx.page, "wait_for_timeout"):
                    ctx.page.wait_for_timeout(250)
                else:
                    time.sleep(0.25)
            except Exception:
                pass
    if last_exc is not None:
        logger.warning("Screenshot failed for %s: %s", label, last_exc)
        ctx.log(f"⚠️ Screenshot capture failed for {label}: {last_exc}")
    return ""


def _run_step(
    ctx: RunContext,
    step: Step,
    capture_screenshot: bool = True,
    next_step: Step | None = None,
    timeline: list[dict] | None = None,
    timeline_cursor: dict | None = None,
    consumed_indices: set[int] | None = None,
) -> StepResult:
    if consumed_indices is None:
        consumed_indices = set()

    has_upcoming_parameter_step = False
    has_upcoming_confirm_click = False
    has_upcoming_verify_step = False
    has_immediate_verify_next = False
    future_param_steps: list[dict] = []
    past_param_steps: list[dict] = []
    curr_timeline_idx: int | None = None

    if step.substeps:
        end_idx = (timeline_cursor["idx"] + len(step.substeps) - 1) if (timeline is not None and timeline_cursor is not None) else None
        if end_idx is not None:
            compound_scope = _compute_step_scope_context(timeline, end_idx, consumed_indices)
            has_upcoming_verify_step = compound_scope["has_upcoming_verify_step"]
            has_immediate_verify_next = compound_scope["has_immediate_verify_next"]
            has_upcoming_parameter_step = compound_scope["has_upcoming_parameter_step"]
        elif next_step is not None and next_step.action_type in (ActionType.VERIFY_SUCCESS, ActionType.VERIFY_PROCESS):
            has_upcoming_verify_step = True
            has_immediate_verify_next = True
    elif timeline is not None and timeline_cursor is not None:
        curr_timeline_idx = timeline_cursor["idx"]
        timeline_cursor["idx"] += 1
        scope_ctx = _compute_step_scope_context(timeline, curr_timeline_idx, consumed_indices)
        has_upcoming_parameter_step = scope_ctx["has_upcoming_parameter_step"]
        has_upcoming_confirm_click = scope_ctx["has_upcoming_confirm_click"]
        has_upcoming_verify_step = scope_ctx["has_upcoming_verify_step"]
        has_immediate_verify_next = scope_ctx["has_immediate_verify_next"]
        future_param_steps = scope_ctx["future_param_steps"]
        past_param_steps = scope_ctx["past_param_steps"]
    elif next_step is not None:
        if next_step.action_type == ActionType.UPDATE_FIELD:
            has_upcoming_parameter_step = True
            future_param_steps = [{
                "timeline_idx": -1,
                "step_no": next_step.step_no,
                "action_type": next_step.action_type,
                "target": next_step.target or "",
                "value": resolve_value(next_step.value) if next_step.value else "",
                "raw_text": next_step.raw_text or "",
                "params": _extract_step_param_dict(next_step),
            }]
        elif _is_confirm_step({
            "action_type": next_step.action_type,
            "target": next_step.target or "",
            "raw_text": next_step.raw_text or "",
            "params": _extract_step_param_dict(next_step),
        }):
            has_upcoming_confirm_click = True
        elif next_step.action_type in (ActionType.VERIFY_SUCCESS, ActionType.VERIFY_PROCESS):
            has_upcoming_verify_step = True
            has_immediate_verify_next = True
        elif next_step.action_type == ActionType.COMPOUND and next_step.substeps:
            has_upcoming_parameter_step = any(s.action_type == ActionType.UPDATE_FIELD for s in next_step.substeps)
            has_upcoming_verify_step = any(s.action_type in (ActionType.VERIFY_SUCCESS, ActionType.VERIFY_PROCESS) for s in next_step.substeps)
            has_immediate_verify_next = next_step.substeps[0].action_type in (ActionType.VERIFY_SUCCESS, ActionType.VERIFY_PROCESS)

    step_profile = dict(ctx.profile) if ctx.profile else {}
    step_profile["has_upcoming_parameter_step"] = has_upcoming_parameter_step
    step_profile["has_upcoming_confirm_click"] = has_upcoming_confirm_click
    step_profile["has_upcoming_verify_step"] = has_upcoming_verify_step
    step_profile["has_immediate_verify_next"] = has_immediate_verify_next
    step_profile["future_param_steps"] = future_param_steps
    step_profile["past_param_steps"] = past_param_steps
    step_profile["_consumed_param_indices"] = consumed_indices
    step_profile["_current_timeline_idx"] = curr_timeline_idx
    step_profile["raw_text"] = step.raw_text or ""
    step_profile["has_next_step"] = (next_step is not None)
    step_slug = f"step_{step.step_no}_{step.action_type.value.lower()}"
    used_shots = getattr(ctx, "_used_shot_paths", None)
    if used_shots is None:
        used_shots = set()
        ctx._used_shot_paths = used_shots
    default_target_path = os.path.join(ctx.screenshot_dir, f"{step_slug}.png")
    dup_i = 2
    while default_target_path in used_shots:
        default_target_path = os.path.join(ctx.screenshot_dir, f"{step_slug}_{dup_i}.png")
        dup_i += 1
    if capture_screenshot:
        used_shots.add(default_target_path)
    step_profile["screenshot_target_path"] = default_target_path
    if step.action_type in (ActionType.VERIFY_SUCCESS, ActionType.VERIFY_PROCESS):
        early_cache = getattr(ctx, "_early_verify_cache", None)
        if early_cache is not None:
            step_profile["_early_verify_cache"] = early_cache
            ctx._early_verify_cache = None
    elif step.action_type in (ActionType.CLICK, ActionType.CONFIRM_POPUP, ActionType.EXECUTE_PROCESS) and not step.substeps:
        ctx._early_verify_cache = None

    # If this step has sub-steps, execute each sub-step sequentially
    if step.substeps:
        ctx.log(f"▶ Step {step.step_no} [COMPOUND]: {step.raw_text} ({len(step.substeps)} sub-actions)")
        sub_details = []
        last_screenshot = ""
        last_tier = ""
        for idx, substep in enumerate(step.substeps, 1):
            sub_next = step.substeps[idx] if idx < len(step.substeps) else next_step
            ctx.log(f"   ⏳ Step {step.step_no}.{idx} [{substep.action_type.value}]: {substep.raw_text}")
            # Sub-steps run sequentially without taking intermediate screenshots;
            # a single final screenshot is captured once the compound action completes.
            sub_res = _run_step(
                ctx,
                substep,
                capture_screenshot=False,
                next_step=sub_next,
                timeline=timeline,
                timeline_cursor=timeline_cursor,
                consumed_indices=consumed_indices,
            )
            if sub_res.screenshot_path:
                last_screenshot = sub_res.screenshot_path
            last_tier = sub_res.locator_tier_used or last_tier
            sub_details.append(f"{step.step_no}.{idx} [{substep.action_type.value}]: {sub_res.status}")
            if sub_res.status != "OK":
                ctx.log(f"   ❌ Step {step.step_no}.{idx} [{substep.action_type.value}] — FAIL: {sub_res.detail}")
                if sub_res.screenshot_path and os.path.exists(sub_res.screenshot_path) and os.path.getsize(sub_res.screenshot_path) > 0:
                    last_screenshot = sub_res.screenshot_path
                else:
                    step_slug = f"step_{step.step_no}_fail"
                    target_path = os.path.join(ctx.screenshot_dir, f"{step_slug}.png")
                    last_screenshot = _safe_take_screenshot(ctx, target_path, f"Step {step.step_no} failure")
                return StepResult(
                    step_no=step.step_no,
                    action_type=step.action_type.value,
                    status="FAIL",
                    detail=f"Sub-step {step.step_no}.{idx} failed: {sub_res.detail}",
                    screenshot_path=last_screenshot,
                    locator_tier_used=last_tier,
                    raw_text=step.raw_text,
                    target=step.target,
                    value=step.value,
                )
            else:
                ctx.log(f"   ✅ Step {step.step_no}.{idx} [{substep.action_type.value}] — OK")

        # Capture a single final screenshot for every completed compound step
        if capture_screenshot and ctx.page is not None and not last_screenshot:
            step_slug = f"step_{step.step_no}_{step.action_type.value.lower()}"
            target_path = os.path.join(ctx.screenshot_dir, f"{step_slug}.png")
            shot = _safe_take_screenshot(ctx, target_path, f"Step {step.step_no} [{step.action_type.value}]")
            if shot:
                last_screenshot = shot

        ctx.log(f"✅ Step {step.step_no} [COMPOUND] — All sub-steps OK")
        return StepResult(
            step_no=step.step_no,
            action_type=step.action_type.value,
            status="OK",
            detail="; ".join(sub_details),
            screenshot_path=last_screenshot,
            locator_tier_used=last_tier,
            raw_text=step.raw_text,
            target=step.target,
            value=step.value,
        )

    detail = ""
    screenshot_path = ""
    tier = ""
    if ctx.is_stop_requested():
        raise InterruptedError("Testing stopped by user")

    # Dismiss any accidental 'Reset book' popup by clicking Cancel
    if ctx.page is not None:
        ui.dismiss_reset_book_dialog(ctx.page)

    if capture_screenshot:
        ctx.log(f"⏳ Step {step.step_no} [{step.action_type.value}]: {step.raw_text}")

    if step.action_type == ActionType.LOGIN:
        ui.login(ctx.page, ctx.base_url, ctx.username, ctx.password, step_profile)
    elif step.action_type == ActionType.NAVIGATE:
        ui.navigate(ctx.page, step.target, step_profile)
    elif step.action_type == ActionType.CLICK:
        tier = ui.click(ctx.page, step.target, step_profile, raw_text=step.raw_text)
    elif step.action_type == ActionType.DOUBLE_CLICK:
        tier = ui.double_click(ctx.page, step.target, step_profile)
    elif step.action_type == ActionType.SELECT:
        tier = ui.select_option(ctx.page, step.target, step_profile)
    elif step.action_type == ActionType.UPDATE_FIELD:
        val = resolve_value(step.value)
        target = step.target
        if not val:
            # Fallback: extract quoted value from raw_text or target if step.value was empty
            source_txt = (step.raw_text or "") + " " + (target or "")
            quoted = re.search(r"['\"\u2018\u2019\u201c\u201d]([^'\"\u2018\u2019\u201c\u201d]+)['\"\u2018\u2019\u201c\u201d]", source_txt)
            if quoted:
                val = quoted.group(1).strip()
                if target and quoted.group(0) in target:
                    target = target.replace(quoted.group(0), "").strip()
        if not val and ("=" in target or ":" in target):
            sep = "=" if "=" in target else ":"
            parts = target.split(sep, 1)
            target = parts[0].strip()
            val = resolve_value(parts[1].strip())
        ui.update_field(ctx.page, target, val, step_profile)
        if curr_timeline_idx is not None:
            consumed_indices.add(curr_timeline_idx)
    elif step.action_type == ActionType.CONFIRM_POPUP:
        ui.confirm_popup(ctx.page, step_profile, target=step.target)
    elif step.action_type == ActionType.SCREENSHOT:
        target_path = f"{ctx.screenshot_dir}/step_{step.step_no}.png"
        screenshot_path = ui.take_screenshot(ctx.page, target_path)
        detail = f"Saved screenshot to {screenshot_path}"
    elif step.action_type == ActionType.VERIFY_SUCCESS:
        ok, detail = ui.verify_success(
            ctx.page,
            step.target or "success",
            step_profile,
            log_callback=ctx.log,
            screenshot_path=default_target_path,
        )
        if not ok:
            err = AssertionError(detail)
            if step_profile.get("captured_screenshot"):
                err._captured_screenshot = step_profile["captured_screenshot"]
            raise err
        if step_profile.get("captured_screenshot"):
            screenshot_path = step_profile["captured_screenshot"]
    elif step.action_type == ActionType.VERIFY_CUBE_DATA:
        ok, detail = ui.verify_cube_data(ctx.page, step_profile)
        if not ok:
            raise AssertionError(detail)
    elif step.action_type == ActionType.EXECUTE_PROCESS:
        tier = ui.execute_process(ctx.page, step.target, step_profile, value=step.value, raw_text=step.raw_text)
        if step_profile.get("captured_screenshot"):
            screenshot_path = step_profile["captured_screenshot"]
    elif step.action_type == ActionType.VERIFY_PROCESS:
        ok, detail = ui.verify_success(
            ctx.page,
            step.target or "Process",
            step_profile,
            log_callback=ctx.log,
            screenshot_path=default_target_path,
        )
        if not ok:
            err = AssertionError(detail)
            if step_profile.get("captured_screenshot"):
                err._captured_screenshot = step_profile["captured_screenshot"]
            raise err
        if step_profile.get("captured_screenshot"):
            screenshot_path = step_profile["captured_screenshot"]
    elif step.action_type == ActionType.UNKNOWN:
        raise ValueError(
            f"Step {step.step_no} ('{step.raw_text}') was never interpreted -- "
            "resolve it in the Step Mapping Review screen before running."
        )
    else:
        raise ValueError(f"Unhandled ActionType: {step.action_type}")

    # Settle wait: wait for dashboard data, buttons, and views to load
    # If the step already captured the instant success screenshot (e.g. with popup/toast),
    # or if an upcoming verify step is queued to monitor the process, skip the long delay
    # so execution transitions immediately to verification before toasts can fade
    is_immediate_pre_verify = (
        step_profile.get("has_immediate_verify_next")
        and step.action_type in (ActionType.CLICK, ActionType.CONFIRM_POPUP, ActionType.EXECUTE_PROCESS)
        and not step_profile.get("has_upcoming_parameter_step")
        and not step_profile.get("has_upcoming_confirm_click")
    )
    settle_ms = step_profile.get("settle_wait_ms", 5000)
    if is_immediate_pre_verify:
        settle_ms = 0
    elif screenshot_path or step_profile.get("has_upcoming_verify_step"):
        settle_ms = 50
    elif step_profile.get("has_upcoming_parameter_step") or step_profile.get("has_upcoming_confirm_click"):
        settle_ms = min(settle_ms, 300)

    if ctx.page is not None and settle_ms > 0:
        is_mock = hasattr(ctx.page, "_mock_return_value") or type(ctx.page).__name__ == "MagicMock"
        if hasattr(ctx.page, "wait_for_timeout"):
            try:
                ctx.page.wait_for_timeout(settle_ms)
            except Exception:
                pass
        elif not is_mock:
            time.sleep(settle_ms / 1000.0)

    # Ensure any popup like 'Reset book' is canceled with Cancel before taking screenshot,
    # but do NOT dismiss an active success/error toast right before verification
    if ctx.page is not None and not screenshot_path and not is_immediate_pre_verify:
        ui.dismiss_reset_book_dialog(ctx.page)

    # Take screenshot for every step execution (skip 1s pre-wait right before verify so fast popups are never missed)
    if ctx.page is not None and is_immediate_pre_verify:
        if capture_screenshot and not screenshot_path:
            screenshot_path = _safe_take_screenshot(
                ctx,
                default_target_path,
                f"Step {step.step_no} [{step.action_type.value}]",
                wait_before_ms=0,
            )
        if hasattr(ui, "peek_process_popup_result"):
            early_res = ui.peek_process_popup_result(
                ctx.page,
                profile=step_profile,
                screenshot_path=screenshot_path or default_target_path,
            )
            if early_res:
                ctx._early_verify_cache = early_res
    elif capture_screenshot and ctx.page is not None and not screenshot_path:
        shot = _safe_take_screenshot(ctx, default_target_path, f"Step {step.step_no} [{step.action_type.value}]")
        if shot and not screenshot_path:
            screenshot_path = shot

    if capture_screenshot:
        ctx.log(f"✅ Step {step.step_no} [{step.action_type.value}] — OK" + (f" (Tier: {tier})" if tier else ""))
    return StepResult(
        step_no=step.step_no,
        action_type=step.action_type.value,
        status="OK",
        detail=detail,
        screenshot_path=screenshot_path,
        locator_tier_used=tier,
        raw_text=step.raw_text,
        target=step.target,
        value=step.value,
    )


def run_test_case(tc: TestCase, ctx: RunContext, is_subsequent: bool = False) -> TestCaseResult:
    result = TestCaseResult(test_case=tc.name, client=ctx.client)
    start = time.monotonic()
    tc_start_log_idx = len(ctx.logs)
    step = None
    completed_cleanly = False
    ctx.log(f"▶ [{tc.name}] Starting execution ({len(tc.steps)} steps)...")
    try:
        # Recover automatically if an enterprise session expired between test cases
        if is_subsequent and ctx.page is not None and hasattr(ui, "recover_session_if_expired"):
            try:
                if ui.recover_session_if_expired(ctx.page, ctx.base_url, ctx.username, ctx.password, ctx.profile):
                    ctx.log("  🔐 Recovered expired session cleanly via re-authentication.")
            except Exception as rec_exc:
                ctx.log(f"  ⚠️ Session recovery warning: {rec_exc}")

        # If this is a subsequent test case and page is already active, return to the home screen
        # by clicking 'IBM Planning Analytics' at the top left corner (or navigating to base_url)
        if is_subsequent and ctx.page is not None and ctx.page.url != "about:blank":
            try:
                ctx.log("  ↺ Returning to Home screen (IBM Planning Analytics)...")
                ui.return_to_home(ctx.page, ctx.base_url, ctx.profile)
            except Exception as e:
                logger.warning("Could not return to home before running %s: %s", tc.name, e)

        # If the browser has not navigated yet and first step is not a dedicated login step,
        # open the target base_url so subsequent actions execute against the live app
        if ctx.page is not None and ctx.base_url and ctx.page.url == "about:blank":
            first_step = tc.steps[0] if tc.steps else None
            if not first_step or first_step.action_type != ActionType.LOGIN:
                timeout_ms = ctx.profile.get("default_timeout_ms", 8000) if ctx.profile else 8000
                ctx.log(f"  🌐 Opening base application URL: {ctx.base_url}")
                ctx.page.goto(ctx.base_url, wait_until="domcontentloaded", timeout=timeout_ms * 2)

        timeline = _build_tc_timeline(tc)
        timeline_cursor = {"idx": 0}
        consumed_indices: set[int] = set()

        for idx, step in enumerate(tc.steps):
            if ctx.is_stop_requested():
                ctx.log(f"🛑 Testing stopped by user before Step {step.step_no}.")
                result.status = "STOPPED"
                result.error = "Testing stopped by user"
                break
            next_step = tc.steps[idx + 1] if idx + 1 < len(tc.steps) else None
            step_res = _run_step(
                ctx,
                step,
                next_step=next_step,
                timeline=timeline,
                timeline_cursor=timeline_cursor,
                consumed_indices=consumed_indices,
            )
            result.step_results.append(step_res)
            if step_res.screenshot_path:
                result.screenshots.append(step_res.screenshot_path)
            if ctx.on_step_complete:
                try:
                    ctx.on_step_complete(step_res)
                except Exception:
                    pass
            if ctx.is_stop_requested():
                ctx.log(f"🛑 Testing stopped by user after Step {step.step_no}.")
                result.status = "STOPPED"
                result.error = "Testing stopped by user"
                break

        if result.status != "STOPPED" and result.status != "FAIL":
            result.status = "PASS"
            if result.screenshots:
                result.screenshot_path = result.screenshots[-1]
        completed_cleanly = True
    except Exception as exc:
        completed_cleanly = True
        if ctx.is_stop_requested():
            result.status = "STOPPED"
            result.error = "Testing stopped by user"
            ctx.log(f"🛑 [{tc.name}] Testing stopped by user during Step {step.step_no if step else 0}.")
        else:
            result.status = "FAIL"
            result.error = str(exc)
            ctx.log(f"❌ [{tc.name}] FAILED on Step {step.step_no if step else 0}: {exc}")
            fail_path = ""
            captured_err_shot = getattr(exc, "_captured_screenshot", "")
            fail_candidate = f"{ctx.screenshot_dir}/failures/{tc.name.replace(' ', '_')}.png"
            if captured_err_shot and os.path.exists(captured_err_shot) and os.path.getsize(captured_err_shot) > 0:
                try:
                    os.makedirs(os.path.dirname(fail_candidate), exist_ok=True)
                    shutil.copyfile(captured_err_shot, fail_candidate)
                    fail_path = fail_candidate
                except Exception:
                    fail_path = captured_err_shot
            elif ctx.page is not None:
                fail_path = _safe_take_screenshot(ctx, fail_candidate, f"{tc.name} failure")
            if fail_path:
                result.screenshot_path = fail_path
                result.screenshots.append(fail_path)
            fail_step = StepResult(
                step_no=step.step_no if step else 0,
                action_type=step.action_type.value if step else "UNKNOWN",
                status="FAIL",
                detail=str(exc),
                screenshot_path=fail_path,
                raw_text=step.raw_text if step else "",
                target=step.target if step else "",
                value=step.value if step else "",
            )
            result.step_results.append(fail_step)
            if ctx.on_step_complete:
                try:
                    ctx.on_step_complete(fail_step)
                except Exception:
                    pass
    finally:
        if not completed_cleanly and result.status == "PASS":
            if ctx.is_stop_requested():
                result.status = "STOPPED"
                result.error = result.error or "Testing stopped by user"
            else:
                result.status = "FAIL"
                result.error = result.error or "Execution interrupted unexpectedly before completion"
        result.duration_seconds = round(time.monotonic() - start, 2)
        flag = "✅" if result.status == "PASS" else ("🛑" if result.status == "STOPPED" else "❌")
        ctx.log(f"🏁 {flag} [{tc.name}] Completed: {result.status} in {result.duration_seconds}s")
        result.logs = list(ctx.logs[tc_start_log_idx:])
        if ctx.screenshot_dir and os.path.exists(ctx.screenshot_dir):
            try:
                tc_log_file = os.path.join(ctx.screenshot_dir, "test_case.log")
                with open(tc_log_file, "w", encoding="utf-8") as f:
                    f.write("\n".join(result.logs) + "\n")
                result.log_file_path = tc_log_file
            except Exception:
                pass
    return result
