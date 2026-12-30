"""
Resolves dynamic placeholders in the Excel 'Value' column, e.g.
'{CURRENT_CLOSE_PERIOD}' -> '202608'. Add new resolvers here -- this is the
one place dynamic logic should live, so test data in Excel stays declarative.
"""
import re
from datetime import date


def _current_close_period() -> str:
    today = date.today()
    return f"{today.year}{today.month:02d}"


def _current_week() -> str:
    today = date.today()
    week = today.isocalendar().week
    return f"{today.year}{today.month:02d}W{week:02d}"


RESOLVERS = {
    "CURRENT_CLOSE_PERIOD": _current_close_period,
    "CURRENT_WEEK": _current_week,
}

_PLACEHOLDER_RE = re.compile(r"\{([A-Z_]+)\}")


def resolve(value: str) -> str:
    if not value:
        return value

    def _sub(match: re.Match) -> str:
        key = match.group(1)
        if key not in RESOLVERS:
            return match.group(0)  # leave unresolved placeholders visible rather than crashing
        return RESOLVERS[key]()

    return _PLACEHOLDER_RE.sub(_sub, value)
