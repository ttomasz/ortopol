"""Downloads: status classification, resume with Range, giving up, Retry-After.

Runs against httpx2's ``MockTransport``. A dropped connection is a response body
that raises ``ReadError`` part way, which is what httpx2 does on a real socket.
"""

import asyncio
from pathlib import Path

import httpx2
import pytest

from ortopol.httputil import DEFAULT_RETRY_AFTER_S, retry_after
from ortopol.processing.download import MAX_RESUMES, download, make_client
from ortopol.processing.failures import Permanent, RateLimited, Transient

BODY = bytes(range(256)) * 40  # 10,240 bytes
URL = "https://opendata.example/sheet.tif"


class Whole(httpx2.AsyncByteStream):
    """A streamed body. MockTransport treats ``content=`` as already consumed."""

    def __init__(self, data: bytes) -> None:
        self.data = data

    async def __aiter__(self):
        yield self.data


class Dropping(httpx2.AsyncByteStream):
    """Yields ``data`` then fails, like a connection that dies mid-body."""

    def __init__(self, data: bytes) -> None:
        self.data = data

    async def __aiter__(self):
        yield self.data
        raise httpx2.ReadError("connection reset")


def _run(handler, tmp_path: Path, **kwargs):
    async def go():
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as c:
            return await download(c, URL, tmp_path / "s.tif", **kwargs)

    stats = asyncio.run(go())
    return stats, (tmp_path / "s.tif").read_bytes()


def _ranged(request: httpx2.Request, *, drop_at: int | None = None) -> httpx2.Response:
    """Serve BODY honouring Range; optionally die after ``drop_at`` bytes."""
    start = 0
    if rng := request.headers.get("Range"):
        start = int(rng.removeprefix("bytes=").removesuffix("-"))
    part = BODY[start:]
    headers = {"Content-Length": str(len(part))}
    status = 200
    if start:
        status = 206
        headers["Content-Range"] = f"bytes {start}-{len(BODY) - 1}/{len(BODY)}"
    if drop_at is not None and drop_at < len(part):
        return httpx2.Response(status, headers=headers, stream=Dropping(part[:drop_at]))
    return httpx2.Response(status, headers=headers, stream=Whole(part))


def test_plain_download(tmp_path: Path) -> None:
    seen: list[tuple[int, int | None]] = []
    stats, data = _run(
        lambda r: _ranged(r), tmp_path, on_progress=lambda a, b: seen.append((a, b))
    )
    assert (stats.bytes, data) == (len(BODY), BODY)
    assert (stats.resumes, stats.http_status) == (0, 200)
    assert stats.first_byte_s is not None and stats.seconds >= stats.first_byte_s
    assert seen[-1] == (len(BODY), len(BODY))


def test_resumes_with_range_after_a_drop(tmp_path: Path) -> None:
    requests: list[str | None] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request.headers.get("Range"))
        return _ranged(request, drop_at=3000 if len(requests) < 3 else None)

    stats, data = _run(handler, tmp_path)
    assert data == BODY and stats.bytes == len(BODY)
    assert (stats.resumes, stats.http_status) == (2, 206)
    assert requests == [None, "bytes=3000-", "bytes=6000-"]


def test_gives_up_after_max_resumes(tmp_path: Path) -> None:
    calls = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        return _ranged(request, drop_at=100)

    with pytest.raises(Transient, match="3 resumes"):
        _run(handler, tmp_path)
    assert len(calls) == 1 + MAX_RESUMES


def test_server_ignoring_range_starts_over(tmp_path: Path) -> None:
    calls = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        if len(calls) == 1:
            return _ranged(request, drop_at=3000)
        return httpx2.Response(  # full body, Range ignored
            200, headers={"Content-Length": str(len(BODY))}, stream=Whole(BODY)
        )

    _, data = _run(handler, tmp_path)
    assert data == BODY


def test_short_body_is_resumed_not_accepted(tmp_path: Path) -> None:
    # Content-Length promises more than arrives: httpx2 raises, and we resume.
    calls = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx2.Response(
                200, headers={"Content-Length": str(len(BODY))}, stream=Dropping(BODY[:500])
            )
        return _ranged(request)

    _, data = _run(handler, tmp_path)
    assert data == BODY


@pytest.mark.parametrize(("status", "error"), [(404, Permanent), (410, Permanent),
                                               (500, Transient), (503, Transient),
                                               (403, Transient)])  # fmt: skip
def test_status_classification(tmp_path: Path, status: int, error: type) -> None:
    with pytest.raises(error, match=str(status)) as exc:
        _run(lambda r: httpx2.Response(status, text=""), tmp_path)
    assert exc.value.http_status == status


def test_429_carries_retry_after(tmp_path: Path) -> None:
    with pytest.raises(RateLimited) as exc:
        _run(lambda r: httpx2.Response(429, headers={"Retry-After": "120"}), tmp_path)
    assert exc.value.retry_after == 120.0


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("30", 30.0),
        ("", DEFAULT_RETRY_AFTER_S),
        ("soon", DEFAULT_RETRY_AFTER_S),
        ("Wed, 21 Oct 2015 07:28:00 GMT", 90.0),  # an HTTP date, 90 s after "now"
        ("Wed, 21 Oct 2015 07:20:00 GMT", 0.0),  # already past
    ],
)
def test_retry_after_forms(value: str, expected: float) -> None:
    now = 1445412390.0  # 2015-10-21 07:26:30 UTC
    headers = httpx2.Headers({"Retry-After": value} if value else {})
    assert retry_after(headers, now=now) == pytest.approx(expected)


def test_client_timeouts() -> None:
    timeout = make_client().timeout
    assert (timeout.connect, timeout.read) == (60.0, 120.0)
