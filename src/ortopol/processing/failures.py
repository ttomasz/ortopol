"""How a job failed, so the worker can apply D11 without parsing messages.

* ``Transient``: worth retrying. ``next_attempt_at`` 10 min after the first
  failure and 1 h after the second; ``failed`` after 3 attempts.
* ``Permanent``: retrying can't help (HTTP 404/410, a file GDAL can't open, a
  CRS PROJ can't resolve, an output ``validate_cog`` rejects). ``failed`` at
  once, without spending retries.
* ``RateLimited``: GUGiK said 429. Not the sheet's fault, so the attempt isn't
  counted; the sheet goes back with ``next_attempt_at`` from ``retry_after``,
  and the worker pauses its own downloads for as long (D11, D40).
"""


class JobFailure(Exception):
    """Base for classified failures."""

    def __init__(self, message: str, *, http_status: int | None = None) -> None:
        super().__init__(message)
        #: The HTTP status behind the failure, if one was; for the attempt row.
        self.http_status = http_status


class Transient(JobFailure):
    pass


class Permanent(JobFailure):
    pass


class RateLimited(JobFailure):
    def __init__(self, message: str, retry_after: float) -> None:
        super().__init__(message, http_status=429)
        #: Seconds to wait before downloading again.
        self.retry_after = retry_after
