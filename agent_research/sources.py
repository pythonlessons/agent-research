"""The pages and queries of the web tools. Only tool result blocks name a page, never the text of the model."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .models import FetchedPage, SearchedPage


@dataclass(frozen=True, slots=True)
class Sources:
    searched: list[SearchedPage]
    fetched: list[FetchedPage]
    queries: list[str]


def utf8_safe(value: Any) -> Any:
    """Return ``value`` with each lone surrogate replaced, because no UTF-8 file can hold one."""
    match value:
        case str():
            return value.encode("utf-8", "replace").decode("utf-8")
        case list():
            return [utf8_safe(item) for item in value]
        case dict():
            return {utf8_safe(key): utf8_safe(item) for key, item in value.items()}
        case _:
            return value


def _as_dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _url(value: object) -> str | None:
    """Return a web URL without its fragment, which can hold model text. None for any other value."""
    if not isinstance(value, str):
        return None
    url = value.partition("#")[0]
    return url if url.lower().startswith(("https://", "http://")) and url.isprintable() and " " not in url else None


def collect_sources(blocks: Sequence[dict[str, Any]]) -> Sources:
    """Read the content blocks of one attempt. A server tool error is a result object, not a list, and names no page."""
    searched: dict[str, SearchedPage] = {}
    fetched: dict[str, FetchedPage] = {}
    queries: list[str] = []
    for block in blocks:
        content = block.get("content")
        match block.get("type"):
            case "server_tool_use" if block.get("name") == "web_search":
                if isinstance(query := _as_dict(block.get("input")).get("query"), str):
                    queries.append(utf8_safe(query))
            case "web_search_tool_result" if isinstance(content, list):
                for result in map(_as_dict, content):
                    if result.get("type") == "web_search_result" and (url := _url(result.get("url"))):
                        title, page_age = utf8_safe(result.get("title")), utf8_safe(result.get("page_age"))
                        page = SearchedPage(
                            url=url, title=title if isinstance(title, str) else "", page_age=page_age if isinstance(page_age, str) else None
                        )
                        searched.setdefault(url, page)
            case "web_fetch_tool_result" if _as_dict(content).get("type") == "web_fetch_result":
                if url := _url(_as_dict(content).get("url")):
                    fetched.setdefault(url, FetchedPage(url=url))
    return Sources(list(searched.values()), list(fetched.values()), queries)
