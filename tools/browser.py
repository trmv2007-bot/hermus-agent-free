"""Browser Automation (Playwright, no API key) - backed by the shared session.

Every call goes to ``core.browser_session.get_browser_session()``, the same
headless page the /browse page and the Room's live panel show. That keeps one
browser per process instead of one per caller, and makes the agent's browsing
visible in real time.
"""

from __future__ import annotations

from core.browser_session import PLAYWRIGHT_AVAILABLE, get_browser_session


def browser_navigate(url: str) -> dict:
    """Navigate to URL - free"""
    return get_browser_session().navigate(url)


def browser_click(selector: str) -> dict:
    """Click element by selector - free"""
    return get_browser_session().click(selector)


def browser_type(selector: str, text: str) -> dict:
    """Type text into element - free"""
    return get_browser_session().fill(selector, text)


def browser_screenshot(path: str = "screenshot.png", full_page: bool = False) -> dict:
    """Screenshot the page to a PNG file - free"""
    return get_browser_session().screenshot(path, full_page=full_page)


def browser_extract(selector: str = "body") -> dict:
    """Extract text/HTML from selector - free"""
    return get_browser_session().extract(selector)


def browser_close() -> dict:
    """Close the browser - free"""
    return get_browser_session().close()


# Tool definitions for free LLM
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "browser_navigate",
            "description": "Navigate browser to URL - free Playwright, no API key, for web automation, page extraction",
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
            "description": "Click element by CSS selector in browser - free",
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
            "description": "Type text into element - free browser automation",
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
            "description": "Take screenshot of current page - free, saves to path",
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
            "description": "Extract text and HTML from selector - free for page extraction, scraping",
            "parameters": {"type": "object", "properties": {"selector": {"type": "string", "default": "body"}}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_close",
            "description": "Close browser - free",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
]

# For easier import
TOOL_MAP = {
    "browser_navigate": browser_navigate,
    "browser_click": browser_click,
    "browser_type": browser_type,
    "browser_screenshot": browser_screenshot,
    "browser_extract": browser_extract,
    "browser_close": browser_close,
}
