"""A fake provider below the real SDK client: it records each HTTP request and answers with scripted replies.

The event stream and error bodies are written by hand from the Messages API shape. No live reply was captured.
A request with a shape that this service must never send gets HTTP 400 and a line in `violations`.
"""

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass

import httpx2

ALLOWED_BODY_KEYS = {"model", "max_tokens", "messages", "system", "tools", "output_config", "stream"}
MODEL = "test-model"


@dataclass
class Recorded:
    url: str
    headers: httpx2.Headers
    body: dict


class FakeProvider(httpx2.BaseTransport):
    def __init__(self, *replies: httpx2.Response | Callable[[], httpx2.Response]):
        self.replies = list(replies)
        self.requests: list[Recorded] = []
        self.violations: list[str] = []

    def handle_request(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.read())
        self.requests.append(Recorded(str(request.url), request.headers, body))
        if problems := _shape_problems(request, body):
            self.violations += problems
            return error_reply(400, "invalid_request_error")
        reply = self.replies.pop(0)
        return reply() if callable(reply) else reply


def _marked(value: object) -> int:
    if isinstance(value, dict):
        return ("cache_control" in value) + sum(map(_marked, value.values()))
    return sum(map(_marked, value)) if isinstance(value, list) else 0


def _shape_problems(request: httpx2.Request, body: dict) -> list[str]:
    problems = []
    if request.method != "POST" or not request.url.path.endswith("/v1/messages"):
        problems.append("wrong endpoint")
    if extra := body.keys() - ALLOWED_BODY_KEYS:
        problems.append(f"body keys {sorted(extra)}")
    if body.get("stream") is not True:
        problems.append("not streamed")
    if "anthropic-beta" in request.headers:
        problems.append("beta header")
    if "x-api-key" not in request.headers or "authorization" in request.headers:
        problems.append("wrong auth header")
    if not request.headers.get("x-session-affinity"):
        problems.append("no affinity header")
    first = body["messages"][0]
    if first["role"] != "user" or "cache_control" not in first["content"][0] or _marked(body) != 1:
        problems.append("the only cache marker belongs on the first user block")
    return problems


def text(value: str) -> dict:
    return {"type": "text", "text": value}


def cited_text(value: str, url: str) -> dict:
    citation = {"type": "web_search_result_location", "url": url, "title": "T", "encrypted_index": "i", "cited_text": value}
    return {"type": "text", "text": value, "citations": [citation]}


def thinking(value: str) -> dict:
    return {"type": "thinking", "thinking": value, "signature": f"signature of {value}"}


def search_use(use_id: str, query: str) -> dict:
    return {"type": "server_tool_use", "id": use_id, "name": "web_search", "input": {"query": query}}


def fetch_use(use_id: str, url: str) -> dict:
    return {"type": "server_tool_use", "id": use_id, "name": "web_fetch", "input": {"url": url}}


def search_result(use_id: str, *urls: str) -> dict:
    results = [
        {"type": "web_search_result", "url": url, "title": f"Title {url}", "page_age": "2 days", "encrypted_content": "x"} for url in urls
    ]
    return {"type": "web_search_tool_result", "tool_use_id": use_id, "content": results}


def search_error(use_id: str) -> dict:
    return {
        "type": "web_search_tool_result",
        "tool_use_id": use_id,
        "content": {"type": "web_search_tool_result_error", "error_code": "unavailable"},
    }


def fetch_result(use_id: str, url: str) -> dict:
    document = {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": "Page text."}}
    content = {"type": "web_fetch_result", "url": url, "content": document, "retrieved_at": "2027-01-01T00:00:00Z"}
    return {"type": "web_fetch_tool_result", "tool_use_id": use_id, "content": content}


def usage(
    input_tokens: int = 1000, output_tokens: int = 100, *, cache_write: int = 0, cache_read: int = 0, searches: int = 0, fetches: int = 0
):
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_creation_input_tokens": cache_write,
        "cache_read_input_tokens": cache_read,
        "server_tool_use": {"web_search_requests": searches, "web_fetch_requests": fetches},
    }


def _block_events(index: int, block: dict) -> Iterator[dict]:
    start, deltas = dict(block), []
    match block["type"]:
        case "text":
            start["text"] = ""
            deltas = [{"type": "text_delta", "text": block["text"]}]
            if citations := start.pop("citations", []):
                start["citations"] = []
                deltas += [{"type": "citations_delta", "citation": citation} for citation in citations]
        case "thinking":
            start |= {"thinking": "", "signature": ""}
            deltas = [
                {"type": "thinking_delta", "thinking": block["thinking"]},
                {"type": "signature_delta", "signature": block["signature"]},
            ]
        case "server_tool_use":
            start["input"] = {}
            deltas = [{"type": "input_json_delta", "partial_json": json.dumps(block["input"])}]
    yield {"type": "content_block_start", "index": index, "content_block": start}
    for delta in deltas:
        yield {"type": "content_block_delta", "index": index, "delta": delta}
    yield {"type": "content_block_stop", "index": index}


def events(*blocks: dict, stop_reason: str = "end_turn", used: dict | None = None) -> list[dict]:
    used = used or usage()
    message = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": MODEL,
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
    }
    message["usage"] = {"input_tokens": used["input_tokens"], "output_tokens": 1}
    delta = {"type": "message_delta", "delta": {"stop_reason": stop_reason, "stop_sequence": None}, "usage": used}
    body = [event for index, block in enumerate(blocks) for event in _block_events(index, block)]
    return [{"type": "message_start", "message": message}, *body, delta, {"type": "message_stop"}]


def encode(items: list[dict]) -> bytes:
    return b"".join(f"event: {item['type']}\ndata: {json.dumps(item)}\n\n".encode() for item in items)


def stream_reply(content: bytes | httpx2.SyncByteStream) -> httpx2.Response:
    headers = {"content-type": "text/event-stream"}
    if isinstance(content, bytes):
        return httpx2.Response(200, headers=headers, content=content)
    return httpx2.Response(200, headers=headers, stream=content)


def reply(*blocks: dict, stop_reason: str = "end_turn", used: dict | None = None) -> Callable[[], httpx2.Response]:
    return lambda: stream_reply(encode(events(*blocks, stop_reason=stop_reason, used=used)))


def error_reply(status: int, kind: str, **headers: str) -> httpx2.Response:
    return httpx2.Response(status, json={"type": "error", "error": {"type": kind, "message": "provider words"}}, headers=headers)


def truncated_reply(*blocks: dict, used: dict | None = None) -> httpx2.Response:
    """A stream that ends cleanly before `message_stop`. Without `used`, it ends before `message_delta` too."""
    items = events(*(blocks or (text("partial"),)), used=used)
    return stream_reply(encode(items[:-1] if used else items[:-2]))


class Chunks(httpx2.SyncByteStream):
    """A stream that takes its chunks from a generator."""

    def __init__(self, source: Callable[[], Iterator[bytes]]):
        self._source = source

    def __iter__(self) -> Iterator[bytes]:
        return self._source()


def broken_reply(used: dict | None = None) -> httpx2.Response:
    """A stream whose connection breaks after `message_start`."""

    def chunks() -> Iterator[bytes]:
        yield encode(events(text("partial"), used=used)[:2])
        raise httpx2.RemoteProtocolError("peer closed the connection")

    return stream_reply(Chunks(chunks))


def stream_error_reply(kind: str, used: dict | None = None) -> httpx2.Response:
    """An `error` event inside an HTTP 200 stream."""
    start = events(used=used)[0]
    return stream_reply(encode([start, {"type": "error", "error": {"type": kind, "message": "provider words"}}]))
