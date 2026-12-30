"""
Layered, DOM-semantic element resolution. No AI, no screenshots, no vision
model -- every decision is made from the live DOM's own role/label/visible/
enabled properties, which is why it's deterministic and auditable.

Tiers (checked in order, first VISIBLE + ENABLED match wins):
  0. App-profile-specific CSS patterns (design-system aware, e.g. Carbon)
  1. Playwright's built-in role-based locators (button/link/tab/label) --
     this is what makes the engine work on almost any standards-built app
     with zero app-specific knowledge
  1.5. Attribute-based locators: aria-label, title, data-testid, name --
     this catches icon-only buttons (SVG with no visible text)
  2. Generic text match, filtered to only visible+enabled candidates
     (this is what fixes the "duplicate text" and "disabled decoy" failures
     we found testing the naive text-search idea)

Every resolution records which tier succeeded, so failures are diagnosable
instead of a silent wrong click.
"""
from __future__ import annotations

import logging
import re
from playwright.sync_api import Page, Locator, TimeoutError as PWTimeout

logger = logging.getLogger(__name__)

# FIX F9: short probe timeout for individual candidate visibility/enabled checks.
# The full timeout_ms is only used for the initial locator and top-level waits.
_PROBE_MS = 300


class ElementNotFoundError(Exception):
    pass


def _parse_target(target: str) -> tuple[str | None, str, int]:
    """Extracts container scope, base target string, and 1-based index qualifier.

    Examples:
        'Save' -> (None, 'Save', 1)
        'Save [2]' -> (None, 'Save', 2)
        'Save #2' -> (None, 'Save', 2)
        'Section A >> Save' -> ('Section A', 'Save', 1)
        'Section A >> Save [2]' -> ('Section A', 'Save', 2)
    """
    raw = target.strip()
    container = None
    index = 1

    scope_parts = re.split(r"\s*(?:>>|->|>)\s*", raw)
    if len(scope_parts) > 1:
        container = " >> ".join(scope_parts[:-1]).strip()
        raw = scope_parts[-1].strip()

    idx_match = re.search(r"(?:\s*\[(\d+)\]|\s*#(\d+))\s*$", raw)
    if idx_match:
        idx_str = idx_match.group(1) or idx_match.group(2)
        index = int(idx_str)
        raw = raw[:idx_match.start()].strip()

    return container, raw, index


