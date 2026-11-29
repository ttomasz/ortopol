"""HTTP details shared by the WFS client and the downloader."""

import email.utils
import time

import httpx2

from ortopol import __version__

#: Product, version, and the public repo, so GUGiK's admins can see what is
#: fetching and where to report a problem instead of just blocking it.
USER_AGENT = f"ortopol/{__version__} (+https://github.com/ttomasz/ortopol)"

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
