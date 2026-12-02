"""Typed errors. Every API error body is {"error": "<message>", "code": "<word>"}, plus retry_after_s on 429 and 503."""


class PoascanError(Exception):
    """Any non 2xx answer, or a network failure after the retries (status None)."""

    def __init__(self, message, status=None, code=None, retry_after=None, body=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.retry_after = retry_after
        self.body = body

    def __repr__(self):
        return f"{type(self).__name__}(status={self.status!r}, code={self.code!r}, message={self.message!r})"


class BadRequest(PoascanError):
    """400, 413 or 414: fix the request."""


class Forbidden(PoascanError):
    """403: for webhooks, a wrong or missing secret."""


class NotFound(PoascanError):
    """404: unknown route or subject."""


class RateLimited(PoascanError):
    """429: wait retry_after seconds."""


class Unavailable(PoascanError):
    """503: busy or warming; wait retry_after seconds."""


BY_STATUS = {400: BadRequest, 403: Forbidden, 404: NotFound, 413: BadRequest, 414: BadRequest, 429: RateLimited, 503: Unavailable}
