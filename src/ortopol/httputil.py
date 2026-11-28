"""HTTP details shared by the WFS client and the downloader."""

import email.utils
import time

import httpx2

#: Generic on purpose: nothing identifying the operator goes to GUGiK.
USER_AGENT = "ortopol"

#: When a 429 carries no usable ``Retry-After``.
DEFAULT_RETRY_AFTER_S = 60.0


def retry_after(headers: httpx2.Headers, *, now: float | None = None) -> float:
    """Seconds from ``Retry-After`` (delta-seconds or an HTTP date), else the default."""
    value = headers.get("Retry-After", "").strip()
    if value.isdigit():
        return float(value)
    if value:
        try:
            when = email.utils.parsedate_to_datetime(value).timestamp()
        except TypeError, ValueError:
            return DEFAULT_RETRY_AFTER_S
        return max(0.0, when - (time.time() if now is None else now))
    return DEFAULT_RETRY_AFTER_S
