"""
Streamlit console. Tabs: Upload -> Review -> Run -> Results -> Logs -> History.
Run with: streamlit run ui/app.py
"""
import datetime
import glob
import os
import re
import sys
import tempfile
import time
import uuid

if sys.platform == "win32" and sys.version_info < (3, 11):
    import asyncio
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

import streamlit as st
import streamlit.components.v1 as components

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import importlib
import core.interpreter
import core.web_executor
import core.step_runner
import core.orchestrator

_active_bg_runner = sys.modules.get("_paw_bg_runner_singleton")
if not (_active_bg_runner is not None and _active_bg_runner.is_running()):
    importlib.reload(core.interpreter)
    importlib.reload(core.web_executor)
    importlib.reload(core.step_runner)
    importlib.reload(core.orchestrator)

from core.excel_source import ExcelSource
from core.interpreter import (
    interpret_test_case,
    save_override,
    clear_overrides,
    renumber_steps,
    insert_step_in_test_case,
    move_step_in_test_case,
)
from core.models import ActionType
from core.orchestrator import BackgroundSuiteRunner, run_test_suite, load_profile
from reporting.report_writer import write_back_to_original, write_diagnostic_report, create_screenshots_zip


@st.cache_resource
def _get_bg_runner() -> BackgroundSuiteRunner:
    inst = sys.modules.get("_paw_bg_runner_singleton")
    if inst is None:
        inst = BackgroundSuiteRunner()
        sys.modules["_paw_bg_runner_singleton"] = inst
    return inst


bg_runner = _get_bg_runner()
sys.modules["_paw_bg_runner_singleton"] = bg_runner
from core.history_manager import (
    load_history_overview,
    get_test_case_folders,
    get_test_case_screenshots,
    delete_run_folder,
    clear_all_storage,
    clear_screenshots_storage,
    clear_logs_storage,
)


@st.cache_data(ttl=20, show_spinner=False)
def _cached_history_overview() -> tuple[dict, list[dict]]:
    return load_history_overview()


@st.cache_data(ttl=20, show_spinner=False)
def _cached_tc_folders(run_folder_path: str) -> list[dict]:
    return get_test_case_folders(run_folder_path)


@st.cache_data(ttl=20, show_spinner=False)
def _cached_tc_screenshots(tc_folder_path: str) -> list[dict]:
    return get_test_case_screenshots(tc_folder_path)


@st.cache_data(max_entries=160, show_spinner=False)
def _load_thumbnail_jpeg(img_path: str, mtime_ns: int, max_width: int = 720) -> bytes | None:
    """Generates a compact JPEG preview thumbnail so large lossless PNGs never choke browser rendering."""
    import io
    try:
        from PIL import Image
        with Image.open(img_path) as im:
            im.thumbnail((max_width, max_width))
            if im.mode != "RGB":
                im = im.convert("RGB")
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=82, optimize=True)
            return buf.getvalue()
    except Exception:
        return None


def _preview_image(img_path: str, max_width: int = 720):
    """Returns compact cached JPEG thumbnail bytes for img_path, falling back to img_path."""
    try:
        mtime_ns = os.stat(img_path).st_mtime_ns
    except OSError:
        return img_path
    thumb = _load_thumbnail_jpeg(img_path, mtime_ns, max_width=max_width)
    return thumb if thumb is not None else img_path


def _invalidate_history_cache() -> None:
    for fn in (_cached_history_overview, _cached_tc_folders, _cached_tc_screenshots):
        try:
            fn.clear()
        except Exception:
            pass


def _render_pagination_bar(total_items: int, page_size: int, state_key: str, item_label: str) -> tuple[int, int]:
    """Renders compact Previous / Page X of Y / Next controls and returns (start_idx, end_idx)."""
    import math
    total_pages = max(1, math.ceil(total_items / max(1, page_size)))
    cur_page = max(1, min(int(st.session_state.get(state_key, 1)), total_pages))
    st.session_state[state_key] = cur_page

    if total_pages > 1:
        p1, p2, p3 = st.columns([1, 2, 1], vertical_alignment="center")
        with p1:
            if st.button("← Previous", key=f"{state_key}_prev", disabled=(cur_page <= 1), width="stretch"):
                st.session_state[state_key] = cur_page - 1
                st.rerun()
        with p2:
            start_disp = (cur_page - 1) * page_size + 1
            end_disp = min(cur_page * page_size, total_items)
            st.markdown(
                f"<div style='text-align: center; color: #a1a1aa; font-size: 12px;'>"
                f"Showing <strong>{start_disp}–{end_disp}</strong> of <strong>{total_items}</strong> {item_label} "
                f"(Page <strong>{cur_page}</strong> / {total_pages})</div>",
                unsafe_allow_html=True,
            )
        with p3:
            if st.button("Next →", key=f"{state_key}_next", disabled=(cur_page >= total_pages), width="stretch"):
                st.session_state[state_key] = cur_page + 1
                st.rerun()

    start_idx = (cur_page - 1) * page_size
    end_idx = min(start_idx + page_size, total_items)
    return start_idx, end_idx


def is_unresolved_step(s):
    """Returns True if the step or any of its substeps is UNKNOWN action type."""
    if hasattr(s, "substeps") and s.substeps:
        return any(sub.action_type == ActionType.UNKNOWN for sub in s.substeps)
    return s.action_type == ActionType.UNKNOWN


def render_badge(text: str, variant: str = "neutral", dot: bool = False, dot_color: str = "green") -> str:
    dot_html = f'<span class="status-live-dot" style="background:{dot_color}; margin-right:4px;"></span>' if dot else ""
    return f'<span class="badge-clean badge-{variant}">{dot_html}{text}</span>'


def render_section_header(title: str, description: str = "", badge_text: str = None, badge_variant: str = "neutral"):
    badge_html = f' &nbsp;{render_badge(badge_text, badge_variant)}' if badge_text else ""
    st.markdown(
        f"""
        <div style="margin-top: 4px; margin-bottom: 20px;">
            <div class="hero-gradient-text section-headline">{title}{badge_html}</div>
            {"<div class='section-subheadline'>" + description + "</div>" if description else ""}
        </div>
        """,
        unsafe_allow_html=True,
    )


def render_breadcrumbs(segments: list) -> str:
    nodes = []
    for i, seg in enumerate(segments):
        nodes.append(f'<span class="pro-breadcrumb-node">{seg}</span>')
        if i < len(segments) - 1:
            nodes.append('<span class="pro-breadcrumb-sep">›</span>')
    return f'<div class="pro-breadcrumbs">{"".join(nodes)}</div>'