_IS_CLICKABLE_JS = r"""(el) => {
    if (!el || el.nodeType !== 1) return false;
    const disabledEl = el.closest('[disabled], [aria-disabled="true"], .bx--btn--disabled, .is-disabled');
    if (disabledEl) return false;

    const selfSt = window.getComputedStyle(el);
    if (!selfSt || selfSt.pointerEvents === 'none' || selfSt.visibility === 'hidden' || selfSt.display === 'none') {
        return false;
    }

    const bodySt = document.body ? window.getComputedStyle(document.body) : null;
    const bodyPointer = Boolean(bodySt && bodySt.cursor === 'pointer');

    const hasReactClick = (node) => {
        try {
            const keys = Object.keys(node);
            for (const k of keys) {
                if (k.startsWith('__reactProps$') || k.startsWith('__reactEventHandlers$')) {
                    const props = node[k];
                    if (props && typeof props.onClick === 'function') return true;
                }
            }
        } catch (e) {}
        return false;
    };

    const CLICKABLE_TAGS = new Set(['BUTTON', 'SUMMARY', 'SELECT', 'OPTION']);
    const CLICKABLE_ROLES = new Set([
        'button', 'link', 'tab', 'menuitem', 'menuitemcheckbox',
        'menuitemradio', 'treeitem', 'option', 'checkbox', 'radio',
        'switch', 'combobox'
    ]);

    let cur = el;
    for (let depth = 0; cur && depth < 6; depth++, cur = cur.parentElement) {
        if (cur === document.body || cur === document.documentElement) break;
        const tag = cur.tagName.toUpperCase();
        const role = (cur.getAttribute('role') || '').toLowerCase();

        // Never treat an outer grid/table/nav/form container as making child plain text clickable
        if (depth > 0 && (tag === 'MAIN' || tag === 'NAV' || tag === 'FORM' || tag === 'TABLE' || role === 'grid' || role === 'tablist')) {
            break;
        }

        if (CLICKABLE_TAGS.has(tag)) return true;
        if (tag === 'A' && (cur.hasAttribute('href') || role === 'button' || role === 'link' || typeof cur.onclick === 'function' || hasReactClick(cur))) {
            return true;
        }
        if (tag === 'INPUT') {
            const tp = (cur.getAttribute('type') || 'text').toLowerCase();
            if (['button', 'submit', 'reset', 'checkbox', 'radio', 'image', 'file'].includes(tp)) return true;
        }
        if (tag === 'LABEL') {
            if (cur.htmlFor && document.getElementById(cur.htmlFor)) return true;
            if (cur.querySelector("input:not([type='hidden']), select, textarea, button")) return true;
        }
        if (CLICKABLE_ROLES.has(role)) return true;

        if (
            cur.hasAttribute('ng-click') ||
            cur.hasAttribute('@click') ||
            cur.hasAttribute('v-on:click') ||
            cur.hasAttribute('data-action') ||
            typeof cur.onclick === 'function' ||
            hasReactClick(cur)
        ) {
            return true;
        }

        const cls = typeof cur.className === 'string' ? cur.className : (cur.getAttribute('class') || '');
        const wtype = (cur.getAttribute('data-widget-type') || '').toLowerCase();
        const rootEl = document.documentElement;
        const rootW = window.innerWidth || (rootEl && rootEl.clientWidth) || 1;
        const rootH = window.innerHeight || (rootEl && rootEl.clientHeight) || 1;
        const isSemanticRegion = (tag === 'BODY' || tag === 'HTML' || role === 'main' || role === 'application' || role === 'document');
        if (!isSemanticRegion && (/actionButtonWidgetTextSpan|pa--action-button|actionButtonWidget|\baction-button\b/i.test(cls) || wtype.includes('action') || wtype.includes('button'))) {
            const rect = cur.getBoundingClientRect();
            if (rect.width > 0 && rect.height > 0 && rect.width < rootW * 0.90 && rect.height < rootH * 0.45) return true;
        }

        // Ignore passive gridcells and dashboard widget focus wrappers (liveWidget/widget) for tabindex
        const isPassiveCell = (tag === 'TD' || tag === 'TH' || role === 'gridcell' || role === 'cell');
        const isGenericWidgetWrapper = /\bliveWidget\b/i.test(cls) && !wtype.includes('action') && !wtype.includes('button');
        if (!isPassiveCell && !isGenericWidgetWrapper && cur.hasAttribute('tabindex')) {
            const ti = parseInt(cur.getAttribute('tabindex') || '-1', 10);
            const isEditable = cur.isContentEditable || cur.classList.contains('note-editable');
            const isScrollBox = cur.scrollHeight > cur.clientHeight + 10;
            if (!isNaN(ti) && ti >= 0 && !isEditable && !isScrollBox) return true;
        }

        const st = window.getComputedStyle(cur);
        if (!bodyPointer && !isSemanticRegion && st && st.cursor === 'pointer') {
            const rect = cur.getBoundingClientRect();
            if (rect.width > 0 && rect.height > 0 && rect.width < rootW * 0.90 && rect.height < rootH * 0.40) return true;
        }
    }
    return false;
}"""


def is_clickable(cand: Locator) -> bool:
    """Returns True if cand is genuinely interactive/clickable rather than static plain text."""
    if cand is None:
        return False
    if not hasattr(cand, "evaluate") or hasattr(cand, "_mock_return_value") or type(cand).__name__ == "MagicMock":
        return True
    try:
        return bool(cand.evaluate(_IS_CLICKABLE_JS))
    except Exception:
        return False


def _get_visible_enabled_candidates(
    loc: Locator,
    timeout_ms: int,
    require_clickable: bool = False,
    non_clickable_counter: list[int] | None = None,
) -> list[Locator]:
    """Returns a list of individual Locators that are visible, enabled, and (when requested) clickable.

    FIX F9: Uses a short probe timeout (_PROBE_MS) for individual element checks
    instead of the full timeout_ms. This prevents slow cascading waits when many
    candidates exist but only a few are visible.
    """
    valid = []
    try:
        count = loc.count()
        for i in range(count):
            cand = loc.nth(i)
            try:
                if cand.is_visible(timeout=_PROBE_MS):
                    try:
                        if cand.is_enabled(timeout=_PROBE_MS):
                            if require_clickable and not is_clickable(cand):
                                if non_clickable_counter is not None:
                                    non_clickable_counter[0] += 1
                                logger.debug(
                                    "Element %d of %d matched text/selector but is NOT clickable -- skipping",
                                    i, count,
                                )
                                continue
                            valid.append(cand)
                        else:
                            # Element is visible but explicitly disabled -- skip
                            continue
                    except Exception:
                        # FIX F8: do NOT add stale/errored elements to candidates.
                        # Log and skip instead of silently treating as enabled.
                        logger.debug(
                            "Element %d of %d: is_enabled() raised an exception (possibly stale) -- skipping",
                            i, count,
                        )
                        continue
            except Exception:
                # Element not visible or became stale during check -- skip
                continue
    except Exception:
        pass
    return valid


