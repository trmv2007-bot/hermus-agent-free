"""Free Web Search - DuckDuckGo, no API key - Optimized with caching"""

import warnings

from core.cache import web_search_cache

warnings.filterwarnings("ignore", message=".*duckduckgo_search.*renamed to.*ddgs.*", category=RuntimeWarning)

try:
    # The package was renamed duckduckgo_search -> ddgs (v9+); prefer the new
    # name to avoid the deprecation warning, fall back for older installs.
    try:
        from ddgs import DDGS  # type: ignore
    except ImportError:
        from duckduckgo_search import DDGS  # type: ignore
    DDG_AVAILABLE = True
except ImportError:
    try:
        from duckduckgo_search import DDGS  # type: ignore

        DDG_AVAILABLE = True
    except ImportError:
        DDG_AVAILABLE = False


def web_search(query: str, max_results: int = 5) -> list[dict]:
    """Free web search via DuckDuckGo - no API key - Optimized with caching.

    Never invents results: when the backend is missing or the search fails this
    raises RuntimeError so callers report the failure (the web gateway maps it
    to WEB_SEARCH_FAILED) instead of treating placeholders as real hits.
    Failures are not cached.
    """
    if not DDG_AVAILABLE:
        raise RuntimeError("duckduckgo-search is not installed (pip install ddgs)")
    cache_key = web_search_cache.make_key(query, max_results)
    cached = web_search_cache.get(cache_key)
    if cached is not None:
        return cached

    try:
        with DDGS() as ddgs:
            results = list(ddgs.text(query, max_results=max_results))
    except Exception as e:
        raise RuntimeError(f"web search failed: {e}") from e
    normalized = []
    for item in results:
        normalized.append({"title": item.get("title", ""), "href": item.get("href", ""), "body": item.get("body", "")})
    web_search_cache.set(cache_key, normalized)
    return normalized


# Tool definition for LLM
TOOL_DEFINITION = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": "Free web search via DuckDuckGo, no API key needed. Search for current information.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query"},
                "max_results": {"type": "integer", "description": "Max results", "default": 5},
            },
            "required": ["query"],
        },
    },
}


def execute(query: str, max_results: int = 5) -> dict:
    try:
        results = web_search(query, max_results)
    except Exception as e:
        return {"success": False, "results": [], "count": 0, "error": str(e), "error_code": "WEB_SEARCH_FAILED"}
    return {"success": True, "results": results, "count": len(results)}


TOOLS = [TOOL_DEFINITION]
TOOL_MAP = {"web_search": execute}
