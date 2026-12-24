"""Small, shared rules for provider failures. Never log response bodies or keys."""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import re

from openai import APIConnectionError, APIStatusError


def error_details(error):
    code = getattr(error, "code", None)
    if not isinstance(code, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,79}", code):
        code = None
    request_id = getattr(error, "request_id", None) or getattr(error, "_request_id", None)
    if not isinstance(request_id, str) or not re.fullmatch(r"(?:req_[A-Za-z0-9_-]{1,120}|[0-9a-f-]{36})", request_id):
        request_id = None
    return dict(status_code=getattr(error, "status_code", None), error_code=code, request_id=request_id)


def retryable(error):
    if isinstance(error, APIConnectionError):
        return True
    if isinstance(error, APIStatusError):
        if error_details(error)["error_code"] in {"insufficient_quota", "billing_hard_limit_reached", "billing_not_active"}:
            return False
        return error.status_code in (408, 409, 429) or error.status_code >= 500
    return False


def retry_delay(error):
    response = getattr(error, "response", None)
    headers = getattr(response, "headers", {})
    raw = headers.get("retry-after")
    if raw is not None:
        try:
            seconds = float(raw)
        except (ValueError, TypeError):
            try:
                seconds = (parsedate_to_datetime(raw) - datetime.now(timezone.utc)).total_seconds()
            except (ValueError, TypeError, OverflowError):
                seconds = -1
        if 0 <= seconds < float("inf"):
            return seconds
    return 1.2


def failure_message(error):
    details = error_details(error)
    if details["status_code"] in (401, 403):
        return "The provider rejected access. Check your API key and permissions in /settings."
    if details["error_code"] in {"insufficient_quota", "billing_hard_limit_reached", "billing_not_active"}:
        return "The provider's spending allowance is unavailable. Check its billing or credits."
    if details["status_code"] in (400, 404, 422):
        return "The provider rejected the request. Check the model and provider settings."
    if isinstance(error, TimeoutError) or "Timeout" in type(error).__name__:
        return "The narrator took too long. You can retry when ready."
    if retryable(error):
        return "The narrator couldn't be reached. You can retry when ready."
    return "The narrator returned an unusable response. No turn was committed."
