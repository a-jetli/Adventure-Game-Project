import json
import os
import sys
import threading
import time
import traceback

from game.calls import CallControl

STREAM_EVERY_SECONDS = 0.05


class Window:
    def __init__(self, write):
        self._write = write
        self._lock = threading.Lock()
        self._ids = 0
        self._question = None
        self._answer = None
        self._answered = threading.Event()
        self._drained = threading.Event()
        self._drain_id = 0
        self._call: CallControl | None = None
        self._turn: dict[int, str] | None = None
        self._stream = None
        self._unsent = ""
        self._sent_at = 0.0
        self.running = True
        self.library = lambda what, request: None

    def send(self, event: str, /, **fields) -> None:
        with self._lock:
            try:
                self._write(json.dumps({"t": event, **fields}, ensure_ascii=False))
            except (OSError, ValueError):
                self.running = False

    def _next_id(self) -> int:
        with self._lock:
            self._ids += 1
            return self._ids

    def ask(self, kind: str, **fields):
        question = self._next_id()
        self._answer = None
        self._answered.clear()
        self._question = question
        if not self.running:
            return None
        self.send("ask", id=question, kind=kind, **fields)
        self._answered.wait()
        return self._answer if self.running else None

    def receive(self, message: dict) -> None:
        kind = message.get("t")
        if kind == "answer" and message.get("id") == self._question:
            self._question, self._answer = None, message.get("value")
            self._answered.set()
        elif kind == "stop" and self._call:
            self._call.cancel()
        elif kind == "drained" and message.get("id") == self._drain_id:
            self._drained.set()
        elif kind == "get":
            self.send(message["what"], **(self.library(message["what"], message) or {}))
        elif kind == "quit":
            self.close()

    def close(self) -> None:
        self.running = False
        if self._call:
            self._call.cancel()
        self._answered.set()
        self._drained.set()

    def begin_call(self) -> CallControl:
        self._call = CallControl()
        self.send("writing", on=True)
        return self._call

    def end_call(self) -> None:
        self._call = None
        self.send("writing", on=False)

    def begin_turn(self) -> None:
        self._turn = {}

    def end_turn(self, kept: bool) -> None:
        shown, self._turn = self._turn or {}, None
        if not kept:
            self.discard_stream()
            self.send("remove", ids=[number for number, kind in shown.items() if kind not in ("player", "system")])

    def say(self, kind: str, text: str, **fields) -> int:
        number = self._next_id()
        if self._turn is not None:
            self._turn[number] = kind
        self.send("block", id=number, kind=kind, text=text, **fields)
        return number

    def stream(self, delta: str) -> None:
        if self._stream is None:
            self._stream, self._unsent = self._next_id(), ""
        self._unsent += delta
        if time.monotonic() - self._sent_at >= STREAM_EVERY_SECONDS:
            self._sent_at = time.monotonic()
            self.send("stream", id=self._stream, add=self._unsent)
            self._unsent = ""

    def tell(self, text: str, **fields) -> None:
        number, self._stream = self._stream, None
        if number is None:
            self.say("narrative", text, **fields)
            return
        if self._turn is not None:
            self._turn[number] = "narrative"
        self.send("stream", id=number, text=text, done=True, **fields)

    def discard_stream(self) -> None:
        number, self._stream = self._stream, None
        if number is not None:
            self.send("remove", ids=[number])

    def wait_for_text(self) -> None:
        self._drained.clear()
        if self.running:
            self._drain_id = self._next_id()
            self.send("drain", id=self._drain_id)
            self._drained.wait(timeout=20)


def main() -> int:
    from game.driver import run
    out = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
    os.dup2(2, 1)
    window = Window(lambda line: print(line, file=out))

    def listen() -> None:
        for line in sys.stdin:
            try:
                window.receive(json.loads(line))
            except Exception:
                traceback.print_exc()
        window.close()

    threading.Thread(target=listen, daemon=True).start()
    try:
        run(window)
    except Exception:
        traceback.print_exc()
        return 1
    return 0


if __name__ == "__main__":
    result = main()
    sys.stdout.flush()
    os._exit(result)
