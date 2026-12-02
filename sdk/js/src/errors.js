// Typed errors. API error bodies are {"error": "<message>", "code": "<word>"}, plus retry_after_s on 429 and 503.
export class PoascanError extends Error {
  constructor(message, { status = null, code = null, retryAfter = null, body = null } = {}) {
    super(message);
    this.name = new.target.name;
    this.status = status;
    this.code = code;
    this.retryAfter = retryAfter;
    this.body = body;
  }
}
export class BadRequest extends PoascanError {}
export class Forbidden extends PoascanError {}
export class NotFound extends PoascanError {}
export class RateLimited extends PoascanError {}
export class Unavailable extends PoascanError {}
export const BY_STATUS = { 400: BadRequest, 403: Forbidden, 404: NotFound, 413: BadRequest, 414: BadRequest, 429: RateLimited, 503: Unavailable };