def render_pass_rate_bar(passed: int, total: int):
    if total == 0:
        return
    pct = round((passed / total) * 100, 1)
    fill_color = "#10b981" if pct >= 80 else ("#f59e0b" if pct >= 50 else "#f43f5e")
    st.markdown(
        f"""
        <div style="background: #181818; border: 1px solid #272727; border-radius: 12px; padding: 14px 18px; margin-bottom: 20px;">
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px;">
                <span style="font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.05em; color: #9b9b9b;">Suite pass rate</span>
                <span style="font-size: 16px; font-weight: 600; color: #ffffff; font-family: 'Geist Mono', monospace;">{pct}% <span style="font-size: 12px; font-weight: 400; color: #9b9b9b;">({passed}/{total} passed)</span></span>
            </div>
            <div style="width: 100%; height: 6px; background: #272727; border-radius: 9999px; overflow: hidden;">
                <div style="width: {pct}%; height: 100%; background: {fill_color}; border-radius: 9999px; transition: width 0.3s ease;"></div>
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )


st.set_page_config(page_title="PAW Automation Studio", layout="wide")

# ==============================================================================
# SENIOR DEVELOPER DESIGN SYSTEM (Skill Rules B1-B11)
# ==============================================================================
st.markdown(
    """
    <style>
    @import url('https://fonts.googleapis.com/css2?family=Geist:wght@400;500;600;700&family=Geist+Mono:wght@400;500;600&display=swap');
    @import url('https://fonts.googleapis.com/css2?family=Material+Symbols+Rounded:opsz,wght,FILL,GRAD@20..48,100..700,0..1,-50..200');

    html, body, p, h1, h2, h3, h4, h5, h6, input, textarea, select, label, .stApp, .block-container,
    div[data-testid="stMarkdownContainer"] p,
    div[data-testid="stText"],
    button {
        font-family: 'Geist', -apple-system, BlinkMacSystemFont, sans-serif !important;
        -webkit-font-smoothing: antialiased;
        -moz-osx-font-smoothing: grayscale;
    }

    /* Preserve and enforce Material Symbols Rounded for all Streamlit icon glyphs */
    [data-testid="stIconMaterial"],
    [data-testid="stExpanderToggleIcon"],
    span[data-testid="stIconMaterial"],
    div[data-testid="stExpander"] summary span[data-testid="stIconMaterial"],
    div[data-testid="stExpander"] summary [class*="material"],
    i[class*="material"],
    span[class*="material"] {
        font-family: 'Material Symbols Rounded', 'Material Icons', sans-serif !important;
        font-weight: normal !important;
        font-style: normal !important;
        font-size: 20px !important;
        line-height: 1 !important;
        letter-spacing: normal !important;
        text-transform: none !important;
        display: inline-flex !important;
        align-items: center !important;
        justify-content: center !important;
        width: 20px !important;
        min-width: 20px !important;
        max-width: 20px !important;
        margin-right: 8px !important;
        flex-shrink: 0 !important;
        overflow: hidden !important;
        user-select: none !important;
        font-feature-settings: 'liga' 1 !important;
        -webkit-font-feature-settings: 'liga' 1 !important;
    }

    code, pre, .font-mono, #paw-live-logs-container, [data-testid="stCodeBlock"] pre {
        font-family: 'Geist Mono', monospace !important;
    }

    /* Backgrounds & Canvas (Rule B4: #000000, #181818, #1F1F1F, #272727, #313131) */
    .stApp, div[data-testid="stAppViewContainer"] {
        background-color: #000000 !important;
        color: #f4f4f5 !important;
    }

    .block-container, div[data-testid="stAppViewBlockContainer"] {
        max-width: 1260px !important;
        margin: 0 auto !important;
        padding-top: 1.25rem !important;
        padding-bottom: 3rem !important;
        padding-left: 1.5rem !important;
        padding-right: 1.5rem !important;
    }

    header[data-testid="stHeader"] {
        display: none !important;
    }

    div[data-testid="stDecoration"] {
        display: none !important;
    }

    footer {
        display: none !important;
    }

    div[data-testid="stToolbar"] {
        top: 0.5rem !important;
        right: 0.8rem !important;
    }

    /* Floating Navigation Header (Rule B7) */
    .studio-navbar {
        display: flex;
        justify-content: space-between;
        align-items: center;
        padding: 10px 16px;
        margin-bottom: 20px;
        background: rgba(24, 24, 24, 0.85);
        backdrop-filter: blur(12px);
        -webkit-backdrop-filter: blur(12px);
        border: 1px solid #272727;
        border-radius: 12px;
    }

    .studio-brand {
        display: flex;
        align-items: center;
        gap: 12px;
    }

    .studio-glyph {
        width: 30px;
        height: 30px;
        background: #181818;
        border: 1px solid #313131;
        border-radius: 7px;
        display: flex;
        align-items: center;
        justify-content: center;
        color: #ffffff;
    }

    .studio-title {
        font-size: 14px;
        font-weight: 600;
        color: #ffffff;
        letter-spacing: -0.01em;
        display: flex;
        align-items: center;
        gap: 8px;
    }

    .studio-meta {
        display: flex;
        align-items: center;
        gap: 14px;
        font-size: 12px;
        color: #9b9b9b;
    }

    .status-live-dot {
        width: 6px;
        height: 6px;
        border-radius: 50%;
        background: #10b981;
        display: inline-block;
    }

    /* Heading Text Gradient (Rule B5: #FFFFFF -> #9B9B9B) */
    .hero-gradient-text {
        background: linear-gradient(90deg, #FFFFFF 0%, #9B9B9B 100%);
        -webkit-background-clip: text;
        -webkit-text-fill-color: transparent;
        font-weight: 600;
        letter-spacing: -0.02em;
    }

    .section-headline {
        font-size: 20px;
        line-height: 28px;
        font-weight: 600;
        margin-bottom: 4px;
    }

    .section-subheadline {
        font-size: 13px;
        line-height: 20px;
        color: #9b9b9b;
        max-width: 680px;
        margin-bottom: 16px;
        text-wrap: pretty;
    }

    /* Tabs: Compact segmented pill control, NO horizontal overflow */
    div[data-testid="stTabs"] {
        margin-top: 0 !important;
        margin-bottom: 24px !important;
    }

    div[data-testid="stTabs"] [role="tablist"] {
        background: #181818 !important;
        border: 1px solid #272727 !important;
        border-radius: 10px !important;
        padding: 4px !important;
        gap: 3px !important;
        display: flex !important;
        width: 100% !important;
        box-sizing: border-box !important;
    }

    div[data-testid="stTabs"] [role="tab"] {
        background: transparent !important;
        color: #9b9b9b !important;
        border: none !important;
        border-radius: 7px !important;
        font-size: 13px !important;
        font-weight: 500 !important;
        padding: 7px 14px !important;
        transition: all 0.2s cubic-bezier(0.22, 1, 0.36, 1) !important;
        flex: 1 1 0 !important;
        text-align: center !important;
        justify-content: center !important;
        white-space: nowrap !important;
    }

    div[data-testid="stTabs"] [role="tab"]:hover {
        color: #ffffff !important;
        background: #1f1f1f !important;
    }

    div[data-testid="stTabs"] [role="tab"][aria-selected="true"] {
        background: #272727 !important;
        color: #ffffff !important;
        font-weight: 600 !important;
        box-shadow: 0 1px 2px rgba(0, 0, 0, 0.4) !important;
    }

    div[data-testid="stTabs"] [data-baseweb="tab-highlight"],
    div[data-testid="stTabs"] [data-baseweb="tab-border"] {
        display: none !important;
    }

    /* Cards (Rule B4: Flat, border all around) */
    div[data-testid="stVerticalBlockBorderWrapper"] > div {
        background: #181818 !important;
        border: 1px solid #272727 !important;
        border-radius: 12px !important;
        padding: 16px !important;
        transition: border-color 0.25s cubic-bezier(0.22, 1, 0.36, 1) !important;
    }

    div[data-testid="stVerticalBlockBorderWrapper"] > div:hover {
        border-color: #313131 !important;
    }

    /* Metric Cards (Rule B1-B4) */
    div[data-testid="stMetric"] {
        background: #181818 !important;
        border: 1px solid #272727 !important;
        border-radius: 12px !important;
        padding: 16px !important;
        transition: border-color 0.25s cubic-bezier(0.22, 1, 0.36, 1) !important;
    }

    div[data-testid="stMetric"]:hover {
        border-color: #313131 !important;
    }

    div[data-testid="stMetricLabel"] {
        color: #9b9b9b !important;
        font-size: 11px !important;
        font-weight: 600 !important;
        text-transform: uppercase !important;
        letter-spacing: 0.05em !important;
    }

    div[data-testid="stMetricValue"] {
        color: #ffffff !important;
        font-size: 24px !important;
        font-weight: 600 !important;
        letter-spacing: -0.02em !important;
        font-family: 'Geist Mono', monospace !important;
    }

    div[data-testid="stMetricDelta"] {
        font-size: 12px !important;
        font-family: 'Geist Mono', monospace !important;
    }

    /* Buttons (Rule B2: 8px vertical, 12px horizontal) */
    button[data-testid="baseButton-primary"], button[kind="primary"] {
        background: #ffffff !important;
        color: #000000 !important;
        border: 1px solid #ffffff !important;
        border-radius: 8px !important;
        font-weight: 600 !important;
        font-size: 13px !important;
        padding: 8px 14px !important;
        white-space: nowrap !important;
        box-shadow: 0 1px 2px rgba(0, 0, 0, 0.2) !important;
        transition: all 0.2s cubic-bezier(0.22, 1, 0.36, 1) !important;
    }

    button[data-testid="baseButton-primary"]:hover, button[kind="primary"]:hover {
        background: #e4e4e7 !important;
        transform: translateY(-1px) !important;
    }

    button[data-testid="baseButton-primary"]:active, button[kind="primary"]:active {
        transform: scale(0.98) !important;
    }

    button[data-testid="baseButton-secondary"], button[kind="secondary"] {
        background: #181818 !important;
        color: #f4f4f5 !important;
        border: 1px solid #272727 !important;
        border-radius: 8px !important;
        font-weight: 500 !important;
        font-size: 13px !important;
        padding: 8px 12px !important;
        white-space: nowrap !important;
        box-shadow: 0 1px 2px rgba(0, 0, 0, 0.1) !important;
        transition: all 0.2s cubic-bezier(0.22, 1, 0.36, 1) !important;
    }

    button[data-testid="baseButton-secondary"]:hover, button[kind="secondary"]:hover {
        background: #1f1f1f !important;
        border-color: #313131 !important;
        color: #ffffff !important;
        transform: translateY(-1px) !important;
    }

    button[data-testid="baseButton-secondary"]:active, button[kind="secondary"]:active {
        transform: scale(0.98) !important;
    }

    /* Inputs & Form Fields */
    div[data-baseweb="input"] {
        background: #181818 !important;
        border: 1px solid #272727 !important;
        border-radius: 8px !important;
        transition: border-color 0.2s ease !important;
    }

    div[data-baseweb="input"]:focus-within {
        border-color: #3b82f6 !important;
    }

    div[data-baseweb="input"] input {
        color: #ffffff !important;
        font-size: 13px !important;
    }

    div[data-baseweb="select"] > div {
        background: #181818 !important;
        border: 1px solid #272727 !important;
        border-radius: 8px !important;
        color: #ffffff !important;
        font-size: 13px !important;
    }

    div[data-baseweb="select"] > div:focus-within {
        border-color: #3b82f6 !important;
    }

    /* Date & Time Pickers: Calendar & Clock Popovers (Baseweb) */
    div[data-baseweb="popover"],
    div[data-baseweb="popover"] > div,
    div[data-baseweb="calendar"],
    ul[data-baseweb="menu"] {
        background-color: #181818 !important;
        border: 1px solid #272727 !important;
        border-radius: 8px !important;
        color: #f4f4f5 !important;
    }

    div[data-baseweb="calendar"] button {
        color: #f4f4f5 !important;
    }

    div[data-baseweb="calendar"] button:hover {
        background-color: #272727 !important;
    }

    div[data-baseweb="calendar"] button[aria-selected="true"] {
        background-color: #ffffff !important;
        color: #000000 !important;
        font-weight: 600 !important;
    }

    /* Popover button in form controls */
    div[data-testid="stPopover"] > button {
        background: #181818 !important;
        border: 1px solid #272727 !important;
        border-radius: 8px !important;
        color: #f4f4f5 !important;
        font-size: 13px !important;
        font-weight: 500 !important;
        padding: 6px 12px !important;
        height: 38px !important;
        display: flex !important;
        align-items: center !important;
        justify-content: space-between !important;
        transition: border-color 0.2s ease !important;
        box-shadow: none !important;
    }

    div[data-testid="stPopover"] > button:hover {
        border-color: #3b82f6 !important;
        background: #1f1f1f !important;
    }

    li[data-baseweb="menu-item"] {
        color: #f4f4f5 !important;
    }

    li[data-baseweb="menu-item"]:hover {
        background-color: #272727 !important;
    }

    /* Expanders (shadcn Accordion) */
    div[data-testid="stExpander"] {
        background: #181818 !important;
        border: 1px solid #272727 !important;
        border-radius: 10px !important;
        margin-bottom: 8px !important;
        overflow: hidden !important;
    }

    div[data-testid="stExpander"]:hover {
        border-color: #313131 !important;
    }

    div[data-testid="stExpander"] summary {
        display: flex !important;
        align-items: center !important;
        gap: 8px !important;
        padding: 10px 14px !important;
        font-size: 13px !important;
        font-weight: 500 !important;
        color: #f4f4f5 !important;
        cursor: pointer !important;
        list-style: none !important;
    }

    div[data-testid="stExpander"] summary::-webkit-details-marker {
        display: none !important;
    }

    div[data-testid="stExpander"] summary p {
        margin: 0 !important;
    }

    div[data-testid="stExpander"] [data-testid="stExpanderDetails"] {
        padding: 14px 16px !important;
        border-top: 1px solid #272727 !important;
    }

    /* File Dropzone */
    div[data-testid="stFileUploader"] {
        background: #181818 !important;
        border: 1px dashed #313131 !important;
        border-radius: 12px !important;
        padding: 16px !important;
    }

    div[data-testid="stFileUploader"]:hover {
        border-color: #3b82f6 !important;
    }

    div[data-testid="stFileUploaderDropzone"] {
        background: transparent !important;
    }

    /* Alerts */
    div[data-testid="stAlert"] {
        background: #181818 !important;
        border: 1px solid #272727 !important;
        border-radius: 8px !important;
        padding: 10px 14px !important;
        font-size: 13px !important;
    }

    /* Badges */
    .badge-clean {
        display: inline-flex;
        align-items: center;
        gap: 5px;
        padding: 2px 7px;
        border-radius: 5px;
        font-size: 11px;
        font-weight: 500;
        line-height: 1.3;
        font-family: 'Geist Mono', monospace;
        white-space: nowrap;
    }

    .badge-emerald {
        background: rgba(16, 185, 129, 0.12);
        color: #34d399;
        border: 1px solid rgba(16, 185, 129, 0.25);
    }

    .badge-rose {
        background: rgba(244, 63, 94, 0.12);
        color: #fb7185;
        border: 1px solid rgba(244, 63, 94, 0.25);
    }

    .badge-amber {
        background: rgba(245, 158, 11, 0.12);
        color: #fbbf24;
        border: 1px solid rgba(245, 158, 11, 0.25);
    }

    .badge-blue {
        background: rgba(59, 130, 246, 0.12);
        color: #60a5fa;
        border: 1px solid rgba(59, 130, 246, 0.25);
    }

    .badge-neutral {
        background: #1f1f1f;
        color: #9b9b9b;
        border: 1px solid #272727;
    }

    /* Breadcrumbs */
    .pro-breadcrumbs {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        gap: 6px;
        font-size: 12px;
        color: #9b9b9b;
    }

    .pro-breadcrumb-node {
        background: #181818;
        color: #f4f4f5;
        border: 1px solid #272727;
        padding: 2px 8px;
        border-radius: 5px;
    }

    .pro-breadcrumb-sep {
        color: #666666;
    }

    /* Images */
    div[data-testid="stImage"] img {
        border-radius: 8px !important;
        border: 1px solid #272727 !important;
    }

    /* Terminal Viewer */
    #paw-live-logs-container {
        height: 360px !important;
        max-height: 360px !important;
        overflow-y: scroll !important;
        overflow-x: auto !important;
        overscroll-behavior: contain !important;
        overflow-anchor: none !important;
        background-color: #131209 !important;
        border: 1px solid #272727 !important;
        border-radius: 8px !important;
        padding: 12px 14px !important;
        font-family: 'Geist Mono', monospace !important;
        font-size: 12px !important;
        line-height: 1.5 !important;
    }

    #paw-live-logs-container::-webkit-scrollbar {
        width: 6px;
        height: 6px;
    }
    #paw-live-logs-container::-webkit-scrollbar-track {
        background: #181818;
    }
    #paw-live-logs-container::-webkit-scrollbar-thumb {
        background: #272727;
        border-radius: 3px;
    }

    iframe[height="0"] {
        position: absolute !important;
        width: 0 !important;
        height: 0 !important;
        border: none !important;
        opacity: 0 !important;
        pointer-events: none !important;
    }
    </style>
    """,
    unsafe_allow_html=True,
)

# Floating App Navigation Bar
st.markdown(
    """
    <div class="studio-navbar">
        <div class="studio-brand">
            <div class="studio-glyph">
                <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                    <polygon points="12 2 2 7 12 12 22 7 12 2"></polygon>
                    <polyline points="2 17 12 22 22 17"></polyline>
                    <polyline points="2 12 12 17 22 12"></polyline>
                </svg>
            </div>
            <div>
                <div class="studio-title">
                    PAW Automation Studio
                    <span class="badge-clean badge-neutral" style="font-size: 10px;">v2.5</span>
                </div>
            </div>
        </div>
        <div class="studio-meta">
            <span><span class="status-live-dot"></span> Engine ready</span>
            <span style="color: #313131;">|</span>
            <span>Profile: default</span>
        </div>
    </div>
    """,
    unsafe_allow_html=True,
)

def _ui_id(obj) -> str:
    """Returns a stable unique UI identifier on a TestCase or Step so widget keys
    never shift or inherit another row's state when items are deleted or reordered."""
    uid = getattr(obj, "_ui_id", None)
    if not uid:
        uid = uuid.uuid4().hex[:10]
        setattr(obj, "_ui_id", uid)
    return uid


def _clear_step_widget_keys(
    tc_uid: str | None = None,
    step_uid: str | None = None,
    include_extras: bool = False,
):
    step_prefixes = (
        "action_",
        "target_",
        "val_",
        "sub_action_",
        "sub_target_",
        "sub_val_",
    )
    if tc_uid is not None and step_uid is not None:
        token = f"{tc_uid}_{step_uid}"
        prefix_matches = tuple(f"{p}{token}" for p in step_prefixes)
        keys_to_del = [k for k in list(st.session_state.keys()) if any(k.startswith(p) for p in prefix_matches)]
    elif tc_uid is not None:
        prefixes = step_prefixes + ("tc_selected_", "new_step_")
        prefix_matches = tuple(f"{p}{tc_uid}" for p in prefixes)
        keys_to_del = [k for k in list(st.session_state.keys()) if any(k.startswith(p) for p in prefix_matches)]
        if st.session_state.get("active_review_tc_uid") == tc_uid:
            st.session_state.pop("active_review_tc_uid", None)
    else:
        prefixes = step_prefixes + ("tc_selected_", "new_step_")
        exact_keys = {"active_review_tc_uid"}
        if include_extras:
            prefixes = prefixes + ("save_", "sub_")
            exact_keys.add("tc_search_query")
        keys_to_del = [
            k for k in list(st.session_state.keys())
            if any(k.startswith(p) for p in prefixes) or k in exact_keys
        ]
    for k in keys_to_del:
        st.session_state.pop(k, None)


def _reset_uploaded_suite_state(clear_override_files: bool = True, clear_temp_file: bool = True):
    """Resets uploaded workbook state and optionally wipes session override JSON files."""
    old_excel = st.session_state.get("excel_path")
    if clear_temp_file and old_excel:
        try:
            tmp_root = os.path.abspath(tempfile.gettempdir())
            abs_excel = os.path.abspath(old_excel)
            if abs_excel.startswith(tmp_root) and os.path.exists(abs_excel):
                os.remove(abs_excel)
        except OSError:
            pass
    st.session_state.test_cases = None
    st.session_state.excel_path = None
    st.session_state.results = None
    st.session_state.execution_logs = []
    st.session_state.log_file_path = None
    if not bg_runner.is_running():
        bg_runner.clear_finished_job()
    _clear_step_widget_keys(include_extras=True)
    if clear_override_files:
        clear_overrides()


if "test_cases" not in st.session_state:
    st.session_state.test_cases = None
    st.session_state.excel_path = None
    st.session_state.app_profile = "default"
    st.session_state.results = None
    st.session_state.execution_logs = []
    st.session_state.log_file_path = None
    st.session_state.history_selected_run = None
    st.session_state.history_selected_tc = None
    # Start each new UI session cleanly without leftover override JSON data
    clear_overrides()

# Sync any completed or in-progress background job state when Streamlit reconnects/reruns
_bg_snap = bg_runner.snapshot()
if _bg_snap is not None:
    if _bg_snap["logs"]:
        st.session_state.execution_logs = list(_bg_snap["logs"])
    if _bg_snap["log_file_path"]:
        st.session_state.log_file_path = _bg_snap["log_file_path"]
    if _bg_snap["done"] and not _bg_snap["results_synced"]:
        st.session_state.results = _bg_snap["results"]
        bg_runner.mark_results_synced()
        _invalidate_history_cache()

tab_upload, tab_review, tab_run, tab_results, tab_logs, tab_history = st.tabs(
    [
        "Upload",
        "Review",
        "Run",
        "Results",
        "Logs",
        "History",
    ]
)

# ==============================================================================
# TAB 1: UPLOAD
# ==============================================================================
with tab_upload:
    render_section_header(
        "Upload test matrix",
        "Import your QA test workbook in .xlsx format. Test cases, step actions, parameters, and expected results are mapped automatically.",
    )

    uploaded = st.file_uploader("Upload Excel workbook (.xlsx)", type=["xlsx"], label_visibility="collapsed")

    current_sig = (
        f"{getattr(uploaded, 'file_id', '')}_{uploaded.name}_{uploaded.size}"
        if uploaded is not None
        else None
    )
    if "last_uploaded_sig" not in st.session_state:
        st.session_state.last_uploaded_sig = current_sig

    if current_sig != st.session_state.last_uploaded_sig:
        st.session_state.last_uploaded_sig = current_sig
        _reset_uploaded_suite_state(clear_override_files=True, clear_temp_file=True)

    app_profile = "default"
    st.session_state.app_profile = app_profile

    if uploaded:
        up_col1, up_col2 = st.columns([1.5, 4.5])
        with up_col1:
            if st.button("Parse workbook", type="primary", width='stretch'):
                st.session_state.results = None
                st.session_state.execution_logs = []
                st.session_state.log_file_path = None
                _clear_step_widget_keys(include_extras=True)

                tmp_path = os.path.join(tempfile.gettempdir(), uploaded.name)
                with open(tmp_path, "wb") as f:
                    f.write(uploaded.getbuffer())
                st.session_state.excel_path = tmp_path

                source = ExcelSource(tmp_path)
                cases = source.load_test_cases()
                for tc in cases:
                    interpret_test_case(tc, app_profile)
                st.session_state.test_cases = cases
                for tc in cases:
                    st.session_state[f"tc_selected_{_ui_id(tc)}"] = True
                st.rerun()

    if st.session_state.test_cases:
        cases = st.session_state.test_cases
        total_cases = len(cases)
        total_steps = sum(len(tc.steps) for tc in cases)

        unknown_cases = [tc for tc in cases if any(is_unresolved_step(s) for s in tc.steps)]
        total_unknown_steps = sum(
            1 for tc in cases for s in tc.steps if is_unresolved_step(s)
        )
        ready_cases = total_cases - len(unknown_cases)

        st.markdown("<div style='height: 12px;'></div>", unsafe_allow_html=True)
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Total test cases", total_cases)
        m2.metric("Total steps", total_steps)
        m3.metric("Fully mapped", ready_cases)
        m4.metric("Review required", len(unknown_cases), delta=f"-{len(unknown_cases)}" if unknown_cases else None, delta_color="inverse")

        st.markdown("<div style='height: 8px;'></div>", unsafe_allow_html=True)

        if unknown_cases:
            st.warning(
                f"Action required: {len(unknown_cases)} test case(s) contain {total_unknown_steps} unresolved step(s). "
                "These steps could not be mapped with certainty and require manual review in the Review tab."
            )

            with st.expander(f"Review unresolved test cases ({len(unknown_cases)})", expanded=True):
                for idx, tc in enumerate(unknown_cases, 1):
                    tc_unknown = [s for s in tc.steps if is_unresolved_step(s)]
                    st.markdown(
                        f"""
                        <div style="display: flex; justify-content: space-between; align-items: center; margin-top: 6px; margin-bottom: 4px;">
                            <span style="font-weight: 600; font-family: 'Geist Mono', monospace; color: #ffffff; font-size: 13px;">{idx}. {tc.name}</span>
                            <span class="badge-clean badge-rose">{len(tc_unknown)} unresolved</span>
                        </div>
                        """,
                        unsafe_allow_html=True,
                    )
                    st.caption(f"Total steps: {len(tc.steps)} | Unresolved: {len(tc_unknown)}" + (f" | {tc.description}" if tc.description else ""))

                    for s in tc_unknown:
                        exp_str = f" &nbsp;<span style='color: #9b9b9b;'>(Expected: {s.expected_result_text})</span>" if s.expected_result_text else ""
                        st.markdown(f"&nbsp;&nbsp;&nbsp;&nbsp;• <span style='font-family: 'Geist Mono', monospace; color: #e4e4e7;'>Step {s.step_no}</span>: `{s.raw_text}`{exp_str}", unsafe_allow_html=True)
                    st.markdown("<div style='border-top: 1px solid #272727; margin: 10px 0;'></div>", unsafe_allow_html=True)
        else:
            st.success("All test cases and steps are recognized and ready for execution.")


