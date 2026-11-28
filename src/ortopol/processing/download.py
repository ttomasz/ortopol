"""Fetching source sheets from opendata.geoportal.gov.pl (Ingest step 2).

**No ``HEAD``.** The ``GET``'s own ``Content-Length`` is the size to check
against; it matched ``HEAD``'s on all 35 sheets downloaded (D45).

**Generous timeouts**, because GUGiK is sometimes slow to answer: 60 s to
connect, 120 s for headers and between any two reads, none on the whole
download. The read timeout must stay under the worker's 5-minute stuck rule,
or the parent kills the child first. One fast evening's measurement (56 URLs:
first byte at most 0.50 s, longest pause between reads 0.65 s) says nothing
about the slow periods, so these come from experience, not from it.

**Resume.** A timeout or dropped connection continues with ``Range`` from the
bytes already written, up to ``MAX_RESUMES`` times, before the job fails as
transient. GUGiK answers ``Range`` with ``206`` (measured). A short body is
caught by httpx2 itself, which raises ``RemoteProtocolError`` (tested against a
local server), so it takes the same path.

Ported from the PoC's downloader, which had none of this.
"""

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx2

from ortopol.httputil import USER_AGENT, retry_after
from ortopol.processing.failures import Permanent, RateLimited, Transient

CONNECT_TIMEOUT_S = 60.0
READ_TIMEOUT_S = 120.0
MAX_RESUMES = 3
_CONTENT_RANGE = re.compile(r"^bytes (\d+)-(\d+)/(\d+|\*)$")


@dataclass(frozen=True, slots=True)
class DownloadStats:
    """What one download cost, for the ``attempt`` row (D48)."""

    bytes: int
    seconds: float
    #: From the first request to its first body bytes.
    first_byte_s: float | None
    #: Longest pause between two reads, across resumes.
    max_read_gap_s: float
    resumes: int
    #: Of the last response.
    http_status: int | None


def make_client() -> httpx2.AsyncClient:
    """The client ``download`` expects: the timeouts above, redirects followed."""
    return httpx2.AsyncClient(
        timeout=httpx2.Timeout(CONNECT_TIMEOUT_S, read=READ_TIMEOUT_S),
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT},
    )


async def download(
    client: httpx2.AsyncClient,
    url: str,
    dest: Path,
    *,
    on_progress: Callable[[int, int | None], None] | None = None,
    max_resumes: int = MAX_RESUMES,
) -> DownloadStats:
    """Stream ``url`` to ``dest``; return what it cost.

    ``on_progress(bytes_so_far, total_or_none)`` is called once per network read
    (tens of KiB). It must stay cheap, e.g. update a counter the child reports
    from: the parent turns progress into at most one heartbeat every 10 s, and
    committing a row per chunk is what made temportofoto's ingest
    database-bound.

    Raises ``Permanent`` for 404/410, ``RateLimited`` for 429, and ``Transient``
    for 5xx, any other unexpected status, or a connection that keeps failing.
    """
    received = 0
    total: int | None = None
    resumes = 0
    started = last_read = time.monotonic()
    first_byte: float | None = None
    max_gap = 0.0
    status: int | None = None
    with dest.open("wb") as fh:
        while True:
            headers = {"Range": f"bytes={received}-"} if received else {}
            try:
                async with client.stream("GET", url, headers=headers) as response:
                    status = response.status_code
                    _raise_for_status(response, url)
                    start, size = _start_and_total(response)
                    if start != received:
                        # The server ignored or misapplied the Range: start over.
                        fh.seek(0)
                        fh.truncate()
                        received = 0
                        if start != 0:
                            raise Transient(f"{url}: resume answered at byte {start}")
                    if size is not None:
                        total = size
                    # No chunk size: httpx2 would buffer up to it, and a drop
                    # would lose the buffer, so a resume would restart from the
                    # last full chunk rather than from what arrived.
                    async for chunk in response.aiter_raw():
                        now = time.monotonic()
                        if first_byte is None:
                            first_byte = now - started
                        max_gap = max(max_gap, now - last_read)
                        last_read = now
                        fh.write(chunk)
                        received += len(chunk)
                        if on_progress:
                            on_progress(received, total)
            except httpx2.TransportError as exc:
                if resumes >= max_resumes:
                    raise Transient(
                        f"{url}: {type(exc).__name__} after {received} bytes, "
                        f"{resumes} resumes"
                    ) from exc
                resumes += 1
                continue
            if total is not None and received != total:
                raise Transient(f"{url}: got {received} of {total} bytes")
            return DownloadStats(
                bytes=received,
                seconds=time.monotonic() - started,
                first_byte_s=first_byte,
                max_read_gap_s=max_gap,
                resumes=resumes,
                http_status=status,
            )


def _raise_for_status(response: httpx2.Response, url: str) -> None:
    code = response.status_code
    if code in (200, 206):
        return
    if code in (404, 410):
        raise Permanent(f"{url}: HTTP {code}", http_status=code)
    if code == 429:
        raise RateLimited(f"{url}: HTTP 429", retry_after(response.headers))
    raise Transient(f"{url}: HTTP {code}", http_status=code)


def _start_and_total(response: httpx2.Response) -> tuple[int, int | None]:
    """First byte this response carries, and the full file size if known."""
    if response.status_code == 206:
        match = _CONTENT_RANGE.match(response.headers.get("Content-Range", ""))
        if not match:
            raise Transient(f"206 with bad Content-Range {response.headers!r}")
        size = match[3]
        return int(match[1]), None if size == "*" else int(size)
    length = response.headers.get("Content-Length")
    return 0, int(length) if length is not None else None