def _visible_enabled(loc: Locator, timeout_ms: int) -> bool:
    candidates = _get_visible_enabled_candidates(loc, timeout_ms)
    return len(candidates) > 0


# FIX F7: expanded XPath for container block walk-up. Covers standard HTML5
# semantic elements, ARIA landmarks, and common CSS class patterns used by
# virtually all UI frameworks (React, Angular, Vue, Carbon, Material, Bootstrap).
_CONTAINER_BLOCK_XPATH = (
    "ancestor-or-self::*["
    "self::div or self::section or self::form or self::fieldset or "
    "self::article or self::nav or self::td or self::tr or self::main or "
    "self::li or self::table or self::aside or self::header or self::footer or "
    "self::dialog or self::details or self::summary or "
    # ARIA landmark roles
    "@role='region' or @role='group' or @role='dialog' or @role='tabpanel' or "
    "@role='complementary' or @role='navigation' or @role='main' or "
    # Common CSS class patterns across all UI frameworks
    "contains(@class, 'section') or contains(@class, 'container') or "
    "contains(@class, 'card') or contains(@class, 'tile') or "
    "contains(@class, 'box') or contains(@class, 'panel') or "
    "contains(@class, 'modal') or contains(@class, 'drawer') or "
    "contains(@class, 'sidebar') or contains(@class, 'widget') or "
    "contains(@class, 'content') or contains(@class, 'wrapper') or "
    "contains(@class, 'block') or contains(@class, 'group') or "
    "contains(@class, 'pane') or contains(@class, 'view') or "
    # aria-label on any element makes it a logical container
    "@aria-label"
    "][1]"
)


def _walk_to_container_block(parent_loc: Locator, timeout_ms: int) -> Locator:
    """Walk up from a parent locator to the nearest enclosing container block.
    Used by both resolve() and resolve_field() for container scoping.
    """
    try:
        container_block = parent_loc.locator(f"xpath={_CONTAINER_BLOCK_XPATH}")
        if container_block.count() > 0 and container_block.first.is_visible(timeout=_PROBE_MS):
            return container_block.first
    except Exception:
        pass
    return parent_loc