# ==============================================================================
# TAB 2: REVIEW
# ==============================================================================
with tab_review:
    render_section_header(
        "Step mapping and suite configuration",
        "Select test cases for execution and review automated step interpretations. Overrides apply only to the current uploaded session.",
    )

    if not st.session_state.test_cases:
        st.info("Upload and parse a test workbook in the Upload tab to inspect step mappings.")
    else:
        total_tc = len(st.session_state.test_cases)
        for tc in st.session_state.test_cases:
            t_uid = _ui_id(tc)
            if f"tc_selected_{t_uid}" not in st.session_state:
                st.session_state[f"tc_selected_{t_uid}"] = True

        selected_count = sum(
            1 for tc in st.session_state.test_cases
            if st.session_state.get(f"tc_selected_{_ui_id(tc)}", True)
        )

        search_col, clear_col = st.columns([0.88, 0.12], vertical_alignment="center")
        with search_col:
            search_query = st.text_input(
                "Search test cases",
                placeholder="Search test case by name or step keyword (e.g. Closing, OPEX, TI process)...",
                key="tc_search_query",
                label_visibility="collapsed",
            )
        with clear_col:
            if search_query:
                if st.button("Clear", key="btn_clear_search", width='stretch'):
                    st.session_state["tc_search_query"] = ""
                    st.rerun()

        bar_col1, bar_col2, bar_col3, bar_col4 = st.columns([2.2, 0.9, 0.9, 2.0], vertical_alignment="center")
        bar_col1.markdown(
            f'<span class="badge-clean badge-blue" style="font-size: 12px; padding: 4px 10px;">{selected_count} of {total_tc} test cases queued</span>',
            unsafe_allow_html=True,
        )

        q = (search_query or "").strip().lower()
        filter_unknown = bar_col4.checkbox("Show only test cases requiring review", value=False)

        cases_to_show = [
            (idx, tc) for idx, tc in enumerate(st.session_state.test_cases)
            if (not filter_unknown or any(is_unresolved_step(s) for s in tc.steps))
            and (
                not q
                or q in tc.name.lower()
                or (tc.description and q in tc.description.lower())
                or any(q in s.raw_text.lower() for s in tc.steps)
            )
        ]

        if bar_col2.button("Select all", key="btn_sel_all"):
            target_cases = [tc for _, tc in cases_to_show] if (filter_unknown or q) else st.session_state.test_cases
            for tc_item in target_cases:
                st.session_state[f"tc_selected_{_ui_id(tc_item)}"] = True
            st.rerun()
        if bar_col3.button("Deselect all", key="btn_desel_all"):
            target_cases = [tc for _, tc in cases_to_show] if (filter_unknown or q) else st.session_state.test_cases
            for tc_item in target_cases:
                st.session_state[f"tc_selected_{_ui_id(tc_item)}"] = False
            st.rerun()

        if q:
            clean_q = search_query.strip()
            st.caption(f"Showing **{len(cases_to_show)}** of **{total_tc}** test cases matching `{clean_q}`")

        if not cases_to_show:
            if q:
                clean_q = search_query.strip()
                st.warning(f"No test cases found matching `{clean_q}`.")
            else:
                st.success("All test cases match your criteria.")
        else:
            for tc_idx, tc in cases_to_show:
                tc_uid = _ui_id(tc)
                has_unknown = any(is_unresolved_step(s) for s in tc.steps)
                unknown_count = sum(1 for s in tc.steps if is_unresolved_step(s))

                chk_col, exp_col = st.columns([0.045, 0.955], vertical_alignment="center")
                with chk_col:
                    new_selected = st.checkbox(
                        "Include in run",
                        key=f"tc_selected_{tc_uid}",
                        label_visibility="collapsed",
                        help=f"Include '{tc.name}' in execution run",
                    )

                status_tag = f" • {unknown_count} unresolved" if has_unknown else ""
                selection_tag = " [Queued]" if new_selected else " [Skipped]"
                label = f"{tc.name}  ({len(tc.steps)} steps{status_tag}){selection_tag}"

                with exp_col:
                    is_expanded = (
                        st.session_state.get("active_review_tc_uid") == tc_uid
                        or (has_unknown if filter_unknown else (bool(q and len(cases_to_show) <= 2)))
                    )
                    with st.expander(label, expanded=is_expanded):
                        tc_hdr_col1, tc_hdr_col2 = st.columns([5.8, 1.4], vertical_alignment="center")
                        with tc_hdr_col1:
                            status_badge = render_badge("Review required", "rose", dot=True, dot_color="#f43f5e") if has_unknown else render_badge("Ready", "emerald", dot=True, dot_color="#10b981")
                            queued_badge = render_badge("Queued", "blue") if new_selected else render_badge("Skipped", "neutral")
                            st.markdown(f"{status_badge} &nbsp; {queued_badge}" + (f" &nbsp; <span style='color:#9b9b9b; font-size:12px;'>{tc.description}</span>" if tc.description else ""), unsafe_allow_html=True)
                        with tc_hdr_col2:
                            if st.button("Delete test case", key=f"del_tc_{tc_uid}", help=f"Remove '{tc.name}' from suite"):
                                st.session_state.test_cases.pop(tc_idx)
                                _clear_step_widget_keys(tc_uid=tc_uid)
                                st.rerun()

                        if not new_selected:
                            st.caption("This test case is unselected and will be skipped during execution.")

                        if not tc.steps:
                            st.caption("No steps remain in this test case.")

                        st.markdown("<div style='height: 4px;'></div>", unsafe_allow_html=True)

                        total_tc_steps = len(tc.steps)
                        for s_idx, step in enumerate(tc.steps):
                            s_uid = _ui_id(step)
                            if step.substeps:
                                p_badge = render_badge("Compound step", "blue")
                                p_col1, p_up, p_down, p_col2 = st.columns([5.7, 0.35, 0.35, 0.6], vertical_alignment="center")
                                p_col1.markdown(f"{p_badge} &nbsp;<strong>Step {step.step_no}</strong>: {step.raw_text} <span style='color:#9b9b9b; font-size:12px;'>({len(step.substeps)} sub-actions)</span>", unsafe_allow_html=True)
                                if p_up.button("↑", key=f"up_parent_{tc_uid}_{s_uid}", disabled=(s_idx == 0), help=f"Move Step {step.step_no} up"):
                                    move_step_in_test_case(tc, s_idx, -1)
                                    st.session_state["active_review_tc_uid"] = tc_uid
                                    st.rerun()
                                if p_down.button("↓", key=f"down_parent_{tc_uid}_{s_uid}", disabled=(s_idx == total_tc_steps - 1), help=f"Move Step {step.step_no} down"):
                                    move_step_in_test_case(tc, s_idx, 1)
                                    st.session_state["active_review_tc_uid"] = tc_uid
                                    st.rerun()
                                if p_col2.button("Delete", key=f"del_parent_{tc_uid}_{s_uid}", help=f"Delete Step {step.step_no}"):
                                    tc.steps.pop(s_idx)
                                    renumber_steps(tc)
                                    st.session_state["active_review_tc_uid"] = tc_uid
                                    _clear_step_widget_keys(tc_uid=tc_uid, step_uid=s_uid)
                                    st.rerun()

                                st.markdown("<div style='border-left: 2px solid #272727; padding-left: 12px; margin: 6px 0 10px 8px;'>", unsafe_allow_html=True)
                                for sub_i, substep in enumerate(step.substeps, 1):
                                    sub_uid = _ui_id(substep)
                                    sub_cols = st.columns([0.15, 2.35, 1.15, 2.35, 0.5, 0.5], vertical_alignment="center")
                                    sub_cols[0].markdown("")
                                    sub_flag = render_badge("Unresolved", "rose") if substep.action_type == ActionType.UNKNOWN else (render_badge("Review", "amber") if substep.interpretation_confidence < 0.8 else render_badge("OK", "emerald"))
                                    sub_cols[1].markdown(f"{sub_flag} &nbsp;<strong>Step {step.step_no}.{sub_i}</strong>: {substep.raw_text}", unsafe_allow_html=True)
                                    action_choices = [a.value for a in ActionType if a != ActionType.COMPOUND]
                                    current_act = substep.action_type.value if substep.action_type != ActionType.COMPOUND else "SELECT"
                                    new_sub_action = sub_cols[2].selectbox(
                                        "Action", action_choices,
                                        index=action_choices.index(current_act) if current_act in action_choices else 0,
                                        key=f"sub_action_{tc_uid}_{s_uid}_{sub_uid}",
                                        label_visibility="collapsed",
                                    )
                                    if new_sub_action == ActionType.UPDATE_FIELD.value or bool(substep.value):
                                        t_col, v_col = sub_cols[3].columns([1, 1.1])
                                        new_sub_target = t_col.text_input(
                                            "Target", value=substep.target, placeholder="Field name",
                                            key=f"sub_target_{tc_uid}_{s_uid}_{sub_uid}",
                                            label_visibility="collapsed",
                                        )
                                        new_sub_val = v_col.text_input(
                                            "Value", value=substep.value, placeholder="Value",
                                            key=f"sub_val_{tc_uid}_{s_uid}_{sub_uid}",
                                            label_visibility="collapsed",
                                        )
                                    else:
                                        new_sub_target = sub_cols[3].text_input(
                                            "Target", value=substep.target, placeholder="Target",
                                            key=f"sub_target_{tc_uid}_{s_uid}_{sub_uid}",
                                            label_visibility="collapsed",
                                        )
                                        new_sub_val = substep.value

                                    if sub_cols[4].button("Save", key=f"sub_save_{tc_uid}_{s_uid}_{sub_uid}"):
                                        substep.action_type = ActionType(new_sub_action)
                                        substep.target = st.session_state.get(f"sub_target_{tc_uid}_{s_uid}_{sub_uid}", substep.target)
                                        substep.value = st.session_state.get(f"sub_val_{tc_uid}_{s_uid}_{sub_uid}", new_sub_val)
                                        substep.interpretation_confidence = 1.0
                                        substep.interpretation_source = "manual"
                                        st.session_state["active_review_tc_uid"] = tc_uid
                                        save_override(st.session_state.app_profile, substep.raw_text, substep.action_type, substep.target, value=substep.value)
                                        st.success(f"Saved override for sub-step {step.step_no}.{sub_i} (current session only)")
                                    if sub_cols[5].button("Delete", key=f"sub_del_{tc_uid}_{s_uid}_{sub_uid}"):
                                        step.substeps.pop(sub_i - 1)
                                        if not step.substeps:
                                            tc.steps.pop(s_idx)
                                            renumber_steps(tc)
                                        st.session_state["active_review_tc_uid"] = tc_uid
                                        _clear_step_widget_keys(tc_uid=tc_uid, step_uid=f"{s_uid}_{sub_uid}")
                                        st.rerun()
                                st.markdown("</div>", unsafe_allow_html=True)
                            else:
                                cols = st.columns([2.15, 1.05, 1.95, 0.35, 0.35, 0.55, 0.6], vertical_alignment="center")
                                s_flag = render_badge("Unresolved", "rose") if step.action_type == ActionType.UNKNOWN else (render_badge("Review", "amber") if step.interpretation_confidence < 0.8 else render_badge("OK", "emerald"))
                                cols[0].markdown(f"{s_flag} &nbsp;<strong>Step {step.step_no}</strong>: {step.raw_text}", unsafe_allow_html=True)
                                action_choices = [a.value for a in ActionType if a != ActionType.COMPOUND]
                                current_act = step.action_type.value if step.action_type != ActionType.COMPOUND else "CLICK"
                                new_action = cols[1].selectbox(
                                    "Action", action_choices,
                                    index=action_choices.index(current_act) if current_act in action_choices else 0,
                                    key=f"action_{tc_uid}_{s_uid}",
                                    label_visibility="collapsed",
                                )

                                if new_action == ActionType.NAVIGATE.value and step.target:
                                    import re as _re
                                    segments = [seg.strip() for seg in _re.split(r'\s*(?:>>|->)\s*', step.target) if seg.strip()]
                                    if len(segments) > 1:
                                        cols[2].markdown(render_breadcrumbs(segments), unsafe_allow_html=True)
                                    else:
                                        cols[2].text_input("Target", value=step.target, key=f"target_{tc_uid}_{s_uid}", label_visibility="collapsed")
                                    new_val = step.value
                                elif new_action == ActionType.UPDATE_FIELD.value or bool(step.value):
                                    t_col, v_col = cols[2].columns([1, 1.1])
                                    new_target = t_col.text_input(
                                        "Target", value=step.target, placeholder="Field name",
                                        key=f"target_{tc_uid}_{s_uid}",
                                        label_visibility="collapsed",
                                    )
                                    new_val = v_col.text_input(
                                        "Value", value=step.value, placeholder="Value",
                                        key=f"val_{tc_uid}_{s_uid}",
                                        label_visibility="collapsed",
                                    )
                                else:
                                    new_target = cols[2].text_input("Target", value=step.target, key=f"target_{tc_uid}_{s_uid}", label_visibility="collapsed")
                                    new_val = step.value

                                if cols[3].button("↑", key=f"up_{tc_uid}_{s_uid}", disabled=(s_idx == 0), help=f"Move Step {step.step_no} up"):
                                    move_step_in_test_case(tc, s_idx, -1)
                                    st.session_state["active_review_tc_uid"] = tc_uid
                                    st.rerun()

                                if cols[4].button("↓", key=f"down_{tc_uid}_{s_uid}", disabled=(s_idx == total_tc_steps - 1), help=f"Move Step {step.step_no} down"):
                                    move_step_in_test_case(tc, s_idx, 1)
                                    st.session_state["active_review_tc_uid"] = tc_uid
                                    st.rerun()

                                if cols[5].button("Save", key=f"save_{tc_uid}_{s_uid}"):
                                    step.action_type = ActionType(new_action)
                                    if step.action_type != ActionType.NAVIGATE:
                                        step.target = st.session_state.get(f"target_{tc_uid}_{s_uid}", step.target)
                                    step.value = st.session_state.get(f"val_{tc_uid}_{s_uid}", new_val)
                                    step.interpretation_confidence = 1.0
                                    step.interpretation_source = "manual"
                                    st.session_state["active_review_tc_uid"] = tc_uid
                                    save_override(st.session_state.app_profile, step.raw_text, step.action_type, step.target, value=step.value)
                                    st.success("Override saved for this session.")

                                if cols[6].button("Delete", key=f"del_{tc_uid}_{s_uid}"):
                                    tc.steps.pop(s_idx)
                                    renumber_steps(tc)
                                    st.session_state["active_review_tc_uid"] = tc_uid
                                    _clear_step_widget_keys(tc_uid=tc_uid, step_uid=s_uid)
                                    st.rerun()

                        # --- Add new ordered step directly on the Review page ---
                        st.markdown("<div style='border-top: 1px solid #272727; margin: 12px 0 8px 0;'></div>", unsafe_allow_html=True)
                        st.markdown("<div style='font-size: 12px; font-weight: 600; color: #e4e4e7; margin-bottom: 6px;'>Add new step to this test case</div>", unsafe_allow_html=True)

                        add_action_choices = ["Auto-detect"] + [
                            a.value for a in ActionType if a not in (ActionType.COMPOUND, ActionType.UNKNOWN)
                        ]
                        pos_options = [f"At end (Step {total_tc_steps + 1})"] + [
                            f"Before Step {k} (as Step {k})" for k in range(1, total_tc_steps + 1)
                        ]

                        a_col1, a_col2, a_col3, a_col4 = st.columns([2.7, 1.15, 1.35, 0.8], vertical_alignment="bottom")
                        new_step_raw = a_col1.text_input(
                            "Step description",
                            placeholder="e.g. Input in pFile 'drive' or Click Run or Verify process",
                            key=f"new_step_text_{tc_uid}",
                        )
                        new_step_act = a_col2.selectbox(
                            "Action mapping",
                            add_action_choices,
                            index=0,
                            key=f"new_step_action_{tc_uid}",
                        )
                        new_step_pos_label = a_col3.selectbox(
                            "Insert position",
                            pos_options,
                            index=0,
                            key=f"new_step_pos_{tc_uid}",
                        )
                        add_clicked = a_col4.button(
                            "Add step",
                            key=f"add_step_btn_{tc_uid}",
                            type="primary",
                            width='stretch',
                        )

                        manual_target_val = ""
                        manual_input_val = ""
                        if new_step_act != "Auto-detect":
                            m_col1, m_col2 = st.columns([1.2, 1.2])
                            manual_target_val = m_col1.text_input(
                                "Target (optional)",
                                placeholder="Button, tab, field name, or path...",
                                key=f"new_step_target_{tc_uid}",
                            )
                            if new_step_act in (ActionType.UPDATE_FIELD.value, ActionType.EXECUTE_PROCESS.value):
                                manual_input_val = m_col2.text_input(
                                    "Value (optional)",
                                    placeholder="Value to enter...",
                                    key=f"new_step_val_{tc_uid}",
                                )

                        if add_clicked:
                            standalone_ok = new_step_act in (
                                ActionType.VERIFY_SUCCESS.value,
                                ActionType.VERIFY_CUBE_DATA.value,
                                ActionType.VERIFY_PROCESS.value,
                                ActionType.CONFIRM_POPUP.value,
                                ActionType.SCREENSHOT.value,
                                ActionType.LOGIN.value,
                            )
                            if not (new_step_raw or "").strip() and not (manual_target_val or "").strip() and not standalone_ok:
                                st.warning("Please enter a step description or target before adding.")
                            else:
                                pos_num = None
                                if new_step_pos_label.startswith("Before Step "):
                                    try:
                                        pos_num = int(new_step_pos_label.split()[2])
                                    except Exception:
                                        pos_num = None
                                insert_step_in_test_case(
                                    tc,
                                    raw_text=new_step_raw,
                                    position_1_based=pos_num,
                                    app_profile=st.session_state.app_profile,
                                    action_type=new_step_act,
                                    target=manual_target_val,
                                    value=manual_input_val,
                                )
                                st.session_state["active_review_tc_uid"] = tc_uid
                                for k_clr in (
                                    f"new_step_text_{tc_uid}",
                                    f"new_step_action_{tc_uid}",
                                    f"new_step_pos_{tc_uid}",
                                    f"new_step_target_{tc_uid}",
                                    f"new_step_val_{tc_uid}",
                                ):
                                    st.session_state.pop(k_clr, None)
                                st.rerun()

