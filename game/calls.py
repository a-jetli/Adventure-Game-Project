import json
import threading
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from openai import APIConnectionError, APIStatusError

from game import config

NO_CREDIT = {"insufficient_quota", "billing_hard_limit_reached", "billing_not_active"}


class TurnCancelled(InterruptedError):
    pass


class CallControl:
    def __init__(self):
        self.cancelled = threading.Event()
        self._stream = None

    def check(self):
        if self.cancelled.is_set():
            raise TurnCancelled("request cancelled")

    def bind(self, stream):
        self._stream = stream
        if self.cancelled.is_set():
            self.cancel()

    def cancel(self):
        self.cancelled.set()
        stream, self._stream = self._stream, None
        if stream is not None:
            threading.Thread(target=_close_quietly, args=(stream,), daemon=True).start()


def _close_quietly(stream):
    try:
        stream.close()
    except Exception:
        pass


def _code(error) -> str:
    code = getattr(error, "code", None)
    return code if isinstance(code, str) else ""


class UnexpectedAnswer(RuntimeError):
    pass


def retryable(error) -> bool:
    if isinstance(error, APIStatusError):
        return _code(error) not in NO_CREDIT and (error.status_code in (408, 409, 429) or error.status_code >= 500)
    return isinstance(error, (APIConnectionError, UnexpectedAnswer))


def retry_delay(error) -> float:
    raw = getattr(getattr(error, "response", None), "headers", {}).get("retry-after") or ""
    try:
        seconds = float(raw)
    except ValueError:
        try:
            seconds = (parsedate_to_datetime(raw) - datetime.now(timezone.utc)).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return 1.2
    return seconds if 0 <= seconds < float("inf") else 1.2


def failure_message(error) -> str:
    status = getattr(error, "status_code", None)
    if status in (401, 403):
        return "The provider rejected access. Change your key from the menu, or check its permissions."
    if _code(error) in NO_CREDIT:
        return "The provider's spending allowance is unavailable. Check its billing or credits."
    if status in (400, 404, 422):
        return "The provider rejected the request. Check the model and provider settings."
    if isinstance(error, TimeoutError) or "Timeout" in type(error).__name__:
        return "The narrator took too long. You can retry when ready."
    if retryable(error):
        return "The narrator couldn't be reached. You can retry when ready."
    return "The narrator returned an unusable response. No turn was committed."


def _log(label: str, model: str, started: float, usage, error) -> None:
    def count(source, name):
        return getattr(source, name, None) or 0

    record = {
        "at": datetime.now().isoformat(timespec="seconds"), "call": label, "model": model,
        "seconds": round(time.monotonic() - started, 2), "input": count(usage, "prompt_tokens"),
        "cached": count(getattr(usage, "prompt_tokens_details", None), "cached_tokens"),
        "output": count(usage, "completion_tokens"),
    }
    if error is not None:
        record["error"] = " ".join(filter(None, (type(error).__name__, str(getattr(error, "status_code", "") or ""),
                                                 _code(error))))
    try:
        path = config.data_dir() / "calls.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as log:
            log.write(json.dumps(record) + "\n")
    except OSError:
        pass


def parse(client, label: str, *, on_text=None, control=None, deadline=None, **request):
    started, completion, error = time.monotonic(), None, None
    try:
        if on_text is None:
            completion = client.chat.completions.parse(**request)
        else:
            completion = _stream(client, request, on_text, control, deadline)
        if control:
            control.check()
        parsed = completion.choices[0].message.parsed
        if parsed is None:
            raise RuntimeError("the model returned no structured reply")
        return parsed
    except Exception as exc:
        error = exc
        completion = completion or getattr(exc, "completion", None)
        raise
    finally:
        _log(label, request["model"], started, getattr(completion, "usage", None), error)


def _stream(client, request, on_text, control, deadline):
    shown = 0
    with client.chat.completions.stream(**request, stream_options={"include_usage": True}) as stream:
        if control:
            control.bind(stream)
        for event in stream:
            if control:
                control.check()
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("narrator wait limit exceeded")
            if event.type != "content.delta" or event.parsed is None:
                continue
            reply = event.parsed if isinstance(event.parsed, dict) else vars(event.parsed)
            text = reply.get("narrative") if reply.get("mode") == "narrate" else None
            if isinstance(text, str) and len(text) > shown:
                on_text(text[shown:])
                shown = len(text)
        return stream.get_final_completion()
