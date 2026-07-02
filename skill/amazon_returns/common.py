"""Shared utilities: auth checks, waits, robust element finders, screenshotting."""
import json
import time
from pathlib import Path

# Imports from browser-harness helpers (pre-loaded by `browser-harness` CLI).
# When this module is imported inside a `browser-harness <<PY` heredoc, these
# names resolve to the harness helpers via globals.
#
# Current browser-harness releases inject helpers straight into the heredoc's
# exec() globals rather than exposing an importable `helpers` module, so
# `from helpers import ...` raises ImportError and silently falls through to
# the None fallback below — breaking every call site. Recover by pulling the
# same names out of the `browser_harness.run` module globals (that's the
# namespace `exec(code, globals())` runs the heredoc in — NOT `__main__`,
# since the CLI entry point wraps this module rather than being it), under
# whatever name the running browser-harness version uses.
try:
    from helpers import (  # noqa: F401  — resolved at heredoc exec time
        cdp, js, click, type_text, press_key, scroll, screenshot,
        page_info, goto, new_tab, wait, wait_for_load, list_tabs,
        current_tab, switch_tab, ensure_real_tab,
    )
except ImportError:
    import sys
    _g = sys.modules.get("browser_harness.run") or sys.modules.get("__main__")
    _g = vars(_g) if _g else {}
    cdp = _g.get("cdp")
    js = _g.get("js")
    click = _g.get("click") or _g.get("click_at_xy")
    type_text = _g.get("type_text")
    press_key = _g.get("press_key")
    scroll = _g.get("scroll")
    screenshot = _g.get("screenshot") or _g.get("capture_screenshot")
    page_info = _g.get("page_info")
    goto = _g.get("goto") or _g.get("goto_url")
    new_tab = _g.get("new_tab")
    wait = _g.get("wait")
    wait_for_load = _g.get("wait_for_load")
    list_tabs = _g.get("list_tabs")
    current_tab = _g.get("current_tab")
    switch_tab = _g.get("switch_tab")
    ensure_real_tab = _g.get("ensure_real_tab")


HOME_URL = "https://www.amazon.com"
ORDERS_URL = "https://www.amazon.com/gp/your-account/order-history"

# === USER CONFIG — edit these to match your preferred drop-off locations ===
# If Amazon's dropoff picker offers multiple UPS Store locations, the flow
# prefers the one whose displayed address contains this substring (case-
# insensitive). Leave empty "" to accept Amazon's default first choice.
DROPOFF_DEFAULT = ""
# If Amazon asks you to pick a specific Whole Foods, prefer the one whose
# address contains this substring (case-insensitive — usually a city or
# neighborhood). Leave empty "" to accept Amazon's default first choice.
WHOLE_FOODS_LOCATION_HINT = ""
# === END USER CONFIG ===

# Where the flow saves screenshots on failure for the LLM to inspect.
DEBUG_DIR = Path("/tmp/amazon-returns-debug")
DEBUG_DIR.mkdir(parents=True, exist_ok=True)


class ReturnError(RuntimeError):
    """Raised when the return flow cannot proceed. Always captures a screenshot."""

    def __init__(self, message: str, screenshot_path: str | None = None):
        super().__init__(message)
        self.screenshot_path = screenshot_path


def debug_screenshot(label: str) -> str:
    ts = int(time.time() * 1000)
    safe = "".join(c if c.isalnum() else "_" for c in label)[:60]
    path = str(DEBUG_DIR / f"{ts}_{safe}.png")
    try:
        screenshot(path=path)
    except Exception as e:
        return f"<screenshot failed: {e}>"
    return path


def fail(message: str, label: str = "failure") -> "ReturnError":
    """Raise ReturnError with a screenshot attached. Never swallows context."""
    path = debug_screenshot(label)
    return ReturnError(f"{message}\nScreenshot: {path}", screenshot_path=path)