# ==============================================================================
# TAB 3: RUN
# ==============================================================================
with tab_run:
    render_section_header(
        "Execution environment and runner",
        "Configure target application credentials, browser runtime, and launch automated end to end execution.",
    )

    if not st.session_state.test_cases:
        st.info("Upload and parse a test workbook in the Upload tab to configure and run tests.")
    else:
        selected_test_cases = [
            tc for tc in st.session_state.test_cases
            if st.session_state.get(f"tc_selected_{_ui_id(tc)}", True)
        ]
        total_tc = len(st.session_state.test_cases)
        selected_count = len(selected_test_cases)

        if selected_count == 0:
            st.error("No test cases selected for execution. Please select at least one test case in the Review tab.")
        else:
            if selected_count < total_tc:
                st.info(f"Partial run queued: {selected_count} of {total_tc} test cases will execute ({total_tc - selected_count} skipped).")
            else:
                st.success(f"Full suite queued: All {total_tc} test cases will execute.")

            with st.expander(f"Queued test cases ({selected_count})", expanded=False):
                for i, tc in enumerate(selected_test_cases, 1):
                    st.markdown(f"**{i}.** `{tc.name}` <span style='color:#9b9b9b;'>({len(tc.steps)} steps)</span>", unsafe_allow_html=True)

        unresolved_selected = sum(
            1 for tc in selected_test_cases for s in tc.steps
            if is_unresolved_step(s)
        )
        if unresolved_selected:
            st.warning(f"Action required: {unresolved_selected} step(s) in selected test cases are unresolved. Fix them in the Review tab before running.")

        profile = load_profile(st.session_state.app_profile)

        with st.form("run_form"):
            base_url = st.text_input(
                "Target application URL",
                value=st.session_state.get("run_base_url", ""),
                placeholder="https://your-paw-instance.domain.com/",
                key="run_base_url",
                help="Enter the URL of your Planning Analytics Workspace or web application.",
            )
            c_cred1, c_cred2 = st.columns(2)
            with c_cred1:
                username = st.text_input(
                    "Username",
                    value=st.session_state.get("run_username", ""),
                    key="run_username",
                )
            with c_cred2:
                password = st.text_input(
                    "Password",
                    type="password",
                    value=st.session_state.get("run_password", ""),
                    key="run_password",
                )

            c_opt1, c_opt2 = st.columns(2)
            with c_opt1:
                if "run_process_timeout_mins" not in st.session_state:
                    st.session_state["run_process_timeout_mins"] = 200
                process_timeout_mins = st.number_input(
                    "Process execution wait timeout (minutes)",
                    min_value=1,
                    max_value=600,
                    step=5,
                    key="run_process_timeout_mins",
                    help="Maximum wait time for long running TM1 processes (default 200 mins) before timeout.",
                )
            with c_opt2:
                browser_choice = st.selectbox(
                    "Browser engine",
                    options=["Microsoft Edge (Recommended)", "Google Chrome", "Chromium (Bundled)"],
                    index=0,
                    key="run_browser_choice",
                    help="Microsoft Edge is recommended on Windows enterprise workstations.",
                )

            show_browser_supported = not (
                sys.platform.startswith("linux")
                and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
            )
            show_browser = st.checkbox(
                "Launch visible browser window (uncheck for headless mode)"
                if show_browser_supported
                else "Visible browser window unavailable on this host",
                value=st.session_state.get("run_show_browser", show_browser_supported),
                key="run_show_browser",
                disabled=not show_browser_supported,
                help=(
                    "Hosted Linux environments have no display server, so browser automation runs headless."
                    if not show_browser_supported
                    else "Show the browser on this Windows desktop while tests run."
                ),
            )

            btn_label = f"Launch execution ({selected_count} test cases)"
            run_clicked = st.form_submit_button(
                btn_label,
                disabled=bool(unresolved_selected) or selected_count == 0 or bg_runner.is_running(),
            )

        active_snap = bg_runner.snapshot()
        should_attach_runner = False
        if run_clicked:
            if bg_runner.is_running():
                st.warning("An execution is already running in the background. Live status is shown below.")
                should_attach_runner = True
            elif not base_url.strip():
                st.error("Please enter the target application URL.")
            elif not username.strip():
                st.error("Please enter your username.")
            elif selected_count == 0:
                st.error("No test cases selected for execution.")
            else:
                browser_map = {
                    "Microsoft Edge (Recommended)": "msedge",
                    "Google Chrome": "chrome",
                    "Chromium (Bundled)": "chromium",
                }
                selected_browser_channel = browser_map.get(browser_choice, "msedge")
                st.session_state.results = None
                st.session_state.execution_logs = []
                active_snap = bg_runner.start_job(
                    excel_path=st.session_state.excel_path,
                    app_profile=st.session_state.app_profile,
                    base_url=base_url.strip(),
                    username=username.strip(),
                    password=password,
                    show_browser=show_browser,
                    browser_channel=selected_browser_channel,
                    auth_timeout_seconds=60,
                    process_timeout_minutes=int(process_timeout_mins),
                    test_cases=selected_test_cases,
                )
                st.session_state.log_file_path = active_snap["log_file_path"]
                should_attach_runner = True
        elif active_snap is not None and (active_snap["running"] or (active_snap["done"] and not active_snap["ui_finalized"])):
            should_attach_runner = True

        if should_attach_runner and active_snap is not None:
            server_port = active_snap["server_port"]
            total = max(active_snap["total"], 1)
            progress = st.progress(min(1.0, active_snap["completed"] / total))

            stat_col, stop_col = st.columns([0.78, 0.22], vertical_alignment="center")
            with stat_col:
                status_area = st.empty()
            with stop_col:
                stop_area = st.empty()
                if active_snap["running"]:
                    stop_area.markdown(
                        f"""
                        <div style="display: flex; justify-content: flex-end; align-items: center; margin-top: 2px;">
                            <button id="paw-stop-button" type="button" style="
                                background: rgba(244, 63, 94, 0.12);
                                color: #fb7185;
                                border: 1px solid rgba(244, 63, 94, 0.35);
                                padding: 8px 14px;
                                font-family: 'Geist', sans-serif;
                                font-size: 13px;
                                font-weight: 600;
                                border-radius: 8px;
                                cursor: pointer;
                                width: 100%;
                                transition: all 0.2s cubic-bezier(0.22, 1, 0.36, 1);
                                display: flex;
                                align-items: center;
                                justify-content: center;
                                gap: 6px;
                            ">
                                <span id="paw-stop-idle" style="display: inline-flex; align-items: center; gap: 6px;">
                                    <svg width="12" height="12" viewBox="0 0 24 24" fill="currentColor"><rect x="4" y="4" width="16" height="16" rx="2"/></svg>
                                    <span>Stop execution</span>
                                </span>
                                <span id="paw-stop-stopping" style="display: none;">Stopping...</span>
                            </button>
                        </div>
                        """,
                        unsafe_allow_html=True,
                    )

            def render_log_html(lines: list) -> str:
                import html
                rows = []
                for line in lines:
                    esc = html.escape(line)
                    if "PASS" in line or "SUCCESS" in line or "complete" in line.lower():
                        c = "#34d399"
                        w = "600"
                    elif "FAIL" in line or "Error" in line or "exception" in line.lower():
                        c = "#fb7185"
                        w = "600"
                    elif "Step" in line or "Action" in line or "Navigate" in line:
                        c = "#60a5fa"
                        w = "500"
                    elif "STOP" in line:
                        c = "#fbbf24"
                        w = "600"
                    elif "Start" in line or "Ready" in line or "Suite" in line:
                        c = "#c084fc"
                        w = "500"
                    else:
                        c = "#9b9b9b"
                        w = "normal"
                    rows.append(f'<div style="color:{c};font-weight:{w};margin-bottom:2px;line-height:1.5;font-family:monospace;">{esc}</div>')
                content = "".join(rows)
                return f"""
                <div id="paw-live-logs-container">
                    {content}
                </div>
                """

            st.markdown(
                """
                <div style="display: flex; justify-content: space-between; align-items: center; margin-top: 10px; margin-bottom: 8px; padding: 0 2px;">
                    <div style="display: flex; align-items: center; gap: 8px;">
                        <span style="font-weight: 600; font-size: 13px; color: #ffffff;">Live terminal output</span>
                        <span class="badge-clean badge-emerald">
                            <span class="status-live-dot"></span> LIVE
                        </span>
                    </div>
                    <div style="display: flex; align-items: center; gap: 10px;">
                        <button id="paw-autoscroll-chk" type="button" role="checkbox" aria-checked="true"
                                style="display: inline-flex; align-items: center; gap: 6px; background: transparent; border: none; padding: 2px 4px; font-size: 12px; color: #e4e4e7; font-weight: 500; cursor: pointer; user-select: none;">
                            <span id="paw-autoscroll-box" style="display: inline-flex; align-items: center; justify-content: center; width: 14px; height: 14px; border-radius: 3px; background: #3b82f6; border: 1px solid #3b82f6; color: #ffffff; font-size: 10px; font-weight: 700; line-height: 1;"><span id="paw-autoscroll-tick">&#10003;</span></span>
                            <span>Auto-scroll</span>
                        </button>
                        <button id="paw-jump-bottom-btn" type="button"
                                style="
                                    background: #181818;
                                    color: #f4f4f5;
                                    border: 1px solid #272727;
                                    border-radius: 6px;
                                    padding: 4px 10px;
                                    font-size: 12px;
                                    font-weight: 500;
                                    cursor: pointer;
                                    transition: all 0.2s cubic-bezier(0.22, 1, 0.36, 1);
                                ">
                            Bottom
                        </button>
                        <button id="paw-copy-logs-btn" type="button"
                                style="
                                    background: #181818;
                                    color: #f4f4f5;
                                    border: 1px solid #272727;
                                    border-radius: 6px;
                                    padding: 4px 10px;
                                    font-size: 12px;
                                    font-weight: 500;
                                    cursor: pointer;
                                    transition: all 0.2s cubic-bezier(0.22, 1, 0.36, 1);
                                ">
                            <span id="paw-copy-idle" style="display: inline;">Copy</span>
                            <span id="paw-copy-done" style="display: none;">Copied</span>
                        </button>
                    </div>
                </div>
                """,
                unsafe_allow_html=True,
            )
            log_box = st.empty()
            components.html(
                f"""
                <script>
                (function() {{
                    const parentWin = window.parent;
                    const parentDoc = parentWin.document;
                    const stopUrl = "http://127.0.0.1:{server_port}/stop";
                    parentWin.__pawAutoScroll = true;

                    function syncAutoScrollToggle() {{
                        const enabled = Boolean(parentWin.__pawAutoScroll);
                        const chk = parentDoc.getElementById("paw-autoscroll-chk");
                        const box = parentDoc.getElementById("paw-autoscroll-box");
                        const tick = parentDoc.getElementById("paw-autoscroll-tick");
                        if (chk) {{
                            chk.setAttribute("aria-checked", enabled ? "true" : "false");
                            chk.dataset.checked = enabled ? "true" : "false";
                        }}
                        if (box) {{
                            box.style.background = enabled ? "#3b82f6" : "#181818";
                            box.style.borderColor = enabled ? "#3b82f6" : "#52525b";
                        }}
                        if (tick) {{
                            tick.style.opacity = enabled ? "1" : "0";
                        }}
                    }}

                    function scrollLogsToBottom() {{
                        const c = parentDoc.getElementById("paw-live-logs-container");
                        if (!c) return;
                        const seq = (Number(c.dataset.progSeq || "0") + 1);
                        c.dataset.progSeq = String(seq);
                        c.dataset.progScrolling = "1";
                        const targetTop = Math.max(0, c.scrollHeight - c.clientHeight);
                        c.scrollTop = targetTop;
                        c.dataset.lastScrollHeight = String(c.scrollHeight);
                        c.dataset.lastBottomTop = String(targetTop);
                        c.dataset.lastObservedTop = String(c.scrollTop);
                        setTimeout(function() {{
                            if (c.dataset.progSeq === String(seq)) {{
                                c.dataset.progScrolling = "0";
                            }}
                        }}, 180);
                    }}

                    function copyTextReliable(text, btn) {{
                        function markCopied() {{
                            const idleEl = parentDoc.getElementById("paw-copy-idle");
                            const doneEl = parentDoc.getElementById("paw-copy-done");
                            if (idleEl) idleEl.style.display = "none";
                            if (doneEl) doneEl.style.display = "inline";
                            btn.style.borderColor = "#10b981";
                            btn.style.color = "#34d399";
                            setTimeout(function() {{
                                if (idleEl) idleEl.style.display = "inline";
                                if (doneEl) doneEl.style.display = "none";
                                btn.style.borderColor = "#272727";
                                btn.style.color = "#f4f4f5";
                            }}, 1500);
                        }}
                        function fallbackCopy() {{
                            const stMain = parentDoc.querySelector('[data-testid="stMain"]');
                            const stApp = parentDoc.querySelector('[data-testid="stAppViewContainer"]');
                            const savedMainTop = stMain ? stMain.scrollTop : 0;
                            const savedAppTop = stApp ? stApp.scrollTop : 0;
                            const savedWinX = parentWin.scrollX || 0;
                            const savedWinY = parentWin.scrollY || 0;
                            const ta = parentDoc.createElement("textarea");
                            ta.value = text;
                            ta.setAttribute("readonly", "");
                            ta.style.position = "fixed";
                            ta.style.top = "0";
                            ta.style.left = "0";
                            ta.style.width = "1px";
                            ta.style.height = "1px";
                            ta.style.opacity = "0";
                            ta.style.pointerEvents = "none";
                            parentDoc.body.appendChild(ta);
                            try {{
                                ta.focus({{ preventScroll: true }});
                            }} catch (e) {{}}
                            ta.select();
                            ta.setSelectionRange(0, ta.value.length);
                            let ok = false;
                            try {{
                                ok = parentDoc.execCommand("copy");
                            }} catch (e) {{}}
                            parentDoc.body.removeChild(ta);
                            if (stMain) stMain.scrollTop = savedMainTop;
                            if (stApp) stApp.scrollTop = savedAppTop;
                            if (parentWin.scrollY !== savedWinY || parentWin.scrollX !== savedWinX) {{
                                parentWin.scrollTo(savedWinX, savedWinY);
                            }}
                            if (ok) markCopied();
                        }}
                        try {{
                            if (parentWin.navigator && parentWin.navigator.clipboard && parentWin.isSecureContext) {{
                                parentWin.navigator.clipboard.writeText(text).then(markCopied).catch(fallbackCopy);
                                return;
                            }}
                        }} catch (e) {{}}
                        fallbackCopy();
                    }}

                    function attachControls() {{
                        const btn = parentDoc.getElementById("paw-stop-button");
                        if (btn && !btn.dataset.stopAttached) {{
                            btn.dataset.stopAttached = "true";
                            btn.addEventListener("click", function(e) {{
                                e.preventDefault();
                                e.stopPropagation();
                                const stopIdle = parentDoc.getElementById("paw-stop-idle");
                                const stopBusy = parentDoc.getElementById("paw-stop-stopping");
                                if (stopIdle) stopIdle.style.display = "none";
                                if (stopBusy) stopBusy.style.display = "inline";
                                btn.style.backgroundColor = "rgba(244, 63, 94, 0.3)";
                                btn.style.borderColor = "rgba(244, 63, 94, 0.6)";
                                btn.style.color = "#ffffff";
                                btn.disabled = true;

                                try {{
                                    const img = new Image();
                                    img.src = stopUrl + "?t=" + Date.now();
                                }} catch (err) {{}}

                                try {{
                                    navigator.sendBeacon(stopUrl);
                                }} catch (err) {{}}

                                try {{
                                    fetch(stopUrl, {{ mode: "no-cors", cache: "no-store" }});
                                }} catch (err) {{}}
                            }});
                        }}

                        const chk = parentDoc.getElementById("paw-autoscroll-chk");
                        if (chk && !chk.dataset.bound) {{
                            chk.dataset.bound = "1";
                            syncAutoScrollToggle();
                            chk.addEventListener("click", function(e) {{
                                e.preventDefault();
                                e.stopPropagation();
                                parentWin.__pawAutoScroll = !Boolean(parentWin.__pawAutoScroll);
                                syncAutoScrollToggle();
                                if (parentWin.__pawAutoScroll) {{
                                    scrollLogsToBottom();
                                }}
                            }});
                        }}

                        const bottomBtn = parentDoc.getElementById("paw-jump-bottom-btn");
                        if (bottomBtn && !bottomBtn.dataset.bound) {{
                            bottomBtn.dataset.bound = "1";
                            bottomBtn.addEventListener("click", function(e) {{
                                e.preventDefault();
                                e.stopPropagation();
                                parentWin.__pawAutoScroll = true;
                                syncAutoScrollToggle();
                                scrollLogsToBottom();
                            }});
                        }}

                        const copyBtn = parentDoc.getElementById("paw-copy-logs-btn");
                        if (copyBtn && !copyBtn.dataset.bound) {{
                            copyBtn.dataset.bound = "1";
                            copyBtn.addEventListener("click", function(e) {{
                                e.preventDefault();
                                e.stopPropagation();
                                const c = parentDoc.getElementById("paw-live-logs-container");
                                if (!c) return;
                                let text = "";
                                if (c.children && c.children.length > 0) {{
                                    text = Array.from(c.children).map(function(row) {{
                                        return row.innerText || row.textContent || "";
                                    }}).join("\\n");
                                }} else {{
                                    text = c.innerText || c.textContent || "";
                                }}
                                copyTextReliable(text, copyBtn);
                            }});
                        }}

                        const logEl = parentDoc.getElementById("paw-live-logs-container");
                        if (logEl) {{
                            const isNewNode = logEl.dataset.bound !== "1";
                            if (isNewNode) {{
                                logEl.dataset.bound = "1";
                                logEl.addEventListener("wheel", function(e) {{
                                    if (e.deltaY < 0 && parentWin.__pawAutoScroll) {{
                                        parentWin.__pawAutoScroll = false;
                                        syncAutoScrollToggle();
                                    }}
                                }}, {{ passive: true }});
                                logEl.addEventListener("scroll", function() {{
                                    const prevTop = Number(logEl.dataset.lastObservedTop || "0");
                                    logEl.dataset.lastObservedTop = String(logEl.scrollTop);
                                    const dist = logEl.scrollHeight - logEl.scrollTop - logEl.clientHeight;
                                    const atBottom = dist < 35;
                                    if (atBottom) {{
                                        if (!parentWin.__pawAutoScroll && logEl.dataset.progScrolling !== "1") {{
                                            parentWin.__pawAutoScroll = true;
                                            syncAutoScrollToggle();
                                        }}
                                        return;
                                    }}
                                    if (logEl.dataset.progScrolling === "1") return;
                                    if (parentWin.__pawAutoScroll) {{
                                        parentWin.__pawAutoScroll = false;
                                        syncAutoScrollToggle();
                                    }}
                                }});
                            }}
                            if (!isNewNode && parentWin.__pawAutoScroll && logEl.dataset.progScrolling !== "1") {{
                                const expectedBottom = Number(logEl.dataset.lastBottomTop || "0");
                                if (expectedBottom > 35 && logEl.scrollTop < expectedBottom - 35) {{
                                    parentWin.__pawAutoScroll = false;
                                    syncAutoScrollToggle();
                                }}
                            }}
                            if (parentWin.__pawAutoScroll && (isNewNode || logEl.dataset.lastScrollHeight !== String(logEl.scrollHeight))) {{
                                scrollLogsToBottom();
                            }}
                        }}
                    }}

                    attachControls();

                    const checkInterval = setInterval(attachControls, 150);

                    const observer = new MutationObserver(() => {{
                        requestAnimationFrame(attachControls);
                    }});
                    observer.observe(parentDoc.body, {{
                        childList: true,
                        subtree: true
                    }});

                    window.addEventListener('pagehide', () => {{
                        clearInterval(checkInterval);
                        observer.disconnect();
                    }});
                }})();
                </script>
                """,
                height=0,
            )

            status_area.markdown(
                f"<strong>Execution:</strong> {render_badge('Running' if active_snap['running'] else 'Finalizing', 'blue', dot=True, dot_color='#3b82f6')} <span style='color:#9b9b9b;'>({active_snap['completed']}/{total} test cases completed)</span>",
                unsafe_allow_html=True,
            )

            last_log_count = -1
            last_completed = -1
            try:
                while True:
                    cur_snap = bg_runner.snapshot()
                    if not cur_snap:
                        break
                    logs_cur = cur_snap["logs"]
                    if len(logs_cur) != last_log_count:
                        last_log_count = len(logs_cur)
                        st.session_state.execution_logs = logs_cur
                        log_box.markdown(render_log_html(logs_cur), unsafe_allow_html=True)
                    if cur_snap["completed"] != last_completed:
                        last_completed = cur_snap["completed"]
                        progress.progress(min(1.0, cur_snap["completed"] / total))
                        if cur_snap["last_case"]:
                            last_st = cur_snap["last_status"]
                            badge_var = "emerald" if last_st == "PASS" else ("amber" if last_st == "STOPPED" else "rose")
                            status_area.markdown(
                                f"<strong>Execution:</strong> {render_badge(last_st, badge_var, dot=True, dot_color='#10b981' if last_st=='PASS' else '#f43f5e')} <code>{cur_snap['last_case']}</code> <span style='color:#9b9b9b;'>({cur_snap['completed']}/{total} completed)</span>",
                                unsafe_allow_html=True,
                            )
                    if not cur_snap["running"]:
                        active_snap = cur_snap
                        break
                    time.sleep(0.35)
            except BaseException as ui_exc:
                # If Streamlit aborts this UI render (e.g. browser tab throttled or WebSocket disconnected),
                # exit ONLY the UI polling loop while the background worker thread continues uninterrupted.
                if not isinstance(ui_exc, Exception):
                    raise

            final_snap = bg_runner.snapshot() or active_snap
            if final_snap and final_snap["done"]:
                results = final_snap["results"]
                st.session_state.results = results
                st.session_state.execution_logs = list(final_snap["logs"])
                st.session_state.log_file_path = final_snap["log_file_path"]
                bg_runner.mark_ui_finalized()
                _invalidate_history_cache()
                log_box.markdown(render_log_html(final_snap["logs"]), unsafe_allow_html=True)
                progress.progress(1.0 if not final_snap["stop_requested"] else min(1.0, final_snap["completed"] / total))

                if final_snap["error"]:
                    status_area.error(f"Execution error: {final_snap['error']}")
                    st.error(f"Execution error: {final_snap['error']}")
                    stop_area.empty()
                elif final_snap["stop_requested"] or any(r.status == "STOPPED" for r in results):
                    status_area.warning(f"Testing stopped by user — {len(results)} test case(s) evaluated.")
                    stop_area.markdown(
                        """
                        <div style="display: flex; justify-content: flex-end; align-items: center; margin-top: 2px;">
                            <button type="button" disabled style="
                                background: #181818;
                                color: #9b9b9b;
                                border: 1px solid #272727;
                                padding: 8px 14px;
                                font-size: 13px;
                                font-weight: 500;
                                border-radius: 8px;
                                width: 100%;
                                cursor: not-allowed;
                                display: flex;
                                align-items: center;
                                justify-content: center;
                            ">
                                Execution stopped
                            </button>
                        </div>
                        """,
                        unsafe_allow_html=True,
                    )
                    components.html(
                        """
                        <script>
                        (function() {
                            setTimeout(function() {
                                const parentDoc = window.parent.document;
                                const tabs = parentDoc.querySelectorAll('[role="tab"]');
                                for (const t of tabs) {
                                    if (t.innerText && t.innerText.includes("Results")) {
                                        t.click();
                                        break;
                                    }
                                }
                            }, 500);
                        })();
                        </script>
                        """,
                        height=0,
                    )
                else:
                    status_area.success(f"Suite execution complete — {len(results)} test case(s) executed. View Results.")
                    stop_area.empty()

