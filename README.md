# Universal Web Test Automation Platform

A generic, user-driven test automation engine built with **Streamlit** and **Playwright**.
Designed to execute human-written QA regression test sheets against **any web application** dynamically without requiring code changes, artificial intelligence, mock servers, or app-specific profiles.

## Key Features

- **Pure User-Driven**: Upload any standard Excel QA workbook, enter your target web application URL + credentials, and run.
- **Universal Locator Engine**: Multi-tiered semantic resolution (ARIA roles, accessible labels, placeholders, titles, semantic containers, and exact/loose text matching) that adapts to standard web frameworks (React, Angular, Vue, Bootstrap, Material, etc.).
- **Deterministic Step Interpreter**: Transparent, rule-based interpretation converting natural-language test steps into executable browser actions with zero non-deterministic AI/LLM hallucinations.
- **Human-in-the-Loop Review**: Step Mapping Review tab allows QA engineers to verify and adjust interpretations before execution; corrections are saved locally for reuse.
- **Detailed Reporting & Diagnostics**: Live execution progress, full-page failure screenshots, step-by-step audit logs, and one-click write-back to Excel.

## Project Structure

```
core/
  models.py           Data structures (Step, TestCase, ActionType, results)
  excel_source.py     Flexible Excel workbook parser (forward-filled & repeated rows)
  interpreter.py      Deterministic step interpreter (regex & pattern matching)
  locator_engine.py   Multi-tier DOM element resolution (roles, aria, text, containers)
  web_executor.py     Playwright browser actions (universal login, click, fill, assert)
  step_runner.py      Executes steps and captures screenshots/diagnostics
  orchestrator.py     End-to-end execution pipeline
  profile_defaults.py Universal default configurations and selectors
  value_resolver.py   Dynamic placeholder resolution
reporting/
  report_writer.py    Excel results write-back, diagnostics, screenshot exporter
ui/
  app.py              Streamlit web console (Upload -> Review -> Run -> Results)
overrides/            User step corrections saved from the Review tab
screenshots/          Run screenshots captured during test executions
tests/                Automated pytest test suite
```

## Getting Started

### 1. Installation

```bash
pip install -r requirements.txt
playwright install chromium
```

### 2. Launch the Application Console

```bash
streamlit run ui/app.py
```

### 3. Usage Workflow

1. **Upload Tab**: Upload your QA test case workbook (`.xlsx`). Click **Parse workbook**.
2. **Step Mapping Review Tab**: Review the interpreted actions. If any step is flagged or needs adjustment, select the correct action/target and click **Save**.
3. **Run Tab**: Enter the Target Application URL, Username, and Password. Click **Run all test cases**.
4. **Results Tab**: View pass/fail status, detailed step breakdown, error messages, and screenshots. Export updated workbooks or diagnostic reports.

## Running Tests

Run the self-contained automated test suite:

```bash
python -m pytest tests/ -v
```