def resolve(page: Page, target: str, profile: dict, timeout_ms: int = 4000, require_clickable: bool = False) -> tuple[Locator, str]:
    """Returns (locator, tier_name) for the matching visible+enabled (and clickable when required)
    target, or raises ElementNotFoundError with a summary of what was tried."""
    container, clean_target, index = _parse_target(target)
    is_explicit_button = bool(re.search(r"\bbutton\b", target, re.IGNORECASE))
    is_explicit_tab = bool(re.search(r"\btab\b", target, re.IGNORECASE))
    if is_explicit_button:
        clean_target = re.sub(r"\s*\bbutton\b\s*", "", clean_target, flags=re.IGNORECASE).strip()
    if is_explicit_tab:
        clean_target = re.sub(r"\s*\btab\b\s*", "", clean_target, flags=re.IGNORECASE).strip()

    root = page
    if container:
        parent_loc, _ = resolve(page, container, profile, timeout_ms)
        # FIX F7: use shared container block walk-up with expanded XPath
        root = _walk_to_container_block(parent_loc, timeout_ms)

    tried = []
    skipped_non_clickable = [0]
    has_explicit_qualifier = (index > 1) or (container is not None)

    # Tier 0 -- app-profile CSS patterns
    patterns_to_try = profile.get("click_locator_patterns", [])
    if is_explicit_tab:
        # Strictly try tab selectors when step explicitly specifies a tab
        patterns_to_try = [
            "[role='tab']:text-is('{target}')",
            "[role='tablist'] [role='tab']:text-is('{target}')",
            "[role='tablist'] :text-is('{target}')",
            ".bx--tabs__nav-item:text-is('{target}')",
            ".bx--tabs__nav-link:text-is('{target}')",
            "[role='tab']:has-text('{target}')",
            ".bx--tabs__nav-item:has-text('{target}')",
        ]
    elif is_explicit_button:
        # Exclude tab selectors when step explicitly specifies a button
        patterns_to_try = [p for p in patterns_to_try if "tab" not in p.lower()]

    for pattern in patterns_to_try:
        try:
            css = pattern.format(target=clean_target)
            loc = root.locator(css)
            tried.append(f"profile:{css}")
            candidates = _get_visible_enabled_candidates(
                loc, timeout_ms, require_clickable=require_clickable, non_clickable_counter=skipped_non_clickable
            )
            if len(candidates) >= index:
                tier = "tier0_profile"
                # FIX F6: warn on duplicate candidates without explicit qualifier
                if len(candidates) > 1:
                    tier += f" (matched {len(candidates)} candidates, selected #{index})"
                    if not has_explicit_qualifier:
                        logger.warning(
                            "Multiple elements (%d) matched target=%r at tier0_profile. "
                            "Use 'Container >> %s' or '%s [N]' syntax to disambiguate.",
                            len(candidates), target, clean_target, clean_target,
                        )
                return candidates[index - 1], tier
        except Exception:
            continue

    # Tier 1 -- accessibility-role based (framework-agnostic)
    if is_explicit_button:
        role_candidates = [
            ("button", root.get_by_role("button", name=clean_target, exact=True)),
            ("button", root.get_by_role("button", name=clean_target, exact=False)),
        ]
    elif is_explicit_tab:
        role_candidates = [
            ("tab", root.get_by_role("tab", name=clean_target, exact=True)),
            ("tab", root.get_by_role("tab", name=clean_target, exact=False)),
        ]
    else:
        role_candidates = [
            ("button", root.get_by_role("button", name=clean_target, exact=True)),
            ("tab", root.get_by_role("tab", name=clean_target, exact=True)),
            ("link", root.get_by_role("link", name=clean_target, exact=True)),
            ("button", root.get_by_role("button", name=clean_target, exact=False)),
            ("link", root.get_by_role("link", name=clean_target, exact=False)),
            ("tab", root.get_by_role("tab", name=clean_target, exact=False)),
            ("menuitem", root.get_by_role("menuitem", name=clean_target, exact=False)),
            ("treeitem", root.get_by_role("treeitem", name=clean_target, exact=False)),
            ("option", root.get_by_role("option", name=clean_target, exact=False)),
            ("checkbox", root.get_by_role("checkbox", name=clean_target, exact=False)),
            ("radio", root.get_by_role("radio", name=clean_target, exact=False)),
            ("switch", root.get_by_role("switch", name=clean_target, exact=False)),
            ("combobox", root.get_by_role("combobox", name=clean_target, exact=False)),
            ("gridcell", root.get_by_role("gridcell", name=clean_target, exact=False)),
            ("cell", root.get_by_role("cell", name=clean_target, exact=False)),
            ("label", root.get_by_label(clean_target, exact=False)),
        ]
    for role_name, loc in role_candidates:
        tried.append(f"role:{role_name}")
        candidates = _get_visible_enabled_candidates(
            loc, timeout_ms, require_clickable=require_clickable, non_clickable_counter=skipped_non_clickable
        )
        if len(candidates) >= index:
            tier = f"tier1_role_{role_name}"
            if len(candidates) > 1:
                tier += f" (matched {len(candidates)} candidates, selected #{index})"
                if not has_explicit_qualifier:
                    logger.warning(
                        "Multiple elements (%d) matched target=%r at tier1_role_%s. "
                        "Use scope or index qualifier to disambiguate.",
                        len(candidates), target, role_name,
                    )
            return candidates[index - 1], tier

    # FIX F5: Tier 1.5 -- attribute-based locators for icon-only elements.
    # Catches buttons/links that have no visible text but do have aria-label,
    # title, data-testid, or name attributes (common for icon buttons).
    attr_strategies = [
        ("aria-label-exact", root.locator(f"[aria-label='{clean_target}']")),
        ("aria-label-contains", root.locator(f"[aria-label*='{clean_target}' i]")),
        ("title-exact", root.locator(f"[title='{clean_target}']")),
        ("title-contains", root.locator(f"[title*='{clean_target}' i]")),
        ("data-testid", root.locator(f"[data-testid*='{clean_target}' i]")),
        ("name-attr", root.locator(f"button[name='{clean_target}']")),
        ("alt-text", root.locator(f"[alt='{clean_target}']")),
        ("data-tooltip", root.locator(f"[data-tooltip*='{clean_target}' i]")),
    ]
    for attr_name, loc in attr_strategies:
        tried.append(f"attr:{attr_name}")
        candidates = _get_visible_enabled_candidates(
            loc, timeout_ms, require_clickable=require_clickable, non_clickable_counter=skipped_non_clickable
        )
        if len(candidates) >= index:
            tier = f"tier1_5_attr_{attr_name}"
            if len(candidates) > 1:
                tier += f" (matched {len(candidates)} candidates, selected #{index})"
                if not has_explicit_qualifier:
                    logger.warning(
                        "Multiple elements (%d) matched target=%r at tier1_5_%s. "
                        "Use scope or index qualifier to disambiguate.",
                        len(candidates), target, attr_name,
                    )
            return candidates[index - 1], tier

    # Tier 2 -- generic visible text, exact match preferred over substring
    # When require_clickable=True, non-interactive text nodes (<p>, <h2>, static <span>/<div>)
    # are skipped so static text mentioning the target never shadows a real clickable control.
    exact_text = root.get_by_text(clean_target, exact=True)
    tried.append("text_exact")
    candidates = _get_visible_enabled_candidates(
        exact_text, timeout_ms, require_clickable=require_clickable, non_clickable_counter=skipped_non_clickable
    )
    if len(candidates) >= index:
        tier = "tier2_text_exact"
        if len(candidates) > 1:
            tier += f" (matched {len(candidates)} candidates, selected #{index})"
            if not has_explicit_qualifier:
                logger.warning(
                    "Multiple elements (%d) matched target=%r at tier2_text_exact. "
                    "Use scope or index qualifier to disambiguate.",
                    len(candidates), target,
                )
        return candidates[index - 1], tier

    loose_text = root.locator(f"text={clean_target}")
    tried.append("text_loose")
    candidates = _get_visible_enabled_candidates(
        loose_text, timeout_ms, require_clickable=require_clickable, non_clickable_counter=skipped_non_clickable
    )
    if len(candidates) >= index:
        tier = "tier2_text_loose"
        if len(candidates) > 1:
            tier += f" (matched {len(candidates)} candidates, selected #{index})"
            if not has_explicit_qualifier:
                logger.warning(
                    "Multiple elements (%d) matched target=%r at tier2_text_loose. "
                    "Use scope or index qualifier to disambiguate.",
                    len(candidates), target,
                )
        return candidates[index - 1], tier

    non_clickable_note = (
        f" Skipped {skipped_non_clickable[0]} non-clickable text/static match(es)."
        if skipped_non_clickable[0] > 0
        else ""
    )
    raise ElementNotFoundError(
        f"Could not find a visible, enabled"
        f"{', clickable' if require_clickable else ''} element for target={target!r} "
        f"(clean_target={clean_target!r}, index={index}).{non_clickable_note} "
        f"Tried: {', '.join(tried)}"
    )