# ==============================================================================
# TAB 4: RESULTS
# ==============================================================================
with tab_results:
    render_section_header(
        "Execution results and artifacts",
        "Review test outcomes, step level diagnostics, failure screenshots, and export structured Excel and ZIP packages.",
    )

    if not st.session_state.results:
        st.info("No test execution results available. Launch a test run in the Run tab to generate outcome reports.")
    else:
        results = st.session_state.results
        passed = sum(1 for r in results if r.status == "PASS")
        failed = sum(1 for r in results if r.status == "FAIL")
        skipped = sum(1 for r in results if r.status == "SKIPPED")
        stopped = sum(1 for r in results if r.status == "STOPPED")

        render_pass_rate_bar(passed, len(results))

        if stopped:
            c1, c2, c3, c4 = st.columns(4)
            c1.metric("Passed", passed)
            c2.metric("Failed", failed)
            c3.metric("Stopped", stopped)
            c4.metric("Skipped", skipped)
        else:
            c1, c2, c3 = st.columns(3)
            c1.metric("Passed", passed)
            c2.metric("Failed", failed)
            c3.metric("Skipped", skipped)

        st.markdown("<div style='height: 12px;'></div>", unsafe_allow_html=True)

        for r in results:
            badge_map = {
                "PASS": ("Passed", "emerald", "#10b981"),
                "FAIL": ("Failed", "rose", "#f43f5e"),
                "SKIPPED": ("Skipped", "neutral", "#9b9b9b"),
                "STOPPED": ("Stopped", "amber", "#f59e0b"),
            }
            lbl, var, dot_c = badge_map.get(r.status, (r.status, "neutral", "#9b9b9b"))
            b_html = render_badge(lbl, var, dot=True, dot_color=dot_c)

            with st.expander(f"{r.test_case} — {lbl} ({r.duration_seconds}s)", expanded=(r.status in ("FAIL", "STOPPED"))):
                r_c1, r_c2 = st.columns([4.5, 1.5], vertical_alignment="center")
                with r_c1:
                    st.markdown(f"{b_html} &nbsp; <strong>Duration:</strong> <code>{r.duration_seconds}s</code>", unsafe_allow_html=True)

                if r.error:
                    st.error(f"Error: {r.error}")

                st.markdown("<div style='border-top: 1px solid #272727; margin: 10px 0;'></div>", unsafe_allow_html=True)
                st.markdown("<strong>Step execution breakdown</strong>", unsafe_allow_html=True)

                for step in r.step_results:
                    s_ok = step.status in ("OK", "PASS")
                    s_badge = render_badge("PASS", "emerald") if s_ok else (render_badge("FAIL", "rose") if step.status == "FAIL" else render_badge("SKIP", "neutral"))
                    step_desc = step.raw_text if getattr(step, "raw_text", None) else (f"{step.target}" if getattr(step, "target", None) else step.action_type)
                    tier_badge = f" &nbsp;{render_badge(step.locator_tier_used, 'blue')}" if step.locator_tier_used else ""
                    action_tag = render_badge(step.action_type, "neutral")

                    st.markdown(
                        f"<div style='margin-top: 6px; margin-bottom: 2px;'>"
                        f"<strong>Step {step.step_no}</strong>: {step_desc} &nbsp; {action_tag} &nbsp; {s_badge}{tier_badge}"
                        f"</div>"
                        + (f"<div style='margin-left: 16px; font-size: 12px; color: #9b9b9b; font-family: monospace;'>↳ {step.detail}</div>" if step.detail else ""),
                        unsafe_allow_html=True,
                    )
                    if step.screenshot_path and os.path.exists(step.screenshot_path):
                        img_col, _ = st.columns([1.5, 1])
                        with img_col:
                            st.image(
                                _preview_image(step.screenshot_path, max_width=760),
                                caption=f"Step {step.step_no}: {step_desc} [{step.action_type}]",
                                width='stretch',
                            )
                    st.markdown("<div style='height: 4px;'></div>", unsafe_allow_html=True)

                if r.screenshots:
                    with st.expander(f"Captured screenshot gallery ({len(r.screenshots)})", expanded=False):
                        load_gal = st.checkbox(
                            "Load gallery thumbnails",
                            value=False,
                            key=f"res_gal_load_{r.test_case}",
                        )
                        if load_gal:
                            cols = st.columns(3)
                            for idx, s_path in enumerate(r.screenshots):
                                if os.path.exists(s_path):
                                    col_idx = idx % 3
                                    cols[col_idx].image(
                                        _preview_image(s_path, max_width=540),
                                        caption=os.path.basename(s_path),
                                        width='stretch',
                                    )

        st.markdown("<div style='border-top: 1px solid #272727; margin: 20px 0;'></div>", unsafe_allow_html=True)
        render_section_header("Export reports and diagnostics", "Download structured reports with embedded screenshots and execution logs.")

        if st.button("Generate diagnostic reports and packages", type="primary"):
            import uuid as _uuid
            export_tag = st.session_state.setdefault("_export_session_tag", _uuid.uuid4().hex[:8])
            out_dir = os.path.join(tempfile.gettempdir(), f"paw_exports_{export_tag}")
            os.makedirs(out_dir, exist_ok=True)
            back_path = os.path.join(out_dir, "Results_WriteBack.xlsx")
            diag_path = os.path.join(out_dir, "Results_With_Embedded_Screenshots.xlsx")
            zip_path = os.path.join(out_dir, "All_Test_Screenshots.zip")

            write_back_to_original(st.session_state.excel_path, back_path, results)
            write_diagnostic_report(results, diag_path)
            create_screenshots_zip(results, zip_path, log_file_path=st.session_state.get("log_file_path"))

            st.success("Reports and archive packages generated successfully.")
            ex_c1, ex_c2, ex_c3, ex_c4 = st.columns(4)
            with ex_c1:
                with open(diag_path, "rb") as f:
                    st.download_button(
                        "Excel with screenshots",
                        f,
                        file_name="Results_With_Embedded_Screenshots.xlsx",
                        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        width='stretch',
                    )
            with ex_c2:
                with open(back_path, "rb") as f:
                    st.download_button(
                        "Write back Excel report",
                        f,
                        file_name="Results_WriteBack.xlsx",
                        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        width='stretch',
                    )
            with ex_c3:
                with open(zip_path, "rb") as f:
                    st.download_button(
                        "Screenshots and logs (.zip)",
                        f,
                        file_name="All_Test_Screenshots_and_Logs.zip",
                        mime="application/zip",
                        width='stretch',
                    )
            with ex_c4:
                log_p = st.session_state.get("log_file_path")
                if log_p and os.path.exists(log_p):
                    with open(log_p, "rb") as f:
                        st.download_button(
                            "Live execution log (.log)",
                            f,
                            file_name=os.path.basename(log_p),
                            mime="text/plain",
                            width='stretch',
                        )
                elif st.session_state.get("execution_logs"):
                    log_text = "\n".join(st.session_state.execution_logs)
                    st.download_button(
                        "Live execution log (.log)",
                        log_text,
                        file_name="Live_Execution_Logs.log",
                        mime="text/plain",
                        width='stretch',
                    )

        st.caption("Need to investigate a failure? Open the Logs tab to correlate error screenshots with pre-failure log traces.")