def wait_until(predicate_js: str, timeout: float = 15.0, poll: float = 0.3) -> bool:
    """Poll a JS expression that returns truthy when ready. Returns True on success."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if js(predicate_js):
                return True
        except Exception:
            pass
        time.sleep(poll)
    return False


def wait_for_selector(selector: str, timeout: float = 15.0) -> bool:
    """Wait for a CSS selector to match an element in the DOM."""
    expr = f"!!document.querySelector({json.dumps(selector)})"
    return wait_until(expr, timeout=timeout)


def is_login_page() -> bool:
    url = page_info().get("url", "")
    return "/ap/signin" in url or "openid.amazon.com" in url


def check_captcha() -> bool:
    try:
        text = (js("document.body && document.body.innerText ? document.body.innerText.slice(0,500) : ''") or "").lower()
    except Exception:
        text = ""
    url = page_info().get("url", "").lower()
    markers = ("captcha", "enter the characters", "sorry, we just need to make sure", "validatecaptcha")
    return any(m in text for m in markers) or "captcha" in url


def assert_ready_for_amazon() -> None:
    """Fail fast if we're on a login/CAPTCHA page. Cheaper than failing mid-flow."""
    if is_login_page():
        raise fail("Amazon redirected to sign-in. User must log in to Chrome first.", "login_wall")
    if check_captcha():
        raise fail("Amazon is showing a CAPTCHA. User needs to solve it in Chrome.", "captcha")


def click_by_js(selector: str, nth: int = 0) -> bool:
    """Click via JS dispatch. Returns True if element found and clicked."""
    expr = f"""
    (() => {{
      const els = document.querySelectorAll({json.dumps(selector)});
      const el = els[{nth}];
      if (!el) return false;
      el.scrollIntoView({{block: 'center', inline: 'center'}});
      el.click();
      return true;
    }})()
    """
    return bool(js(expr))


def click_by_text(tag: str, text: str, exact: bool = False) -> bool:
    """Click the first visible element of `tag` whose innerText matches `text`."""
    match_js = (
        f"el.innerText.trim() === {json.dumps(text)}"
        if exact
        else f"el.innerText.trim().toLowerCase().includes({json.dumps(text.lower())})"
    )
    expr = f"""
    (() => {{
      const els = Array.from(document.querySelectorAll({json.dumps(tag)}));
      for (const el of els) {{
        if (!el.offsetParent) continue;
        if ({match_js}) {{
          el.scrollIntoView({{block: 'center', inline: 'center'}});
          el.click();
          return true;
        }}
      }}
      return false;
    }})()
    """
    return bool(js(expr))


def click_coords_of(selector: str) -> bool:
    """Get bounding box of selector, click its center with raw CDP input.

    Use when DOM .click() doesn't trigger the right handlers (React/framework
    sites that only respond to real pointer events)."""
    rect = js(f"""
    (() => {{
      const el = document.querySelector({json.dumps(selector)});
      if (!el) return null;
      el.scrollIntoView({{block: 'center', inline: 'center'}});
      const r = el.getBoundingClientRect();
      return {{x: r.x + r.width/2, y: r.y + r.height/2}};
    }})()
    """)
    if not rect:
        return False
    click(int(rect["x"]), int(rect["y"]))
    return True


def select_option_by_text(select_selector: str, option_text: str) -> bool:
    """Select a <select> option by visible text. Fires the 'change' event."""
    expr = f"""
    (() => {{
      const sel = document.querySelector({json.dumps(select_selector)});
      if (!sel) return false;
      const needle = {json.dumps(option_text.lower())};
      for (const opt of sel.options) {{
        if (opt.text.trim().toLowerCase().includes(needle)) {{
          sel.value = opt.value;
          sel.dispatchEvent(new Event('change', {{bubbles: true}}));
          return true;
        }}
      }}
      return false;
    }})()
    """
    return bool(js(expr))


def page_text_snippet(max_chars: int = 500) -> str:
    """Return a trimmed page innerText sample for diagnostics."""
    try:
        return js(f"document.body.innerText.slice(0, {max_chars})") or ""
    except Exception:
        return ""
