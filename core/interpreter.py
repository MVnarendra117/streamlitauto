"""
Converts a free-text QA sentence into a structured Step(action_type, target,
value) -- WITHOUT any AI/LLM call. Pure deterministic pattern matching, so
it is auditable and safe for sensitive/financial data.

Three tiers, checked in order:
  Tier 0 -- override cache: an exact raw_text this app has seen corrected
            before (via the human review UI). Confidence 1.0.
  Tier 1 -- keyword/regex rules below. Confidence 0.6-0.95 depending on how
            exact the match was.
  Tier 2 -- no rule matched -> ActionType.UNKNOWN, confidence 0.0. This step
            is *always* routed to human review before a run; it is never
            silently guessed.

This intentionally has NO learning/AI component. The only thing that
"adapts over time" is the override cache -- a plain JSON dictionary a human
populated, not a model.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import asdict

from .models import ActionType, Step

_OVERRIDE_DIR = os.path.join(os.path.dirname(__file__), "..", "overrides")


def _override_path(app_profile: str) -> str:
    os.makedirs(_OVERRIDE_DIR, exist_ok=True)
    safe = re.sub(r"[^a-zA-Z0-9_-]", "_", app_profile)
    return os.path.join(_OVERRIDE_DIR, f"{safe}.json")


def load_overrides(app_profile: str) -> dict:
    path = _override_path(app_profile)
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError, ValueError):
        return {}


def save_override(app_profile: str, raw_text: str, action_type: ActionType, target: str, value: str = "") -> None:
    data = load_overrides(app_profile)
    data[raw_text.strip().lower()] = {
        "action_type": action_type.value,
        "target": target,
        "value": value,
    }
    with open(_override_path(app_profile), "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def clear_overrides(app_profile: str | None = None) -> None:
    """Wipes saved overrides so the next workbook upload or session starts completely fresh."""
    if app_profile is not None:
        with open(_override_path(app_profile), "w", encoding="utf-8") as f:
            json.dump({}, f, indent=2)
        return
    if not os.path.isdir(_OVERRIDE_DIR):
        return
    for fname in os.listdir(_OVERRIDE_DIR):
        if fname.endswith(".json"):
            fpath = os.path.join(_OVERRIDE_DIR, fname)
            if fname == "default.json":
                with open(fpath, "w", encoding="utf-8") as f:
                    json.dump({}, f, indent=2)
            else:
                try:
                    os.remove(fpath)
                except OSError:
                    with open(fpath, "w", encoding="utf-8") as f:
                        json.dump({}, f, indent=2)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# FIX F2: trailing role-words that QA testers commonly append to targets.
# Stripped after extraction so "Save button" becomes "Save".
_ROLE_WORD_RE = re.compile(
    r"\s+(?:button|icon|link|tab|menu(?:\s*item)?|item|option|checkbox|"
    r"radio|field|label|dropdown|toggle|chip|element|control|widget|"
    r"switch|selector|picker|input|image|img|logo|badge|tag|banner|"
    r"header|footer|section|panel|card|tile|box|area|region|bar|"
    r"toolbar|nav(?:bar)?|sidebar|modal|dialog|popup|tooltip|overlay)s?\s*$",
    re.IGNORECASE,
)


def _clean_target(raw_target: str) -> str:
    """Strip trailing role-words and punctuation from extracted targets."""
    t = raw_target.strip().strip("'\".").strip()
    t = _ROLE_WORD_RE.sub("", t).strip()
    return t


def extract_process_parameters(text: str) -> dict[str, str]:
    """Extracts TurboIntegrator process parameter names and values from free-form text.
    Handles curly quotes, standard quotes, key-value syntax (= or :), and comma-separated lists.
    Examples:
        'Input in pFromMonth ‘Mar-26’, pToMonth ‘Sep-26’ and click Run' -> {'pFromMonth': 'Mar-26', 'pToMonth': 'Sep-26'}
        'pFromMonth=Mar-26, pToMonth=Sep-26' -> {'pFromMonth': 'Mar-26', 'pToMonth': 'Sep-26'}
        'Input parameters pFromMonth \"Mar-26\" and run' -> {'pFromMonth': 'Mar-26'}
    """
    if not text:
        return {}
    normalized = (
        text.replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("`", "'")
    )
    pattern = re.compile(
        r"(?:^|[\s,;])"
        r"(?P<name>[a-zA-Z_][a-zA-Z0-9_]*)"
        r"(?:\s*[:=]\s*(?:['\"](?P<val1>[^'\"]+)['\"]|(?P<val2>[^\s,;]+))|"
        r"\s+['\"](?P<val3>[^'\"]+)['\"])",
        re.IGNORECASE,
    )
    stop_words = {
        "input", "in", "and", "click", "run", "the", "to", "with", "on", "for",
        "set", "enter", "parameters", "parameter", "ti", "process", "select"
    }
    params: dict[str, str] = {}
    for m in pattern.finditer(normalized):
        name = m.group("name").strip()
        val = m.group("val1") or m.group("val2") or m.group("val3") or ""
        val = val.strip()
        if name.lower() in stop_words or val.lower() in stop_words:
            continue
        if val:
            params[name] = val
    return params


# ---------------------------------------------------------------------------
# Tier 1 rules. Each is (compiled_regex, handler). Order matters -- first
# match wins, so more specific patterns are listed before generic ones.
# ---------------------------------------------------------------------------

def _r(pattern: str) -> re.Pattern:
    return re.compile(pattern, re.IGNORECASE)


def _rule_login(m: re.Match, text: str) -> dict:
    return {"action_type": ActionType.LOGIN, "target": "", "value": "", "confidence": 0.95}


def _rule_navigate(m: re.Match, text: str) -> dict:
    # FIX F1: "open" is now included as a navigation verb
    path = re.sub(
        r"^\s*(?:navigate\s*(?:to\s*screen|to)?|go\s*to|browse\s*to|open\s*(?:the\s+)?(?:screen|page|module|section|view|report|dashboard)?|navigate|go)\s*",
        "", text, flags=re.IGNORECASE
    ).strip()
    path = re.sub(r"^(?:>>|>|:|\->|-|–|—|\s)+", "", path).strip().rstrip(".").strip()
    return {"action_type": ActionType.NAVIGATE, "target": path, "value": "", "confidence": 0.9}


def _rule_click(m: re.Match, text: str) -> dict:
    raw_target = m.group("target").strip().strip("'\".").strip()
    target = _clean_target(raw_target)
    return {"action_type": ActionType.CLICK, "target": target, "value": "", "confidence": 0.85}


def _rule_double_click(m: re.Match, text: str) -> dict:
    target = m.group("target").strip().strip("'\".").strip()
    target = _clean_target(target)
    return {"action_type": ActionType.DOUBLE_CLICK, "target": target, "value": "", "confidence": 0.9}


def _rule_select(m: re.Match, text: str) -> dict:
    target = m.group("target").strip().strip("'\".").strip()
    # FIX F2: strip trailing role-words
    target = _clean_target(target)
    return {"action_type": ActionType.SELECT, "target": target, "value": "", "confidence": 0.8}


def _rule_update_field(m: re.Match, text: str) -> dict:
    field = _clean_target(m.group("field"))
    value = m.group("value").strip().strip("'\".")
    return {"action_type": ActionType.UPDATE_FIELD, "target": field, "value": value, "confidence": 0.85}


def _rule_confirm(m: re.Match, text: str) -> dict:
    return {"action_type": ActionType.CONFIRM_POPUP, "target": "", "value": "", "confidence": 0.85}


def _rule_verify_success(m: re.Match, text: str, expected_result_text: str = "") -> dict:
    # FIX F4: check for quoted text first, then expected_result_text from Excel, then "complete" or "success"
    quoted = re.search(r"['\"]([^'\"]+)['\"]", text)
    if quoted:
        expected = quoted.group(1)
    elif expected_result_text and expected_result_text.strip():
        expected = expected_result_text.strip()
    elif re.search(r"\bcomplete\b|\bcompleted\b", text, re.IGNORECASE):
        expected = "complete"
    else:
        expected = "success"
    return {"action_type": ActionType.VERIFY_SUCCESS, "target": _clean_target(expected) or "success", "value": "", "confidence": 0.95}


def _rule_verify_cube_data(m: re.Match, text: str) -> dict:
    """Classifies steps that verify cube/grid data contains non-zero values."""
    return {"action_type": ActionType.VERIFY_CUBE_DATA, "target": "", "value": "", "confidence": 0.9}


def _rule_execute_process(m: re.Match, text: str) -> dict:
    target = m.group("target").strip().strip("'\".").strip()
    target = _clean_target(target)
    return {"action_type": ActionType.EXECUTE_PROCESS, "target": target, "value": "", "confidence": 0.85}


def _rule_input_process_parameters(m: re.Match, text: str) -> dict:
    params = extract_process_parameters(text)
    if len(params) == 1:
        k, v = next(iter(params.items()))
        target_str = k
        val_str = v
    elif params:
        target_str = ", ".join(params.keys())
        val_str = ", ".join(f"{k}='{v}'" for k, v in params.items())
    else:
        target_str = "Run"
        val_str = ""
    return {
        "action_type": ActionType.UPDATE_FIELD,
        "target": target_str,
        "value": val_str,
        "confidence": 0.95,
        "source": "rule:_rule_input_process_parameters",
    }


def _rule_screenshot(m: re.Match, text: str) -> dict:
    return {"action_type": ActionType.SCREENSHOT, "target": "", "value": "", "confidence": 0.9}


# FIX F1: Navigate rules now include "open" and are placed BEFORE the greedy
# click rule. More specific patterns first.
_RULES: list[tuple[re.Pattern, callable]] = [
    (_r(r"^\s*log\s*in|^\s*sign\s*in|^\s*login\b"), _rule_login),
    # Navigate: explicit verbs -- checked before click
    (_r(r"^\s*(?:navigate\s*(?:to\s*screen|to)?|go\s*to|browse\s*to|open\s*screen)\s*(?:[:>\-–—]+|\s+)\s*(?P<path>.+)$|^\s*(?:navigate|go|browse)\s+(?P<path2>.+)$"), _rule_navigate),
    # Navigate: "open" as navigation (e.g. "Open the Report", "Open Reports page")
    (_r(r"^\s*open\s+(?:the\s+)?(?P<path>.+?)(?:\s+(?:page|screen|view|module|section|report|dashboard))?s?\s*$"), _rule_navigate),
    # Confirm popup -- before click to prevent "click OK on popup" matching click
    (_r(r"confirm|accept\s+the\s+popup|click\s+(?:ok|yes)\s+(?:on\s+)?(?:the\s+)?pop\s*up|dismiss\s+alert|popup\s+ok"), _rule_confirm),
    # Select/Click Tab: e.g. "Select Data_Add tab", "Click Data_Add tab", "Switch to Data_Add tab"
    (_r(r"^(?:select|choose|pick|click|switch\s+to)\s+(?:the\s+)?(?P<target>.+?)\s+tab$"), lambda m, t: {"action_type": ActionType.CLICK, "target": _clean_target(m.group("target")), "value": "", "confidence": 0.95, "source": "rule:_rule_tab"}),
    # Select from dropdown / parameter container (preserve "<option> in/from <container>" for web_executor)
    (_r(r"^(?:select|choose|pick)\s+(?:option\s+)?(?P<target>.+?\s+(?:from|in)\s+.+)$"), _rule_select),
    (_r(r"^(?:select|choose|pick)\s+(?:option\s+)?(?P<target>.+)$"), _rule_select),
    # Direct Dimension ( Member ) pattern without explicit verb (e.g. "NBK_Hour(01)", "NKB_Date ( 2026-01-01 )")
    (_r(r"^(?P<target>[a-zA-Z0-9_.\-\s]+\s*\(\s*[^)]+\s*\))$"), _rule_select),
    # TI Process Parameters and Run: e.g. "Input in pFromMonth ‘Mar-26’, pToMonth ‘Sep-26’ and click Run"
    (_r(r"^(?:input|enter|set|fill)\s+(?:in\s+|parameters?\s+in\s+|parameters?\s+)?(?P<params>[a-zA-Z_][a-zA-Z0-9_]*\s*['\"\u2018\u2019\u201c\u201d:=].+?)\s+and\s+(?:click\s+(?:on\s+)?)?run[\s.]*$|^(?:input|enter|set|fill)\s+(?:in\s+|parameters?\s+in\s+|parameters?\s+)(?P<params2>[a-zA-Z_][a-zA-Z0-9_]*\s*['\"\u2018\u2019\u201c\u201d:=].+)$"), _rule_input_process_parameters),
    # Update field (verb + in/into/to + field + quoted_value): e.g. "Input in Enter Cube Name'NBK_Rates'", "Input in Enter Cube Name 'NBK_Rates'", "Enter in Field 'Value'"
    (_r(r"^(?:input|enter|type|fill|set)\s+(?:in\s+|into\s+|to\s+)?(?P<field>[^'\"\u2018\u2019\u201c\u201d]+?)\s*[:=]?\s*['\"\u2018\u2019\u201c\u201d](?P<value>[^'\"\u2018\u2019\u201c\u201d]+)['\"\u2018\u2019\u201c\u201d]\s*$"),
     lambda m, t: {"action_type": ActionType.UPDATE_FIELD, "target": _clean_target(m.group("field")), "value": m.group("value").strip().strip("'\". "), "confidence": 0.9, "source": "rule:_rule_update_field_quoted"}),
    # Update field (value-into-field): e.g. "Enter 'Widget A' into Item Name field"
    (_r(r"^(?:enter|type|input|fill)\s+(?P<value>['\"][^'\"]+['\"]|\S+)\s+(?:into|in|to)\s+(?:the\s+)?(?P<field>.+)$"), lambda m, t: {"action_type": ActionType.UPDATE_FIELD, "target": _clean_target(m.group("field")), "value": m.group("value").strip().strip("'\". "), "confidence": 0.85, "source": "rule:_rule_update_field_reverse"}),
    # Update field (field-to-value): e.g. "Update Item Name with 'Widget A'", "Set Status to Active"
    (_r(r"^(?:update|enter|set|fill|type|input)\s+(?:the\s+)?(?P<field>.+?)\s+(?:to|with|as)\s+(?P<value>.+)$"), _rule_update_field),
    # Checkbox / toggle parameters: e.g. "Check pClearTarget", "Uncheck pClearTarget", "Tick Overwrite checkbox"
    (_r(r"^(?:uncheck|untick)\s+(?:the\s+)?(?P<field>.+?)(?:\s+(?:checkbox|check\s*box|toggle|switch))?[\s.]*$"),
     lambda m, t: {"action_type": ActionType.UPDATE_FIELD, "target": _clean_target(m.group("field")), "value": "false", "confidence": 0.9, "source": "rule:_rule_uncheck"}),
    (_r(r"^(?:check|tick)\s+(?:the\s+)?(?P<field>(?:(?-i:p[A-Z_][A-Za-z0-9_]*)|.*?\b(?:checkbox|check\s*box|toggle|switch)\b.*?))[\s.]*$"),
     lambda m, t: {"action_type": ActionType.UPDATE_FIELD, "target": _clean_target(re.sub(r"\s+(?:checkbox|check\s*box|toggle|switch)\s*$", "", m.group("field"), flags=re.IGNORECASE)), "value": "true", "confidence": 0.9, "source": "rule:_rule_check"}),
    # Double-click -- must be before generic click
    (_r(r"^(?:double\s*[- ]?click|dblclick|doubleclick)\s*(?:on\s+the|on|the|button|link|tab|icon|node|item)?\s*[:>\->]*\s*(?P<target>.+)$"), _rule_double_click),
    # Execute process: e.g. "Run NBK_Cube_Daily_Change", "Run the TI process", "Execute process Load_Data"
    (_r(r"^(?:run|execute)\s*(?:the\s+)?(?:ti\s+)?(?:process\s+)?[:>\->]*\s*(?P<target>.+)$"), _rule_execute_process),
    # Click -- the greedy catch-all, placed AFTER navigate and confirm
    (_r(r"^(?:click|tap|press|hit)\s*(?:on\s+the|on|the|button|link|tab|icon)?\s*[:>\->]*\s*(?P<target>.+)$"), _rule_click),
    # Verify cube/grid data -- must be BEFORE generic verify to catch "verify cube data" specifically
    (_r(r"(?:verify|check|validate)\s+(?:the\s+)?(?:cube|grid)\s*(?:data|view\s*data|values?)|(?:cube|grid)\s*data\s+(?:is\s+)?(?:populated|loaded|present|available)|(?:verify|check|validate)\s+(?:the\s+)?data\s+in\s+(?:the\s+)?(?:cube|grid)"), _rule_verify_cube_data),
    # Verify
    (_r(r"verify|check|should\s+see|\bsee\b|expect|validate|assert|complete\s+pop\s*up|complete\s+popup"), _rule_verify_success),
    # Screenshot
    (_r(r"screenshot|capture\s+(?:the\s+)?screen|take\s+(?:a\s+)?screenshot"), _rule_screenshot),
]


def _alias(m: re.Match, primary: str, fallback: str) -> re.Match:
    # regex groups from alternation may land in either named group; normalize
    class _Wrap:
        def __init__(self, mm):
            self._mm = mm
        def group(self, name):
            try:
                v = self._mm.group(primary)
            except IndexError:
                v = None
            if v:
                return v
            return self._mm.group(fallback)
    return _Wrap(m)


def _extract_dynamic_target(text: str, action_type: ActionType, expected_result_text: str = "") -> str:
    """Dynamically extracts the target from text based on the mapped action type.
    Ensures that when a user updates test case parameters or dimensions in Excel,
    the fresh values are extracted instead of being locked to stale override values."""
    t = text.strip()
    if action_type == ActionType.SELECT:
        m = re.search(r"^(?:select|choose|pick)\s+(?:option\s+)?(?P<target>.+)$", t, re.IGNORECASE)
        if m:
            return _clean_target(m.group("target"))
        m_paren = re.search(r"^(?P<target>[a-zA-Z0-9_.\-\s]+\s*\(\s*[^)]+\s*\))$", t)
        if m_paren:
            return _clean_target(m_paren.group("target"))
        m_any_paren = re.search(r"([a-zA-Z0-9_.\-\s]+\s*\([^)]+\))", t)
        if m_any_paren:
            return _clean_target(m_any_paren.group(1))
    elif action_type == ActionType.NAVIGATE:
        m = re.search(r"^(?:navigate\s*(?:to\s*screen|to)?|go\s*to|browse\s*to|open\s*(?:the\s+)?(?:screen|page|module|section|view|report|dashboard)?|navigate|go)\s*(?:[:>\-–—]+|\s+)?(?P<path>.+)$", t, re.IGNORECASE)
        if m:
            return m.group("path").strip().rstrip(".").strip()
        if ">>" in t or "->" in t:
            return t
        if re.search(r"^cube:\s*(.+)$", t, re.IGNORECASE):
            return re.sub(r"^cube:\s*", "", t, flags=re.IGNORECASE).strip()
    elif action_type == ActionType.EXECUTE_PROCESS:
        params = extract_process_parameters(t)
        if params:
            return "Run"
        m = re.search(r"^(?:run|execute)\s*(?:the\s+)?(?:ti\s+)?(?:process\s+)?[:>\->]*\s*(?P<target>.+)$", t, re.IGNORECASE)
        if m:
            return _clean_target(m.group("target"))
    elif action_type == ActionType.UPDATE_FIELD:
        m_un = re.search(r"^(?:uncheck|untick)\s+(?:the\s+)?(?P<field>.+?)(?:\s+(?:checkbox|check\s*box|toggle|switch))?[\s.]*$", t, re.IGNORECASE)
        if m_un:
            return _clean_target(m_un.group("field"))
        m_chk = re.search(r"^(?:check|tick)\s+(?:the\s+)?(?P<field>(?:(?-i:p[A-Z_][A-Za-z0-9_]*)|.*?\b(?:checkbox|check\s*box|toggle|switch)\b.*?))[\s.]*$", t, re.IGNORECASE)
        if m_chk:
            return _clean_target(re.sub(r"\s+(?:checkbox|check\s*box|toggle|switch)\s*$", "", m_chk.group("field"), flags=re.IGNORECASE))
        m = re.search(r"^(?:input|enter|type|fill|set)\s+(?:in\s+|into\s+|to\s+)?(?P<field>[^'\"\u2018\u2019\u201c\u201d]+?)\s*[:=]?\s*['\"\u2018\u2019\u201c\u201d](?P<value>[^'\"\u2018\u2019\u201c\u201d]+)['\"\u2018\u2019\u201c\u201d]\s*$", t, re.IGNORECASE)
        if m:
            return _clean_target(m.group("field"))
        m_rev = re.search(r"^(?:enter|type|input|fill)\s+(?P<value>['\"][^'\"]+['\"]|\S+)\s+(?:into|in|to)\s+(?:the\s+)?(?P<field>.+)$", t, re.IGNORECASE)
        if m_rev:
            return _clean_target(m_rev.group("field"))
        m_upd = re.search(r"^(?:update|enter|set|fill|type|input)\s+(?:the\s+)?(?P<field>.+?)\s+(?:to|with|as)\s+(?P<value>.+)$", t, re.IGNORECASE)
        if m_upd:
            return _clean_target(m_upd.group("field"))
    elif action_type == ActionType.DOUBLE_CLICK:
        m = re.search(r"^(?:double\s*[- ]?click|dblclick|doubleclick)\s*(?:on\s+the|on|the|button|link|tab|icon|node|item)?\s*[:>\->]*\s*(?P<target>.+)$", t, re.IGNORECASE)
        if m:
            return _clean_target(m.group("target"))
    elif action_type == ActionType.CLICK:
        m = re.search(r"^(?:click|tap|press|hit)\s*(?:on\s+the|on|the|button|link|tab|icon)?\s*[:>\->]*\s*(?P<target>.+)$", t, re.IGNORECASE)
        if m:
            return _clean_target(m.group("target"))
    elif action_type == ActionType.VERIFY_SUCCESS:
        quoted = re.search(r"['\"]([^'\"]+)['\"]", t)
        if quoted:
            return quoted.group(1).strip()
        if expected_result_text and expected_result_text.strip():
            return expected_result_text.strip()
        if re.search(r"\bcomplete\b|\bcompleted\b", t, re.IGNORECASE):
            return "complete"
        return "success"
    return ""


def _extract_dynamic_value(text: str, action_type: ActionType) -> str:
    """Extracts field values or parameters from step text when override value is empty."""
    if action_type == ActionType.UPDATE_FIELD:
        m = re.search(
            r"^(?:input|enter|type|fill|set)\s+(?:in\s+|into\s+|to\s+)?[^'\"\u2018\u2019\u201c\u201d]+?\s*[:=]?\s*['\"\u2018\u2019\u201c\u201d](?P<value>[^'\"\u2018\u2019\u201c\u201d]+)['\"\u2018\u2019\u201c\u201d]\s*$",
            text,
            re.IGNORECASE,
        )
        if m:
            return m.group("value").strip().strip("'\". ")
        quoted = re.search(r"['\"\u2018\u2019\u201c\u201d]([^'\"\u2018\u2019\u201c\u201d]+)['\"\u2018\u2019\u201c\u201d]", text)
        if quoted:
            return quoted.group(1).strip()
        m_upd = re.search(r"\b(?:to|with|as)\s+['\"]?([^'\"]+)['\"]?\s*$", text, re.IGNORECASE)
        if m_upd:
            return m_upd.group(1).strip().strip("'\". ")
    elif action_type == ActionType.EXECUTE_PROCESS:
        params = extract_process_parameters(text)
        if params:
            return ", ".join(f"{k}={v}" for k, v in params.items())
    return ""


def interpret_step(raw_text: str, app_profile: str = "default", expected_result_text: str = "") -> dict:
    """Returns a dict: action_type, target, value, confidence, source."""
    text = raw_text.strip()
    if not app_profile:
        app_profile = "default"

    overrides = load_overrides(app_profile)
    key = text.lower()
    o = overrides.get(key)

    if o:
        action_type = ActionType(o["action_type"])
        extracted_target = _extract_dynamic_target(text, action_type, expected_result_text)
        target = extracted_target if extracted_target else o.get("target", "")
        val = o.get("value", "")
        if not val:
            val = _extract_dynamic_value(text, action_type)
        return {
            "action_type": action_type,
            "target": target,
            "value": val,
            "confidence": 1.0,
            "source": "override",
        }

    for pattern, handler in _RULES:
        m = pattern.search(text)
        if m:
            # FIX F4: pass expected_result_text to verify handler
            if handler is _rule_verify_success:
                result = handler(m, text, expected_result_text)
            else:
                result = handler(m, text)
            if "source" not in result:
                result["source"] = f"rule:{handler.__name__}"
            return result

    # --- Tier 1.5: fallback keyword scan ---------------------------------
    result = _fallback_keyword_scan(text, expected_result_text)
    if result:
        return result

    return {
        "action_type": ActionType.UNKNOWN,
        "target": "",
        "value": "",
        "confidence": 0.0,
        "source": "unmatched",
    }


# ---------------------------------------------------------------------------
# Tier 1.5 -- loose keyword fallback. Checked only when all strict regex
# rules failed. Uses simple keyword presence to classify and extract a
# best-effort target. Confidence is lower (0.6) to flag these for review
# but they are NOT marked UNKNOWN so they don't block a run.
# ---------------------------------------------------------------------------

_KEYWORD_FALLBACK: list[tuple[re.Pattern, ActionType, str]] = [
    (re.compile(r"\blogin\b|\blog\s*in\b|\bsign\s*in\b", re.I), ActionType.LOGIN, "login"),
    (re.compile(r"\bnavigate\b|\bgo\s*to\b|\bbrowse\s*to\b", re.I), ActionType.NAVIGATE, "navigate"),
    # Cube/grid data verification -- before generic verify to catch "verify cube data" specifically
    (re.compile(r"\bcube\s*data\b|\bgrid\s*data\b|\bdata\s+in\s+(?:the\s+)?cube\b|\bdata\s+in\s+(?:the\s+)?grid\b", re.I), ActionType.VERIFY_CUBE_DATA, "verify_cube_data"),
    (re.compile(r"\bverify\b|\bcheck\b|\bexpect\b|\bvalidate\b|\bassert\b|\bshould\s+see\b|\bcomplete\s+pop\s*up\b|\bcomplete\s+popup\b", re.I), ActionType.VERIFY_SUCCESS, "verify"),
    (re.compile(r"\bconfirm\b|\bpop\s*up\b|\bpopup\b|\baccept\b|\bdismiss\b", re.I), ActionType.CONFIRM_POPUP, "confirm"),
    (re.compile(r"\bclick\b|\btap\b|\bpress\b|\bhit\b", re.I), ActionType.CLICK, "click"),
    (re.compile(r"\bselect\b|\bchoose\b|\bpick\b", re.I), ActionType.SELECT, "select"),
    (re.compile(r"\bupdate\b|\benter\b|\bfill\b|\btype\b|\binput\b|\bset\b", re.I), ActionType.UPDATE_FIELD, "update"),
    (re.compile(r"\bscreenshot\b|\bcapture\b", re.I), ActionType.SCREENSHOT, "screenshot"),
]

# FIX F3: regex to strip action verbs, articles, prepositions from fallback targets
_STRIP_ACTION_VERBS_RE = re.compile(
    r"^\s*(?:please\s+)?(?:click|tap|press|hit|select|choose|pick|open|"
    r"navigate|go|browse)\s*(?:on\s+the|on|the|to\s+the|to|into\s+the|into)?\s*",
    re.IGNORECASE,
)
_STRIP_TRAILING_FILLER_RE = re.compile(
    r"\s+(?:on\s+the\s+page|on\s+the\s+screen|in\s+the\s+page|from\s+the\s+list|"
    r"from\s+the\s+menu|from\s+the\s+dropdown|in\s+the\s+application|please|if\s+.+)\s*$",
    re.IGNORECASE,
)


def _fallback_keyword_scan(text: str, expected_result_text: str = "") -> dict | None:
    """Loose keyword fallback. Returns a result dict or None."""
    for kw_pattern, action_type, label in _KEYWORD_FALLBACK:
        if kw_pattern.search(text):
            target = text
            if action_type == ActionType.NAVIGATE:
                target = re.sub(
                    r"^\s*(?:navigate\s*(?:to\s*screen|to)?|go\s*to|browse\s*to|open\s*screen)\s*",
                    "", text, flags=re.IGNORECASE
                ).strip()
                target = re.sub(r"^[>\-–—:\s]+", "", target).strip().rstrip(".")
            elif action_type == ActionType.CLICK:
                # FIX F3: extract just the noun phrase, not the entire sentence
                target = _STRIP_ACTION_VERBS_RE.sub("", text).strip()
                target = _STRIP_TRAILING_FILLER_RE.sub("", target).strip()
                target = _clean_target(target)
            elif action_type == ActionType.SELECT:
                # FIX F3: extract just the noun phrase
                target = _STRIP_ACTION_VERBS_RE.sub("", text).strip()
                target = _STRIP_TRAILING_FILLER_RE.sub("", target).strip()
                target = _clean_target(target)
            elif action_type in (ActionType.CONFIRM_POPUP, ActionType.LOGIN, ActionType.SCREENSHOT):
                target = ""
            elif action_type == ActionType.VERIFY_SUCCESS:
                # FIX F4: use expected_result_text from Excel if available
                quoted = re.search(r"['\"]([^'\"]+)['\"]", text)
                if quoted:
                    target = quoted.group(1)
                elif expected_result_text and expected_result_text.strip():
                    target = expected_result_text.strip()
                else:
                    target = "success"
            else:
                # FIX F3: for any other action, try to extract a meaningful target
                target = _STRIP_ACTION_VERBS_RE.sub("", text).strip()
                target = _STRIP_TRAILING_FILLER_RE.sub("", target).strip()
                target = _clean_target(target)

            return {
                "action_type": action_type,
                "target": target,
                "value": "",
                "confidence": 0.6,
                "source": f"fallback_keyword:{label}",
            }
    return None


_ACTION_VERBS = (
    r"(?:double\s*[- ]?click|dblclick|click|select|choose|pick|enter|type|fill|input|"
    r"set|update|navigate|open|go\s+to|run|execute|verify|check|validate|confirm|"
    r"accept|dismiss|screenshot|login|[a-zA-Z0-9_]+\s*\([^)]+\))"
)

_COMPOUND_SPLIT_RE = re.compile(
    r"(?:"
    r"\.[\s]*(?=" + _ACTION_VERBS + r"\b)"
    r"|"
    r"[,;][\s]*(?:then\s+|and\s+)?(?=" + _ACTION_VERBS + r"\b)"
    r"|"
    r"\s+(?:and\s+then|then|and)\s+(?=" + _ACTION_VERBS + r"\b)"
    r")",
    re.IGNORECASE,
)


def _split_multi_dimension_targets(text: str) -> list[str]:
    """Splits target string into individual dimension selections when multiple
    dimensions are specified in a single step (e.g. 'NBK_Entity(US),NBK_Account(610100)').
    Respects parentheses so commas inside member names are not split."""
    t = text.strip()
    if not t:
        return []
    if re.match(r"^select\s+", t, re.IGNORECASE):
        t = re.sub(r"^select\s+", "", t, flags=re.IGNORECASE).strip()

    items = []
    current = []
    paren_depth = 0
    for char in t:
        if char == "(":
            paren_depth += 1
            current.append(char)
        elif char == ")":
            paren_depth = max(0, paren_depth - 1)
            current.append(char)
        elif (char == "," or char == "\n") and paren_depth == 0:
            item = "".join(current).strip()
            if item:
                items.append(item)
            current = []
        else:
            current.append(char)
    if current:
        item = "".join(current).strip()
        if item:
            items.append(item)
    return items


def split_compound_step(raw_text: str) -> list[str]:
    """Splits a step description into multiple sub-actions if it contains
    two or more distinct action clauses separated by period, comma, semicolon,
    or conjunctions (e.g. 'and'), or multiple dimension selections."""
    text = (raw_text or "").strip()
    if not text:
        return []
    # Never split navigation breadcrumbs
    if ">>" in text or "->" in text:
        return [text]

    # Check for multi-dimension selection first:
    # e.g. "Select NBK_Entity(US),NBK_Account(610100)" or "Select\nNBK_Entity(US),NBK_Account(610100)"
    dim_items = _split_multi_dimension_targets(text)
    if len(dim_items) > 1 and all("(" in d and ")" in d for d in dim_items):
        return [f"Select {d}" for d in dim_items]

    parts = [p.strip() for p in _COMPOUND_SPLIT_RE.split(text) if p.strip()]
    return parts if len(parts) > 1 else [text]


def interpret_test_case(test_case, app_profile: str = "default") -> None:
    """Mutates each Step in place: fills action_type/target/value/confidence.
    If a step contains multiple actions (compound step), creates and interprets
    its substeps."""
    if not app_profile:
        app_profile = "default"
    overrides = load_overrides(app_profile)

    for step in test_case.steps:
        # Check if an explicit override exists for the exact full step text
        if step.raw_text.strip().lower() in overrides:
            result = interpret_step(step.raw_text, app_profile, step.expected_result_text)
            step.action_type = result["action_type"]
            step.target = result["target"]
            step.value = result["value"] or step.value
            step.interpretation_confidence = result["confidence"]
            step.interpretation_source = result["source"]
            step.substeps = []
            continue

        parts = split_compound_step(step.raw_text)
        if len(parts) > 1:
            step.substeps = []
            for sub_idx, part in enumerate(parts, 1):
                sub_res = interpret_step(part, app_profile, step.expected_result_text)
                sub_step = Step(
                    step_no=step.step_no,
                    action_type=sub_res["action_type"],
                    target=sub_res["target"],
                    value=sub_res["value"],
                    verify_process=step.verify_process,
                    raw_text=part,
                    interpretation_confidence=sub_res["confidence"],
                    interpretation_source=sub_res["source"],
                    source_row=step.source_row,
                    expected_result_text=step.expected_result_text,
                )
                step.substeps.append(sub_step)

            step.action_type = ActionType.COMPOUND
            step.target = " -> ".join(s.target for s in step.substeps if s.target)
            step.interpretation_confidence = min(s.interpretation_confidence for s in step.substeps)
            step.interpretation_source = "compound"
        else:
            result = interpret_step(step.raw_text, app_profile, step.expected_result_text)
            step.action_type = result["action_type"]
            step.target = result["target"]
            step.value = result["value"] or step.value
            step.interpretation_confidence = result["confidence"]
            step.interpretation_source = result["source"]
            step.substeps = []


def renumber_steps(test_case) -> None:
    """Renumbers all steps sequentially (1..N) and keeps substep numbers in sync."""
    for idx, step in enumerate(test_case.steps, 1):
        step.step_no = idx
        if step.substeps:
            for sub in step.substeps:
                sub.step_no = idx


def build_new_step(
    raw_text: str,
    app_profile: str = "default",
    action_type: ActionType | str | None = None,
    target: str = "",
    value: str = "",
) -> Step:
    """Constructs and interprets a new Step from UI/manual input.
    Supports both automatic rule/compound interpretation and explicit manual mapping.
    """
    from .models import TestCase

    clean_raw = (raw_text or "").strip()
    clean_target = (target or "").strip()
    clean_val = (value or "").strip()

    explicit_act: ActionType | None = None
    if action_type and str(action_type) not in ("Auto-detect", "AUTO", ""):
        explicit_act = action_type if isinstance(action_type, ActionType) else ActionType(str(action_type))

    if explicit_act is None:
        temp_step = Step(step_no=1, action_type=ActionType.UNKNOWN, raw_text=clean_raw)
        temp_tc = TestCase(name="_new_step", steps=[temp_step])
        interpret_test_case(temp_tc, app_profile or "default")
        if clean_target:
            temp_step.target = clean_target
        if clean_val:
            temp_step.value = clean_val
        return temp_step

    resolved_target = clean_target or _extract_dynamic_target(clean_raw, explicit_act) or clean_raw
    resolved_val = clean_val or _extract_dynamic_value(clean_raw, explicit_act)
    display_raw = clean_raw
    if not display_raw:
        if resolved_val:
            display_raw = f"{explicit_act.value}: {resolved_target} '{resolved_val}'"
        elif resolved_target:
            display_raw = f"{explicit_act.value}: {resolved_target}"
        else:
            display_raw = explicit_act.value

    return Step(
        step_no=1,
        action_type=explicit_act,
        target=resolved_target,
        value=resolved_val,
        raw_text=display_raw,
        interpretation_confidence=1.0,
        interpretation_source="manual",
    )


def insert_step_in_test_case(
    test_case,
    raw_text: str,
    position_1_based: int | None = None,
    app_profile: str = "default",
    action_type: ActionType | str | None = None,
    target: str = "",
    value: str = "",
) -> Step:
    """Inserts a new Step at position_1_based (defaults to end) and renumbers 1..N."""
    step = build_new_step(
        raw_text=raw_text,
        app_profile=app_profile,
        action_type=action_type,
        target=target,
        value=value,
    )
    if position_1_based is None:
        insert_idx = len(test_case.steps)
    else:
        insert_idx = max(0, min(int(position_1_based) - 1, len(test_case.steps)))
    test_case.steps.insert(insert_idx, step)
    renumber_steps(test_case)
    return step


def move_step_in_test_case(test_case, step_index_0_based: int, direction: int) -> bool:
    """Moves a step up (direction=-1) or down (direction=+1) within the test case and renumbers 1..N."""
    target_idx = step_index_0_based + direction
    if not (0 <= step_index_0_based < len(test_case.steps)) or not (0 <= target_idx < len(test_case.steps)):
        return False
    test_case.steps[step_index_0_based], test_case.steps[target_idx] = (
        test_case.steps[target_idx],
        test_case.steps[step_index_0_based],
    )
    renumber_steps(test_case)
    return True