# ==============================================================================
# TAB 5: LOGS & BACKTRACKING
# ==============================================================================
with tab_logs:
    render_section_header(
        "Execution logs and incident backtracking",
        "Correlate failure screenshots side by side with pre-failure log traces for root cause diagnosis.",
    )

    results = st.session_state.get("results")
    exec_logs = st.session_state.get("execution_logs") or []
    log_file_path = st.session_state.get("log_file_path")
    if not log_file_path or not os.path.exists(log_file_path):
        if os.path.exists(os.path.join("logs", "latest_execution.log")):
            log_file_path = os.path.abspath(os.path.join("logs", "latest_execution.log"))

    if not results and not exec_logs and (not log_file_path or not os.path.exists(log_file_path)):
        st.info("No test execution logs available yet. Run your test suite in the Run tab to generate execution traces and screenshots.")
    else:
        if not exec_logs and log_file_path and os.path.exists(log_file_path):
            try:
                with open(log_file_path, "r", encoding="utf-8") as f_r:
                    exec_logs = [line.rstrip("\r\n") for line in f_r if line.strip()]
            except Exception:
                exec_logs = []

        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Total log entries", len(exec_logs))
        passed_cnt = sum(1 for r in results if r.status == "PASS") if results else 0
        failed_cnt = sum(1 for r in results if r.status in ("FAIL", "STOPPED")) if results else 0
        m2.metric("Passed tests", passed_cnt)
        m3.metric("Failed / Stopped", failed_cnt)
        log_size_kb = round(os.path.getsize(log_file_path) / 1024, 1) if (log_file_path and os.path.exists(log_file_path)) else 0
        m4.metric("Saved log size", f"{log_size_kb} KB" if log_size_kb > 0 else "In memory")

        st.markdown("<div style='height: 8px;'></div>", unsafe_allow_html=True)
        down_col1, down_col2 = st.columns(2)
        with down_col1:
            if log_file_path and os.path.exists(log_file_path):
                with open(log_file_path, "rb") as lf:
                    st.download_button(
                        "Download active execution log (.log)",
                        lf,
                        file_name=os.path.basename(log_file_path),
                        mime="text/plain",
                        width='stretch',
                    )
            elif exec_logs:
                st.download_button(
                    "Download active execution log (.log)",
                    "\n".join(exec_logs),
                    file_name="Live_Execution_Logs.log",
                    mime="text/plain",
                    width='stretch',
                )
        with down_col2:
            if results:
                import uuid as _uuid
                export_tag = st.session_state.setdefault("_export_session_tag", _uuid.uuid4().hex[:8])
                out_dir = os.path.join(tempfile.gettempdir(), f"paw_exports_{export_tag}")
                os.makedirs(out_dir, exist_ok=True)
                zip_path = os.path.join(out_dir, "All_Test_Screenshots_and_Logs.zip")
                create_screenshots_zip(results, zip_path, log_file_path=log_file_path)
                with open(zip_path, "rb") as zf:
                    st.download_button(
                        "Download screenshots and logs archive (.zip)",
                        zf,
                        file_name="All_Test_Screenshots_and_Logs.zip",
                        mime="application/zip",
                        width='stretch',
                    )

        st.markdown("<div style='border-top: 1px solid #272727; margin: 18px 0;'></div>", unsafe_allow_html=True)

        failed_results = [r for r in results if r.status in ("FAIL", "STOPPED")] if results else []
        if failed_results:
            st.markdown("### Failure backtracking and incident inspector")
            st.caption(f"Review the {len(failed_results)} failed or stopped test case(s) below. Failure screenshots are aligned with pre-failure log traces.")

            for r in failed_results:
                f_lbl, f_var, f_dot = ("Failed", "rose", "#f43f5e") if r.status == "FAIL" else ("Stopped", "amber", "#f59e0b")
                with st.expander(f"{r.test_case} — {f_lbl}", expanded=True):
                    failing_step = next((s for s in r.step_results if s.status == "FAIL"), None)
                    if not failing_step and r.step_results:
                        failing_step = r.step_results[-1]

                    sc1, sc2, sc3 = st.columns([1, 1.5, 1.5])
                    with sc1:
                        st.markdown(f"<strong>Outcome:</strong> {render_badge(f_lbl, f_var, dot=True, dot_color=f_dot)}", unsafe_allow_html=True)
                        st.markdown(f"<strong>Duration:</strong> <code>{r.duration_seconds}s</code>", unsafe_allow_html=True)
                    with sc2:
                        if failing_step:
                            st.markdown(f"<strong>Failing step:</strong> Step {failing_step.step_no} &nbsp;{render_badge(failing_step.action_type, 'neutral')}", unsafe_allow_html=True)
                            st.markdown(f"<strong>Target:</strong> <code>{failing_step.target or 'N/A'}</code>", unsafe_allow_html=True)
                    with sc3:
                        if failing_step and failing_step.locator_tier_used:
                            st.markdown(f"<strong>Locator tier:</strong> {render_badge(failing_step.locator_tier_used, 'blue')}", unsafe_allow_html=True)
                        if r.error:
                            st.markdown(f"<strong>Error:</strong> <span style='color: #fb7185; font-weight: 600;'>{r.error}</span>", unsafe_allow_html=True)

                    st.markdown("<div style='border-top: 1px solid #272727; margin: 10px 0;'></div>", unsafe_allow_html=True)

                    col_shot, col_logs = st.columns([1, 1])
                    with col_shot:
                        st.markdown("<strong>Failure screenshot</strong>", unsafe_allow_html=True)
                        shot_path = failing_step.screenshot_path if (failing_step and failing_step.screenshot_path) else r.screenshot_path
                        if shot_path and os.path.exists(shot_path):
                            st.image(
                                _preview_image(shot_path, max_width=960),
                                caption=f"Captured at failure: {os.path.basename(shot_path)}",
                                width='stretch',
                            )
                            st.caption(f"Path: `{shot_path}`")
                        else:
                            st.info("No failure screenshot captured.")

                    with col_logs:
                        st.markdown("<strong>Pre-failure log trace (context window)</strong>", unsafe_allow_html=True)
                        tc_logs = getattr(r, "logs", []) or []
                        if not tc_logs and exec_logs:
                            tc_logs = [l for l in exec_logs if r.test_case in l or (failing_step and f"Step {failing_step.step_no}" in l)]
                        if not tc_logs:
                            tc_logs = exec_logs[-25:] if len(exec_logs) >= 25 else exec_logs

                        log_rows = []
                        for line in tc_logs:
                            is_err = "FAIL" in line or "Error" in line or "error" in line.lower()
                            color = "#fb7185" if is_err else ("#60a5fa" if "Step" in line else ("#34d399" if "PASS" in line else "#9b9b9b"))
                            font_weight = "600" if is_err else "normal"
                            bg_style = "background-color: rgba(244, 63, 94, 0.12); padding: 2px 4px; border-radius: 4px;" if is_err else ""
                            log_rows.append(f"<div style='color: {color}; font-weight: {font_weight}; {bg_style} margin-bottom: 2px;'>{line}</div>")

                        logs_html = "".join(log_rows) if log_rows else '<span style="color: #666666;">No logs available</span>'
                        st.markdown(
                            f"""
                            <div style="
                                height: 320px;
                                max-height: 320px;
                                overflow-y: auto;
                                background-color: #131209;
                                border: 1px solid #272727;
                                border-radius: 8px;
                                padding: 10px 12px;
                                font-family: 'Geist Mono', monospace;
                                font-size: 11px;
                                line-height: 1.45;
                            ">
                                {logs_html}
                            </div>
                            """,
                            unsafe_allow_html=True,
                        )

                    st.markdown("<div style='height: 8px;'></div>", unsafe_allow_html=True)
                    st.markdown("<strong>Root cause diagnostics and guidance</strong>", unsafe_allow_html=True)
                    err_txt = (r.error or (failing_step.detail if failing_step else "")).lower()
                    if "input field" in err_txt:
                        st.info("Diagnosis: The DOM was searched for parameter inputs matching the prompt label but no visible matching field was found.\n\nResolution action: Verify in the failure screenshot whether the parameter modal opened. If the modal requires an initial click or a different prompt label, update the step target in the Review tab.")
                    elif "timeout" in err_txt or "timed out" in err_txt:
                        st.info("Diagnosis: Process execution or page settling timed out before completion indicator appeared.\n\nResolution action: Increase 'Process execution wait timeout' in the Run tab or check if TM1/PAW showed an unhandled confirmation modal.")
                    elif "could not find" in err_txt or "button" in err_txt:
                        st.info("Diagnosis: Target element could not be located in the active DOM state.\n\nResolution action: Inspect the screenshot on the left to verify if the correct tab or sheet was active at the time of click.")
                    else:
                        st.info(f"Diagnosis: Execution halted with error: {r.error or 'Unknown'}.\n\nResolution action: Cross-reference the pre-failure log trace with the screenshot above to verify DOM state.")

            st.markdown("<div style='border-top: 1px solid #272727; margin: 18px 0;'></div>", unsafe_allow_html=True)

        if results:
            st.markdown("### Step by step execution journey")
            tc_names = [r.test_case for r in results]
            selected_tc_name = st.selectbox("Select test case to inspect steps and screenshots:", tc_names, key="backtrack_tc_select")
            selected_r = next((r for r in results if r.test_case == selected_tc_name), None)

            if selected_r:
                for step in selected_r.step_results:
                    s_ok = step.status in ("OK", "PASS")
                    s_badge = render_badge("PASS", "emerald") if s_ok else (render_badge("FAIL", "rose") if step.status == "FAIL" else render_badge("SKIP", "neutral"))
                    tier_badge = f" &nbsp;{render_badge(step.locator_tier_used, 'blue')}" if step.locator_tier_used else ""
                    step_desc = step.raw_text or step.target or step.action_type

                    with st.expander(f"Step {step.step_no}: {step_desc} — {step.status}", expanded=(step.status == "FAIL")):
                        step_c1, step_c2 = st.columns([1.2, 1])
                        with step_c1:
                            st.markdown(f"<strong>Action:</strong> {render_badge(step.action_type, 'neutral')} &nbsp; <strong>Target:</strong> <code>{step.target or 'N/A'}</code>" + (f" &nbsp; <strong>Value:</strong> <code>{step.value}</code>" if step.value else ""), unsafe_allow_html=True)
                            if step.detail:
                                st.caption(f"Detail: {step.detail}")
                            if step.screenshot_path and os.path.exists(step.screenshot_path):
                                st.image(_preview_image(step.screenshot_path, max_width=760), caption=f"Step {step.step_no} Screenshot", width='stretch')
                            else:
                                st.caption("No screenshot captured for this step.")
                        with step_c2:
                            st.markdown("<strong>Step log entries</strong>", unsafe_allow_html=True)
                            step_logs = [l for l in (getattr(selected_r, "logs", []) or exec_logs) if f"Step {step.step_no}" in l or (step.target and step.target in l)]
                            if step_logs:
                                for sl in step_logs:
                                    sl_color = "#fb7185" if "FAIL" in sl or "Error" in sl else ("#34d399" if "PASS" in sl else "#9b9b9b")
                                    st.markdown(f"<span style='font-family: monospace; font-size: 11px; color: {sl_color};'>{sl}</span>", unsafe_allow_html=True)
                            else:
                                st.caption("No filtered log lines for this step.")

            st.markdown("<div style='border-top: 1px solid #272727; margin: 18px 0;'></div>", unsafe_allow_html=True)

        st.markdown("### Execution log explorer")
        st.caption("Search, inspect, and filter execution log entries by specific date, execution run, and time range.")

        os.makedirs("logs", exist_ok=True)
        available_runs = []
        for fp in sorted(glob.glob(os.path.join("logs", "execution_*.log")), reverse=True):
            fname = os.path.basename(fp)
            m = re.search(r"execution_(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})\.log", fname)
            if m:
                d_str = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
                t_str = f"{m.group(4)}:{m.group(5)}:{m.group(6)}"
                lbl = f"{d_str} at {t_str} ({fname})"
            else:
                mtime = datetime.datetime.fromtimestamp(os.path.getmtime(fp))
                d_str = mtime.strftime("%Y-%m-%d")
                t_str = mtime.strftime("%H:%M:%S")
                lbl = f"{d_str} at {t_str} ({fname})"
            try:
                sz_kb = round(os.path.getsize(fp) / 1024, 1)
            except Exception:
                sz_kb = 0
            available_runs.append({
                "path": os.path.abspath(fp),
                "filename": fname,
                "label": lbl,
                "date": d_str,
                "time": t_str,
                "size_kb": sz_kb,
                "mtime": os.path.getmtime(fp) if os.path.exists(fp) else 0,
            })

        if st.session_state.get("execution_logs"):
            available_runs.insert(0, {
                "path": log_file_path or "current_session",
                "filename": "Current Session (Live)",
                "label": "Current session (Live in memory)",
                "date": datetime.date.today().isoformat(),
                "time": datetime.datetime.now().strftime("%H:%M:%S"),
                "size_kb": log_size_kb,
                "mtime": 9999999999.0,
            })

        if available_runs:
            run_dates = sorted(list(set(r["date"] for r in available_runs if r.get("date"))), reverse=True)
            try:
                date_objs = [datetime.datetime.strptime(d, "%Y-%m-%d").date() for d in run_dates]
                min_run_date = min(date_objs) if date_objs else datetime.date.today()
                max_run_date = max(date_objs) if date_objs else datetime.date.today()
                default_cal_date = max_run_date
            except Exception:
                min_run_date = None
                max_run_date = None
                default_cal_date = datetime.date.today()

            run_d_col, run_sel_col = st.columns([1.5, 2.5])
            with run_d_col:
                cal_sub1, cal_sub2 = st.columns([2.4, 1.2], vertical_alignment="bottom")
                with cal_sub2:
                    show_all_dates = st.checkbox("All dates", value=False, key="log_show_all_dates_chk", help="Toggle to show runs from all recorded dates.")
                with cal_sub1:
                    selected_cal_date = st.date_input(
                        "Filter by run date",
                        value=default_cal_date,
                        format="YYYY-MM-DD",
                        disabled=show_all_dates,
                        key="log_run_date_calendar",
                        help="Select a date from the calendar to inspect that day's runs."
                    )

            if show_all_dates:
                filtered_runs = available_runs
            else:
                sel_date_str = selected_cal_date.strftime("%Y-%m-%d") if selected_cal_date else ""
                filtered_runs = [r for r in available_runs if r["date"] == sel_date_str]
                if not filtered_runs:
                    st.info(f"No execution runs found on {sel_date_str}. Showing all available runs ({len(available_runs)} total).")
                    filtered_runs = available_runs

            run_labels = [r["label"] for r in filtered_runs]

            with run_sel_col:
                selected_run_label = st.selectbox(
                    f"Select execution run file ({len(filtered_runs)} available)",
                    run_labels,
                    index=0,
                    key="log_run_file_select",
                    help="Choose an execution run to load and inspect its logs."
                )
                selected_run = next((r for r in filtered_runs if r["label"] == selected_run_label), filtered_runs[0])

                if selected_run["path"] != "current_session" and os.path.exists(selected_run["path"]):
                    try:
                        with open(selected_run["path"], "r", encoding="utf-8") as f_r:
                            exec_logs = [line.rstrip("\r\n") for line in f_r if line.strip()]
                        log_file_path = selected_run["path"]
                        log_size_kb = selected_run["size_kb"]
                    except Exception:
                        pass

        if log_file_path and os.path.exists(log_file_path):
            st.caption(f"Active log file: `{log_file_path}` ({log_size_kb} KB)")

        run_timestamps = []
        for line in exec_logs:
            m = re.search(r"\[(?:(\d{4}-\d{2}-\d{2})\s+)?(\d{2}:\d{2}:\d{2})\]", line)
            if m:
                run_timestamps.append(m.group(2))

        min_time_val = run_timestamps[0] if run_timestamps else "00:00:00"
        max_time_val = run_timestamps[-1] if run_timestamps else "23:59:59"

        def split_time_12h(t_str: str):
            try:
                parts = [int(p) for p in t_str.split(":")]
                h = parts[0]
                m = parts[1] if len(parts) > 1 else 0
                p = "PM" if h >= 12 else "AM"
                h12 = h % 12
                if h12 == 0:
                    h12 = 12
                return f"{h12:02d}", f"{m:02d}", p
            except Exception:
                return "12", "00", "AM"

        def compose_time_24h(h12_str: str, m_str: str, period: str, s_str: str = "00") -> str:
            h = int(h12_str)
            m = int(m_str)
            if period == "PM" and h != 12:
                h += 12
            elif period == "AM" and h == 12:
                h = 0
            return f"{h:02d}:{m:02d}:{s_str}"

        init_fh, init_fm, init_fp = split_time_12h(min_time_val)
        init_th, init_tm, init_tp = split_time_12h(max_time_val)

        active_run_id = (selected_run.get("path") if 'selected_run' in locals() else None) or log_file_path or "current"
        if st.session_state.get("_active_time_run") != active_run_id:
            st.session_state["_active_time_run"] = active_run_id
            st.session_state["time_from_h"] = init_fh
            st.session_state["time_from_m"] = init_fm
            st.session_state["time_from_p"] = init_fp
            st.session_state["time_to_h"] = init_th
            st.session_state["time_to_m"] = init_tm
            st.session_state["time_to_p"] = init_tp

        hours_options = [f"{i:02d}" for i in range(1, 13)]
        mins_options = [f"{i:02d}" for i in range(0, 60)]
        periods_options = ["AM", "PM"]

        curr_from_h = st.session_state.get("time_from_h", init_fh)
        curr_from_m = st.session_state.get("time_from_m", init_fm)
        curr_from_p = st.session_state.get("time_from_p", init_fp)

        curr_to_h = st.session_state.get("time_to_h", init_th)
        curr_to_m = st.session_state.get("time_to_m", init_tm)
        curr_to_p = st.session_state.get("time_to_p", init_tp)

        from_label_str = f"{curr_from_h}:{curr_from_m} {curr_from_p}"
        to_label_str = f"{curr_to_h}:{curr_to_m} {curr_to_p}"

        f_col1, f_col2, f_col3, f_col4 = st.columns([1.5, 1.1, 1.0, 1.0], vertical_alignment="bottom")
        with f_col1:
            log_search = st.text_input("Search log text", placeholder="Filter by keyword (e.g. CLICK, ERROR, Clone Cube)...", key="log_search_query")
        with f_col2:
            log_filter = st.selectbox("Category filter", ["All Logs", "Errors & Failures Only", "Steps & Actions Only", "Successes Only"], key="log_filter_select")
        with f_col3:
            st.markdown("<div style='font-size: 13px; font-weight: 500; color: #f4f4f5; margin-bottom: 4px;'>From time</div>", unsafe_allow_html=True)
            with st.popover(f"🕐 {from_label_str}", width='stretch'):
                st.markdown(
                    f"""
                    <div style="padding: 2px 0 6px 0; border-bottom: 1px solid #272727; margin-bottom: 10px;">
                        <div style="font-size: 11px; color: #9b9b9b; text-transform: uppercase; letter-spacing: 0.05em;">Selected Time: <strong style="color: #60a5fa; font-family: monospace;">{from_label_str}</strong></div>
                        <div style="font-size: 14px; font-weight: 600; color: #ffffff; margin-top: 2px;">Select Time</div>
                    </div>
                    """,
                    unsafe_allow_html=True,
                )
                c_fh, c_fm, c_fp = st.columns(3)
                with c_fh:
                    idx_fh = hours_options.index(curr_from_h) if curr_from_h in hours_options else 0
                    sel_fh = st.selectbox("Hour", hours_options, index=idx_fh, key="_widget_from_h")
                    st.session_state["time_from_h"] = sel_fh
                with c_fm:
                    idx_fm = mins_options.index(curr_from_m) if curr_from_m in mins_options else 0
                    sel_fm = st.selectbox("Minute", mins_options, index=idx_fm, key="_widget_from_m")
                    st.session_state["time_from_m"] = sel_fm
                with c_fp:
                    idx_fp = periods_options.index(curr_from_p) if curr_from_p in periods_options else 0
                    sel_fp = st.selectbox("AM / PM", periods_options, index=idx_fp, key="_widget_from_p")
                    st.session_state["time_from_p"] = sel_fp

        with f_col4:
            st.markdown("<div style='font-size: 13px; font-weight: 500; color: #f4f4f5; margin-bottom: 4px;'>To time</div>", unsafe_allow_html=True)
            with st.popover(f"🕐 {to_label_str}", width='stretch'):
                st.markdown(
                    f"""
                    <div style="padding: 2px 0 6px 0; border-bottom: 1px solid #272727; margin-bottom: 10px;">
                        <div style="font-size: 11px; color: #9b9b9b; text-transform: uppercase; letter-spacing: 0.05em;">Selected Time: <strong style="color: #60a5fa; font-family: monospace;">{to_label_str}</strong></div>
                        <div style="font-size: 14px; font-weight: 600; color: #ffffff; margin-top: 2px;">Select Time</div>
                    </div>
                    """,
                    unsafe_allow_html=True,
                )
                c_th, c_tm, c_tp = st.columns(3)
                with c_th:
                    idx_th = hours_options.index(curr_to_h) if curr_to_h in hours_options else 0
                    sel_th = st.selectbox("Hour", hours_options, index=idx_th, key="_widget_to_h")
                    st.session_state["time_to_h"] = sel_th
                with c_tm:
                    idx_tm = mins_options.index(curr_to_m) if curr_to_m in mins_options else 0
                    sel_tm = st.selectbox("Minute", mins_options, index=idx_tm, key="_widget_to_m")
                    st.session_state["time_to_m"] = sel_tm
                with c_tp:
                    idx_tp = periods_options.index(curr_to_p) if curr_to_p in periods_options else 0
                    sel_tp = st.selectbox("AM / PM", periods_options, index=idx_tp, key="_widget_to_p")
                    st.session_state["time_to_p"] = sel_tp

        p_c1, p_c2 = st.columns([2.6, 1.4], vertical_alignment="center")
        with p_c1:
            from_24h_display = compose_time_24h(st.session_state["time_from_h"], st.session_state["time_from_m"], st.session_state["time_from_p"], "00")
            to_24h_display = compose_time_24h(st.session_state["time_to_h"], st.session_state["time_to_m"], st.session_state["time_to_p"], "59")
            st.caption(f"Run time window: `{min_time_val}` ➔ `{max_time_val}` (Active Filter: `{from_24h_display}` ➔ `{to_24h_display}`)")
        with p_c2:
            with st.popover("Delete logs", width='stretch'):
                st.markdown("<strong style='color:#fb7185; font-size: 13px;'>Delete Execution Logs</strong>", unsafe_allow_html=True)
                st.caption("Permanently delete log files to free disk space. Screenshot run archives are preserved.")
                del_scope = st.radio(
                    "Delete scope",
                    ["Delete all execution logs", "Delete active log file only"],
                    key="log_delete_scope_radio",
                    label_visibility="collapsed"
                )
                confirm_del_logs = st.checkbox("Confirm permanent deletion", key="confirm_del_logs_chk")
                if st.button("Permanently delete logs", type="primary", disabled=not confirm_del_logs, key="btn_confirm_delete_logs"):
                    if del_scope == "Delete all execution logs":
                        res = clear_logs_storage()
                        _invalidate_history_cache()
                        st.session_state["results"] = None
                        st.session_state["execution_logs"] = []
                        st.session_state["log_file_path"] = None
                        st.session_state.pop("_active_time_run", None)
                        st.success(f"Deleted {res['deleted_files']} log file(s). Freed {res['freed_mb']} MB.")
                        st.rerun()
                    else:
                        if log_file_path and os.path.exists(log_file_path):
                            try:
                                os.remove(log_file_path)
                                st.session_state["execution_logs"] = []
                                st.session_state["log_file_path"] = None
                                st.session_state.pop("_active_time_run", None)
                                st.success(f"Deleted log file: {os.path.basename(log_file_path)}")
                                st.rerun()
                            except Exception as e:
                                st.error(f"Error deleting log file: {e}")

        filtered_logs = []
        from_clean = compose_time_24h(st.session_state["time_from_h"], st.session_state["time_from_m"], st.session_state["time_from_p"], "00")
        to_clean = compose_time_24h(st.session_state["time_to_h"], st.session_state["time_to_m"], st.session_state["time_to_p"], "59")
        last_time_match = True

        for l in exec_logs:
            if log_filter == "Errors & Failures Only" and not any(k in l for k in ("FAIL", "FAILED", "Error", "error", "STOPPED")):
                continue
            elif log_filter == "Steps & Actions Only" and not any(k in l for k in ("Step ", "Action", "Navigate")):
                continue
            elif log_filter == "Successes Only" and not ("PASS" in l or "SUCCESS" in l):
                continue

            if log_search.strip() and log_search.strip().lower() not in l.lower():
                continue

            m = re.search(r"\[(?:(\d{4}-\d{2}-\d{2})\s+)?(\d{2}:\d{2}:\d{2})\]", l)
            if m:
                t_str = m.group(2)
                last_time_match = (from_clean <= t_str <= to_clean)
                if not last_time_match:
                    continue
            elif "Live Execution Run Started" in l:
                pass
            else:
                if not last_time_match:
                    continue

            filtered_logs.append(l)

        st.caption(f"Showing **{len(filtered_logs)}** of **{len(exec_logs)}** log entries (Window: `{from_clean}` to `{to_clean}`).")

        formatted_console_rows = []
        for l in filtered_logs:
            is_err = any(k in l for k in ("FAIL", "FAILED", "Error", "error", "STOPPED"))
            is_ok = "PASS" in l or "SUCCESS" in l
            is_step = "Step" in l or "Action" in l
            c = "#fb7185" if is_err else ("#34d399" if is_ok else ("#60a5fa" if is_step else "#9b9b9b"))
            w = "600" if (is_err or is_ok) else "normal"
            esc_l = l.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            formatted_console_rows.append(f"<div style='color:{c}; font-weight:{w}; margin-bottom: 2px; font-family:monospace;'>{esc_l}</div>")

        console_rows_html = "".join(formatted_console_rows) if formatted_console_rows else '<span style="color:#666666;">No log entries matched your filter.</span>'
        st.markdown(
            f"""
            <div style="
                height: 480px;
                max-height: 480px;
                overflow-y: scroll;
                overflow-x: auto;
                background-color: #131209;
                border: 1px solid #272727;
                border-radius: 8px;
                padding: 12px 14px;
                font-family: 'Geist Mono', monospace;
                font-size: 12px;
                line-height: 1.48;
            ">
                {console_rows_html}
            </div>
            """,
            unsafe_allow_html=True,
        )

