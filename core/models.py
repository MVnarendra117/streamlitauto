"""
Core data models. Every test-case source (Excel today, others later) must
produce these objects so the interpreter, executor, and reporter never need
to know where the data came from or which target application it's for.
"""
from dataclasses import dataclass, field
from enum import Enum


class ActionType(str, Enum):
    LOGIN = "LOGIN"
    NAVIGATE = "NAVIGATE"
    CLICK = "CLICK"
    DOUBLE_CLICK = "DOUBLE_CLICK"
    SELECT = "SELECT"              # choose an item from a dropdown/list
    UPDATE_FIELD = "UPDATE_FIELD"
    CONFIRM_POPUP = "CONFIRM_POPUP"
    SCREENSHOT = "SCREENSHOT"
    VERIFY_SUCCESS = "VERIFY_SUCCESS"   # generic UI success signal
    VERIFY_CUBE_DATA = "VERIFY_CUBE_DATA"  # verify grid/cube cells contain non-zero data
    VERIFY_PROCESS = "VERIFY_PROCESS"   # backend/plugin verification (e.g. TM1 process log)
    EXECUTE_PROCESS = "EXECUTE_PROCESS"  # trigger a backend process directly (no UI)
    COMPOUND = "COMPOUND"          # step contains multiple sub-actions executed in order
    UNKNOWN = "UNKNOWN"            # interpreter could not confidently classify this step


@dataclass
class Step:
    step_no: int
    action_type: ActionType
    target: str = ""                 # button/field/link name, or breadcrumb path for NAVIGATE
    value: str = ""                  # value to type, may contain {PLACEHOLDER}
    verify_process: str = ""         # backend process name to check, if any
    raw_text: str = ""               # the original free-text sentence from the sheet
    interpretation_confidence: float = 1.0
    interpretation_source: str = "manual"   # "override" | "rule:<name>" | "manual"
    source_row: int = 0              # Excel row number, for write-back
    expected_result_text: str = ""   # free text from the "Expected Result" column
    substeps: list["Step"] = field(default_factory=list)


@dataclass
class TestCase:
    name: str
    steps: list[Step] = field(default_factory=list)
    client: str = ""
    description: str = ""
    prerequisite: str = ""
    header_row: int = 0              # first Excel row of this case, for write-back of pass/fail totals


@dataclass
class ClientConfig:
    client: str
    app_profile: str = ""            # which profiles/*.json to use
    base_url: str = ""
    username: str = ""                # never persisted to disk; session-only
    password: str = ""                # never persisted to disk; session-only


@dataclass
class StepResult:
    step_no: int
    action_type: str
    status: str            # "OK" | "FAIL" | "SKIPPED"
    detail: str = ""
    screenshot_path: str = ""
    locator_tier_used: str = ""   # which resolution tier found the element - useful diagnostics
    raw_text: str = ""
    target: str = ""
    value: str = ""


@dataclass
class TestCaseResult:
    test_case: str
    client: str
    status: str = "PASS"          # "PASS" | "FAIL" | "SKIPPED"
    error: str = ""
    step_results: list[StepResult] = field(default_factory=list)
    duration_seconds: float = 0.0
    screenshot_path: str = ""
    screenshots: list[str] = field(default_factory=list)
    logs: list[str] = field(default_factory=list)
    log_file_path: str = ""
