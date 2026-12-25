"""Browser tools: Rover's built-in hidden browser, and a handoff to the person's own.

Two different browsers are reachable from here, and the model must never
confuse them:

* ``browser_*`` drives Rover's OWN built-in browser - a hidden headless
  Playwright page (shown only on the /browse page and the Room's live panel).
  It is not on the person's screen, has none of their tabs or logins, and is
  meant for Rover's own reading, clicking, and scraping.
* ``open_in_browser`` hands a URL to the person's OWN normal, visible default
  browser so they can watch it. Rover cannot read or control what opens there.

Every ``browser_*`` call goes to ``core.browser_session.get_browser_session()``,
one shared page per process instead of one per caller.
"""

from __future__ import annotations

from core.browser_session import PLAYWRIGHT_AVAILABLE, get_browser_session, normalize_url


def browser_navigate(url: str) -> dict:
    """Navigate Rover's hidden built-in browser to URL."""
    return get_browser_session().navigate(url)


def browser_click(selector: str) -> dict:
    """Click an element in Rover's hidden built-in browser."""
    return get_browser_session().click(selector)


def browser_type(selector: str, text: str) -> dict:
    """Type text into an element in Rover's hidden built-in browser."""
    return get_browser_session().fill(selector, text)


def browser_screenshot(path: str = "screenshot.png", full_page: bool = False) -> dict:
    """Screenshot Rover's hidden built-in browser page to a PNG file."""
    return get_browser_session().screenshot(path, full_page=full_page)


def browser_extract(selector: str = "body") -> dict:
    """Extract text/HTML from a selector in Rover's hidden built-in browser."""
    return get_browser_session().extract(selector)


def browser_close() -> dict:
    """Close Rover's own hidden built-in browser page."""
    return get_browser_session().close()


def open_in_browser(url: str) -> dict:
    """Open a URL (or search text) in the person's own visible default browser.

    This is the tool for "open YouTube", "show me that site", "play this in my
    browser": the page appears on the person's screen in their normal browser.
    Rover only hands the address over - it cannot see, read or drive the page
    that opens, and this never touches Rover's built-in hidden browser.
    """
    import webbrowser

    target, error = normalize_url(url)
    if not target:
        return {"ok": False, "error": error or "that is not a usable address"}
    try:
        opened = bool(webbrowser.open(target, new=2))
    except Exception as exc:  # noqa: BLE001 - a handoff to the desktop reports, never raises
        return {"ok": False, "error": str(exc), "url": target}
    if not opened:
        return {
            "ok": False,
            "error": "no default browser accepted the address",
            "url": target,
            "hint": "the person has no default browser set; name one with computer_action open_application instead",
        }
    return {
        "ok": True,
        "url": target,
        "where": (
            "the person's own visible browser on their screen - NOT Rover's built-in hidden browser, "
            "so Rover cannot read, screenshot or control this page"
        ),
    }


# Tool definitions for free LLM
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "open_in_browser",
            "description": (
                "Open a URL (or search text) in the person's OWN normal, visible browser so they can "
                "see it. Use for 'open ...', 'show me ...', 'play ...' requests. Rover cannot read or "
                "control the page that opens. Not the built-in browser."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "URL or search text to open"},
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_navigate",
            "description": (
                "Open a URL in Rover's OWN built-in browser: hidden and headless, not on the person's "
                "screen (shown only on /browse and the Room panel), separate from the person's normal "
                "browser with no access to their tabs or logins. For Rover's own reading, extracting "
                "or scraping; to show a page to the person use open_in_browser."
            ),
            "parameters": {
                "type": "object",
                "properties": {"url": {"type": "string", "description": "URL to navigate"}},
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_click",
            "description": "Click an element by CSS selector in Rover's built-in hidden browser (not the person's normal browser).",
            "parameters": {
                "type": "object",
                "properties": {"selector": {"type": "string", "description": "CSS selector"}},
                "required": ["selector"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_type",
            "description": "Type text into a field in Rover's built-in hidden browser (not the person's normal browser).",
            "parameters": {
                "type": "object",
                "properties": {"selector": {"type": "string"}, "text": {"type": "string"}},
                "required": ["selector", "text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_screenshot",
            "description": "Screenshot Rover's built-in hidden browser page to a PNG file (not the person's screen).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "default": "screenshot.png"},
                    "full_page": {"type": "boolean", "default": False},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_extract",
            "description": "Extract text and HTML from a selector in Rover's built-in hidden browser (not the person's normal browser), for reading or scraping a page.",
            "parameters": {"type": "object", "properties": {"selector": {"type": "string", "default": "body"}}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_close",
            "description": "Close Rover's own built-in hidden browser page. Never closes the person's normal browser windows.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
]

# For easier import
TOOL_MAP = {
    "open_in_browser": open_in_browser,
    "browser_navigate": browser_navigate,
    "browser_click": browser_click,
    "browser_type": browser_type,
    "browser_screenshot": browser_screenshot,
    "browser_extract": browser_extract,
    "browser_close": browser_close,
}