# ==============================================================================
# TAB 6: RUN HISTORY & FILE EXPLORER
# ==============================================================================
with tab_history:
    h_hdr1, h_hdr2 = st.columns([5.2, 0.8], vertical_alignment="center")
    with h_hdr1:
        render_section_header(
            "Execution history and storage explorer",
            "Browse past test runs, inspect captured step screenshots on demand, and manage disk storage.",
        )
    with h_hdr2:
        if st.button("Refresh", key="btn_hist_refresh", width="stretch", help="Rescan screenshots and logs folders"):
            _invalidate_history_cache()
            st.rerun()

    storage_info, all_runs = _cached_history_overview()

    usage_col1, usage_col2 = st.columns([2.5, 1.5], vertical_alignment="center")
    with usage_col1:
        st.markdown(
            f"""
            <div style="display: flex; gap: 20px; align-items: center; background: #181818; border: 1px solid #272727; border-radius: 12px; padding: 14px 18px; margin-bottom: 12px;">
                <div>
                    <span style="color: #9b9b9b; font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.05em;">Total storage</span><br>
                    <span style="font-size: 18px; font-weight: 600; color: #ffffff; font-family: 'Geist Mono', monospace;">{storage_info['total_mb']} MB</span>
                </div>
                <div style="height: 32px; width: 1px; background: #272727;"></div>
                <div>
                    <span style="color: #9b9b9b; font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.05em;">Screenshots</span><br>
                    <span style="font-size: 14px; font-weight: 500; color: #f4f4f5; font-family: 'Geist Mono', monospace;">{storage_info['screenshots_mb']} MB <span style="color:#9b9b9b;">({storage_info['total_runs']} runs)</span></span>
                </div>
                <div style="height: 32px; width: 1px; background: #272727;"></div>
                <div>
                    <span style="color: #9b9b9b; font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.05em;">Execution logs</span><br>
                    <span style="font-size: 14px; font-weight: 500; color: #f4f4f5; font-family: 'Geist Mono', monospace;">{storage_info['logs_mb']} MB</span>
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )

    with usage_col2:
        with st.expander("Screenshot cleanup options", expanded=False):
            st.caption("Permanently delete stored screenshots to free disk space. Execution logs are preserved.")
            confirm_clear = st.checkbox("Confirm permanent deletion of all screenshots", key="confirm_clear_all_screenshots")
            if st.button("Delete all screenshot archives", type="primary", disabled=not confirm_clear, key="btn_clear_all_screenshots"):
                res = clear_screenshots_storage()
                _invalidate_history_cache()
                st.session_state["history_selected_run"] = None
                st.session_state["history_selected_tc"] = None
                st.success(f"Deleted {res['deleted_folders']} screenshot folder(s) and {res['deleted_files']} image(s). Freed {res['freed_mb']} MB.")
                st.rerun()

    st.markdown("<div style='border-top: 1px solid #272727; margin: 16px 0;'></div>", unsafe_allow_html=True)

    selected_run_path = st.session_state.get("history_selected_run")
    selected_tc_path = st.session_state.get("history_selected_tc")
    if selected_run_path and not os.path.exists(selected_run_path):
        st.session_state["history_selected_run"] = None
        st.session_state["history_selected_tc"] = None
        selected_run_path = None
        selected_tc_path = None
    elif selected_tc_path and not os.path.exists(selected_tc_path):
        st.session_state["history_selected_tc"] = None
        selected_tc_path = None

    b_col1, b_col2 = st.columns([3, 1], vertical_alignment="center")
    with b_col1:
        if not selected_run_path:
            st.markdown(render_breadcrumbs(["All runs"]), unsafe_allow_html=True)
        elif selected_run_path and not selected_tc_path:
            run_name = os.path.basename(selected_run_path)
            st.markdown(render_breadcrumbs(["All runs", run_name]), unsafe_allow_html=True)
        else:
            run_name = os.path.basename(selected_run_path)
            tc_name = os.path.basename(selected_tc_path)
            st.markdown(render_breadcrumbs(["All runs", run_name, tc_name]), unsafe_allow_html=True)

    with b_col2:
        if selected_tc_path:
            if st.button("Back to test cases", key="btn_back_to_tc"):
                st.session_state["history_selected_tc"] = None
                st.session_state["hist_shots_page"] = 1
                st.rerun()
        elif selected_run_path:
            if st.button("Back to all runs", key="btn_back_to_runs"):
                st.session_state["history_selected_run"] = None
                st.session_state["history_selected_tc"] = None
                st.session_state["hist_tcs_page"] = 1
                st.rerun()

    if not selected_run_path:
        if not all_runs:
            st.info("No historical test runs found. Launch a test run in the Run tab to populate execution archives.")
        else:
            hist_run_dates = sorted(list(set(r["date"] for r in all_runs if r.get("date"))), reverse=True)
            try:
                h_date_objs = [datetime.datetime.strptime(d, "%Y-%m-%d").date() for d in hist_run_dates]
                default_h_date = max(h_date_objs) if h_date_objs else datetime.date.today()
            except Exception:
                default_h_date = datetime.date.today()

            hf_col1, hf_col2 = st.columns([1.5, 2.5])
            with hf_col1:
                h_cal_col1, h_cal_col2 = st.columns([2.4, 1.2], vertical_alignment="bottom")
                with h_cal_col2:
                    hist_all_dates = st.checkbox("All dates", value=True, key="hist_all_dates_chk", help="Toggle to show runs from all recorded dates.")
                with h_cal_col1:
                    hist_cal_date = st.date_input(
                        "Filter runs by date",
                        value=default_h_date,
                        format="YYYY-MM-DD",
                        disabled=hist_all_dates,
                        key="hist_run_date_calendar",
                        help="Select a date from the calendar to inspect that day's history runs."
                    )
            with hf_col2:
                hist_name_filter = st.text_input("Search run folder", placeholder="Filter by run timestamp (e.g. 20261121)...", key="hist_run_name_filter")

            h_sel_date_str = hist_cal_date.strftime("%Y-%m-%d") if hist_cal_date else ""
            filtered_runs = [
                r for r in all_runs
                if (hist_all_dates or r["date"] == h_sel_date_str)
                and (not hist_name_filter.strip() or hist_name_filter.strip().lower() in r["name"].lower())
            ]

            st.caption(f"Showing **{len(filtered_runs)}** of **{len(all_runs)}** run folder(s). Click any folder to inspect test cases.")
            r_start, r_end = _render_pagination_bar(len(filtered_runs), 9, "hist_runs_page", "run(s)")
            page_runs = filtered_runs[r_start:r_end]

            for i in range(0, len(page_runs), 3):
                row_runs = page_runs[i:i+3]
                cols = st.columns(3)
                for col_idx, run in enumerate(row_runs):
                    with cols[col_idx]:
                        with st.container(border=True):
                            st.markdown(
                                f"""
                                <div style="display: flex; align-items: center; gap: 10px; margin-bottom: 10px;">
                                    <div style="width: 28px; height: 28px; background: #272727; border-radius: 6px; display: flex; align-items: center; justify-content: center; color: #ffffff;">
                                        <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                                            <path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"></path>
                                        </svg>
                                    </div>
                                    <div>
                                        <span style="font-weight: 600; font-size: 13px; color: #ffffff; font-family: 'Geist Mono', monospace;">{run['name']}</span><br>
                                        <span style="font-size: 11px; color: #9b9b9b;">{run['date']} at {run['time']}</span>
                                    </div>
                                </div>
                                """,
                                unsafe_allow_html=True,
                            )
                            st.markdown(
                                f"""
                                <div style="display: flex; gap: 6px; flex-wrap: wrap; margin-bottom: 12px;">
                                    {render_badge(f"{run['tc_count']} test cases", "blue")}
                                    {render_badge(f"{run['screenshot_count']} shots", "emerald")}
                                    {render_badge(f"{run['size_mb']} MB", "neutral")}
                                </div>
                                """,
                                unsafe_allow_html=True,
                            )
                            col_b1, col_b2 = st.columns([1, 1])
                            with col_b1:
                                if st.button("Open", key=f"open_run_{run['name']}", width='stretch'):
                                    st.session_state["history_selected_run"] = run["path"]
                                    st.session_state["history_selected_tc"] = None
                                    st.session_state["hist_tcs_page"] = 1
                                    st.rerun()
                            with col_b2:
                                if st.button("Delete", key=f"del_run_{run['name']}", width='stretch'):
                                    delete_run_folder(run["path"])
                                    _invalidate_history_cache()
                                    st.success(f"Deleted {run['name']}")
                                    st.rerun()

    elif selected_run_path and not selected_tc_path:
        tc_folders = _cached_tc_folders(selected_run_path)
        run_name = os.path.basename(selected_run_path)

        run_log_path = os.path.join(selected_run_path, "execution.log")
        if os.path.exists(run_log_path):
            with st.expander("View run execution log (execution.log)", expanded=False):
                try:
                    with open(run_log_path, "r", encoding="utf-8") as lf:
                        log_lines = lf.readlines()
                    st.download_button(
                        "Download execution.log",
                        "".join(log_lines),
                        file_name=f"{run_name}_execution.log",
                        mime="text/plain",
                        key="btn_down_run_log",
                    )
                    st.code("".join(log_lines[-200:]), language="text")
                except Exception as e:
                    st.error(f"Error reading log: {e}")

        tc_search = st.text_input("Search test cases", placeholder="Filter by test case name...", key="hist_tc_search")
        if tc_search.strip():
            tc_folders = [tc for tc in tc_folders if tc_search.strip().lower() in tc["name"].lower()]

        st.caption(f"Showing **{len(tc_folders)}** test case folder(s) in `{run_name}`. Click any test case to open screenshots.")

        if not tc_folders:
            st.info("No test case folders found in this run.")
        else:
            tc_start, tc_end = _render_pagination_bar(len(tc_folders), 12, "hist_tcs_page", "test case(s)")
            page_tcs = tc_folders[tc_start:tc_end]
            for i in range(0, len(page_tcs), 3):
                row_tcs = page_tcs[i:i+3]
                cols = st.columns(3)
                for col_idx, tc in enumerate(row_tcs):
                    with cols[col_idx]:
                        with st.container(border=True):
                            st.markdown(
                                f"""
                                <div style="display: flex; align-items: center; gap: 8px; margin-bottom: 8px;">
                                    <div style="width: 26px; height: 26px; background: #272727; border-radius: 6px; display: flex; align-items: center; justify-content: center; color: #ffffff;">
                                        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                                            <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"></path>
                                            <polyline points="14 2 14 8 20 8"></polyline>
                                        </svg>
                                    </div>
                                    <span style="font-weight: 600; font-size: 13px; color: #ffffff; word-break: break-all; font-family: 'Geist Mono', monospace;">{tc['name']}</span>
                                </div>
                                """,
                                unsafe_allow_html=True,
                            )
                            st.markdown(
                                f"""
                                <div style="display: flex; gap: 6px; flex-wrap: wrap; margin-bottom: 10px;">
                                    {render_badge(f"{tc['screenshot_count']} shots", "emerald")}
                                    {render_badge(f"{tc['size_kb']} KB", "neutral")}
                                    {render_badge("Log", "amber") if tc['has_log'] else ""}
                                </div>
                                """,
                                unsafe_allow_html=True,
                            )
                            if st.button("Open test case", key=f"open_tc_{tc['name']}", width='stretch'):
                                st.session_state["history_selected_tc"] = tc["path"]
                                st.session_state["hist_shots_page"] = 1
                                st.rerun()

    elif selected_run_path and selected_tc_path:
        run_name = os.path.basename(selected_run_path)
        tc_name = os.path.basename(selected_tc_path)
        st.caption(f"Run: `{run_name}` | Test case: `{tc_name}`")

        tc_log_p = os.path.join(selected_tc_path, "test_case.log")
        if os.path.exists(tc_log_p):
            with st.expander("View test case log (test_case.log)", expanded=False):
                try:
                    with open(tc_log_p, "r", encoding="utf-8") as tcl:
                        tc_lines = tcl.read()
                    st.download_button(
                        "Download test_case.log",
                        tc_lines,
                        file_name=f"{tc_name}.log",
                        mime="text/plain",
                        key="btn_down_tc_log",
                    )
                    st.code(tc_lines, language="text")
                except Exception as e:
                    st.error(f"Error reading log: {e}")

        screenshots = _cached_tc_screenshots(selected_tc_path)

        if not screenshots:
            st.info("No screenshots found in this test case folder.")
        else:
            st.markdown(f"#### Captured screenshots ({len(screenshots)})")
            ctrl1, ctrl2, ctrl3 = st.columns([1.1, 1.3, 1.2], vertical_alignment="center")
            with ctrl1:
                page_size = st.selectbox(
                    "Images per page",
                    options=[4, 8, 12, 24],
                    index=0,
                    key="hist_shots_page_size",
                )
            with ctrl2:
                failures_only = st.checkbox("Failures only", value=False, key="hist_shots_fail_only")
            with ctrl3:
                full_quality = st.checkbox("Full original PNG", value=False, key="hist_shots_full_png")

            filtered_shots = [s for s in screenshots if (not failures_only or s["is_failure"])]
            if not filtered_shots:
                st.info("No screenshots match the current filter.")
            else:
                s_start, s_end = _render_pagination_bar(len(filtered_shots), int(page_size), "hist_shots_page", "screenshot(s)")
                visible_shots = filtered_shots[s_start:s_end]

                for i in range(0, len(visible_shots), 2):
                    row_shots = visible_shots[i:i+2]
                    img_cols = st.columns(2)
                    for c_idx, s in enumerate(row_shots):
                        with img_cols[c_idx]:
                            with st.container(border=True):
                                badge = render_badge("Failure screenshot", "rose", dot=True, dot_color="#f43f5e") if s["is_failure"] else render_badge("Step screenshot", "blue")
                                st.markdown(f"{badge} &nbsp; <span style='color: #9b9b9b; font-size: 11px; font-family: monospace;'>({s['size_kb']} KB)</span>", unsafe_allow_html=True)
                                img_payload = s["path"] if full_quality else _preview_image(s["path"], max_width=720)
                                st.image(img_payload, caption=s["name"], width='stretch')
                                if st.button(f"Prepare download ({s['name']})", key=f"prep_dl_{s_start + i + c_idx}_{s['name']}", width='stretch'):
                                    st.session_state["hist_ready_dl_path"] = s["path"]
                                if st.session_state.get("hist_ready_dl_path") == s["path"] and os.path.exists(s["path"]):
                                    with open(s["path"], "rb") as img_f:
                                        st.download_button(
                                            f"Save {s['name']}",
                                            img_f.read(),
                                            file_name=s["name"],
                                            mime="image/png",
                                            key=f"dl_shot_{s_start + i + c_idx}_{s['name']}",
                                            width='stretch',
                                        )