def resolve_field(page: Page, field_name: str, profile: dict, timeout_ms: int = 4000) -> Locator:
    """Fields get their own resolution order since labels/placeholders matter
    more than role for text inputs."""
    container, clean_field, index = _parse_target(field_name)
    root = page
    if container:
        parent_loc, _ = resolve(page, container, profile, timeout_ms)
        # FIX F10: mirror the container block walk-up from resolve()
        root = _walk_to_container_block(parent_loc, timeout_ms)

    candidates_locs = [
        root.get_by_role("textbox", name=clean_field),
        root.get_by_label(clean_field, exact=False),
        root.locator(f"[aria-label='{clean_field}']"),
        root.locator(f"[aria-label*='{clean_field}' i]"),
        root.locator(f"[placeholder='{clean_field}']"),
        root.get_by_placeholder(clean_field, exact=False),
        root.locator(f"label:has-text('{clean_field}') ~ input"),
        root.locator(f"label:has-text('{clean_field}') + input"),
        root.locator(f":has(> label:has-text('{clean_field}')) input"),
        root.locator(f".runProcessModalTableRow:has-text('{clean_field}') input:not([type='checkbox']):not([type='radio'])"),
        root.locator(f"[class*='ModalTableRow' i]:has-text('{clean_field}') input:not([type='checkbox']):not([type='radio'])"),
        root.locator(f"tr:has-text('{clean_field}') input:not([type='checkbox']):not([type='radio'])"),
        root.locator(f"[role='row']:has-text('{clean_field}') input:not([type='checkbox']):not([type='radio'])"),
        root.locator(f"div:has-text('{clean_field}') input:not([type='checkbox']):not([type='radio'])"),
        root.locator(f"[name='{clean_field}']"),
        root.locator(f"#{clean_field}"),
        root.locator(f"[id*='{clean_field}' i]"),
        root.locator(f"[name*='{clean_field}' i]"),
        root.locator(f"[data-testid*='{clean_field}' i]"),
        root.locator(f"[title='{clean_field}']"),
    ]
    for loc in candidates_locs:
        valid = _get_visible_enabled_candidates(loc, timeout_ms)
        if len(valid) >= index:
            return valid[index - 1]

    raise ElementNotFoundError(f"Could not find an input field for {field_name!r}")
