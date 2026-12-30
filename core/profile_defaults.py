"""
Built-in universal defaults for web automation.
No profile files required -- these defaults work out-of-the-box
across standard web applications: React, Angular, Vue, Bootstrap, Material,
Tailwind, or any custom HTML. Universal, framework-agnostic patterns.
"""
from __future__ import annotations

# --- Login: universal selectors that work on virtually any login form ---

DEFAULT_LOGIN_CONFIG = {
    "username_selectors": [
        # Specific ID/name selectors first -- most apps use these
        "input#username",
        "input[name='username']",
        "input[name*='user' i]",
        "input[type='email']",
        "input[id*='user' i]",
        "input[id*='email' i]",
        "input[placeholder*='Username' i]",
        "input[placeholder*='Email' i]",
        "input[autocomplete='username']",
        # Generic fallback -- last resort
        "input[type='text']",
    ],
    "password_selectors": [
        "input#password",
        "input[name='password']",
        "input[type='password']",
        "input[name*='pass' i]",
        "input[id*='pass' i]",
        "input[placeholder*='Password' i]",
        "input[autocomplete='current-password']",
    ],
    "submit_selectors": [
        "input#loginButton",
        "button#loginButton",
        "button[type='submit']",
        "input[type='submit']",
        "button:has-text('Login')",
        "button:has-text('Sign in')",
        "button:has-text('Log in')",
        "button:has-text('Submit')",
        "button:has-text('Sign In')",
        "button:has-text('Continue')",
        "input[value='Login']",
        "input[value='Sign in']",
    ],
    # Generic ready indicators that work across any app's post-login landing page
    "ready_indicators": [
        "Dashboard",
        "Home",
        "Welcome",
        "Overview",
        "Main",
    ],
}

# --- Click patterns: universal, framework-agnostic ---
# These use standard ARIA roles, HTML semantics, and common CSS classes
# that are present in virtually all web applications.
# NO app-specific selectors (PAW tiles, Carbon Design System, etc.)

DEFAULT_CLICK_PATTERNS = [
    "[role='button']:text-is('{target}')",
    "button:text-is('{target}')",
    "a:text-is('{target}')",
    ".btn:text-is('{target}')",
    "[role='button']:has-text('{target}')",
    "button:has-text('{target}')",
    "a:has-text('{target}')",
    ".btn:has-text('{target}')",
    "[data-testid*='{target}' i]",
]

# --- Assembled default profile ---

DEFAULT_PROFILE = {
    "app_name": "Universal Dynamic Web Application",
    "login": DEFAULT_LOGIN_CONFIG,
    "click_locator_patterns": DEFAULT_CLICK_PATTERNS,
    "navigate_breadcrumb_separator": ">>",
    "default_timeout_ms": 10000,
    "settle_wait_ms": 5000,
    "verify_timeout_ms": 12000,
    "auth_timeout_ms": 60000,
}
