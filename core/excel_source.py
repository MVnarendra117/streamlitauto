"""
Parses the manual-QA-authored regression workbook format (the actual PBNA
layout, not an idealized one):

    Rows 1-8   metadata block (Application name, Sector, sign-off, dates...)
    Row N      header row -- found by NAME, not fixed position, so column
               reordering or an extra metadata row doesn't break parsing
    Row N+1..  TestCase Name / Description / Prerequisite are filled ONLY on
               a case's first step row, then blank until the next case starts
               (forward-fill). Step Description is a free-text sentence.

This module only produces RAW test cases -- Step.action_type stays UNKNOWN
here. core/interpreter.py does the free-text -> structured-action work.
"""
from dataclasses import dataclass

import openpyxl

from .models import Step, TestCase, ActionType

HEADER_SYNONYMS = {
    "name": [
        "testcase name", "test case name", "test case", "testcase",
        "tc name", "tc_name", "test name", "test_name", "testcase id",
        "test case id", "tc id", "tcid", "scenario", "test scenario"
    ],
    "description": [
        "test description", "test case description", "testcase description",
        "tc description", "scenario description", "summary", "objective"
    ],
    "prerequisite": [
        "pre-requisite", "prerequisite", "pre requisite", "pre-requisites",
        "prerequisites", "pre-conditions", "preconditions"
    ],
    "step_no": [
        "step no", "step no.", "step number", "step #", "step", "step_no",
        "step id", "step_id"
    ],
    "step_text": [
        "step description", "step details", "test step", "test steps",
        "step action", "step text", "steps", "action", "action description",
        "user action", "description"
    ],
    "expected_result": [
        "expected result", "expected results", "expected outcome",
        "expected output", "expected", "expected_result"
    ],
    "process_name": [
        "tm1 processes", "process", "processes"
    ],
    "parameters": [
        "parameters (d) default, v (variable)", "parameters"
    ],
    "comments": [
        "comments", "notes", "remarks"
    ],
}


def _normalize_header(raw: str) -> str:
    import re
    s = str(raw).strip().lower()
    return re.sub(r"[\s_-]+", " ", s)


def _match_header_key(raw_header: str) -> str | None:
    norm = _normalize_header(raw_header)
    # Check exact synonym lists
    for field, synonyms in HEADER_SYNONYMS.items():
        for syn in synonyms:
            if norm == syn:
                return field
    # Partial fallback
    if "test" in norm and ("name" in norm or "case" in norm or "id" in norm):
        return "name"
    if "step" in norm and ("desc" in norm or "text" in norm or "action" in norm):
        return "step_text"
    if "expected" in norm:
        return "expected_result"
    if "step" in norm and ("no" in norm or "num" in norm or "#" in norm):
        return "step_no"
    return None


@dataclass
class SheetMeta:
    application_name: str = ""
    sector: str = ""
    testing_type: str = ""


class ExcelSource:
    def __init__(self, path: str, sheet_name: str | None = None):
        self.path = path
        self.sheet_name = sheet_name

    def _find_header_row(self, ws) -> tuple[int, dict[str, int]]:
        """Scan the first ~30 rows for the row whose cells match our known
        header names. Returns (row_index, {field_name: col_index})."""
        for row_idx in range(1, min(ws.max_row, 30) + 1):
            col_map = {}
            for col_idx in range(1, ws.max_column + 1):
                raw = ws.cell(row=row_idx, column=col_idx).value
                if not raw:
                    continue
                field = _match_header_key(str(raw))
                if field and field not in col_map:
                    col_map[field] = col_idx

            # Both TestCase Name and Step Text are required to form executable steps
            if "name" in col_map and "step_text" in col_map:
                return row_idx, col_map

        raise ValueError(
            "Could not locate a valid header row containing at least 'TestCase Name' "
            "and 'Step Description'. Confirm the workbook uses readable test case column names."
        )

    def load_meta(self) -> SheetMeta:
        wb = openpyxl.load_workbook(self.path, data_only=True)
        ws = wb[self.sheet_name] if self.sheet_name else wb.active
        meta = SheetMeta()
        for row_idx in range(1, min(ws.max_row, 10) + 1):
            label = ws.cell(row=row_idx, column=1).value
            value = ws.cell(row=row_idx, column=2).value
            if not label:
                continue
            label = str(label).strip().lower()
            if label == "name of the application":
                meta.application_name = str(value or "")
            elif label == "sector":
                meta.sector = str(value or "")
            elif label == "type of testing":
                meta.testing_type = str(value or "")
        return meta

    def load_test_cases(self) -> list[TestCase]:
        wb = openpyxl.load_workbook(self.path, data_only=True)
        ws = wb[self.sheet_name] if self.sheet_name else wb.active
        header_row, cols = self._find_header_row(ws)

        cases: list[TestCase] = []
        current: TestCase | None = None
        ff_name = ff_desc = ff_prereq = ""

        for row_idx in range(header_row + 1, ws.max_row + 1):
            def cell(field_key: str):
                col = cols.get(field_key)
                if not col:
                    return None
                return ws.cell(row=row_idx, column=col).value

            name = cell("name")
            step_no_raw = cell("step_no")
            step_text = cell("step_text")

            if name:
                clean_name = str(name).strip()
                # If name matches the current test case, group it with current
                # Otherwise, start a new test case
                if current is None or clean_name != current.name:
                    ff_name = clean_name
                    ff_desc = str(cell("description") or "").strip()
                    ff_prereq = str(cell("prerequisite") or "").strip()
                    current = TestCase(
                        name=ff_name,
                        description=ff_desc,
                        prerequisite=ff_prereq,
                        header_row=row_idx,
                    )
                    cases.append(current)

            clean_step_text = str(step_text or "").strip()
            if not clean_step_text or not current:
                continue  # blank separator row or metadata-only row

            step_no = _parse_step_no(step_no_raw, fallback=len(current.steps) + 1)
            step = Step(
                step_no=step_no,
                action_type=ActionType.UNKNOWN,   # interpreter fills this in
                raw_text=clean_step_text,
                verify_process=str(cell("process_name") or "").strip(),
                expected_result_text=str(cell("expected_result") or "").strip(),
                source_row=row_idx,
            )
            current.steps.append(step)

        # Drop any empty steps or cases with zero steps (pure metadata rows)
        for c in cases:
            c.steps = [s for s in c.steps if s.raw_text and s.raw_text.strip()]
        return [c for c in cases if c.steps]


def _parse_step_no(raw, fallback: int) -> int:
    if raw is None:
        return fallback
    s = str(raw).strip().lower().replace("step", "").strip()
    try:
        return int(s)
    except ValueError:
        return fallback
