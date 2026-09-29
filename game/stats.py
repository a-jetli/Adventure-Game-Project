import json
import os
import threading
from dataclasses import dataclass, field, asdict
from datetime import datetime


def usage_counts(usage) -> tuple[int, int, int]:
    """Return input, output, and cached-input tokens from an SDK usage object."""
    if usage is None:
        return 0, 0, 0

    def value(record, name, default=0):
        return record.get(name, default) if isinstance(record, dict) \
            else getattr(record, name, default)

    input_tokens = int(value(usage, "prompt_tokens") or 0)
    output_tokens = int(value(usage, "completion_tokens") or 0)
    details = value(usage, "prompt_tokens_details", None)
    if isinstance(details, dict):
        cached_tokens = int(details.get("cached_tokens", 0) or 0)
    else:
        cached_tokens = int(getattr(details, "cached_tokens", 0) or 0)
    return input_tokens, output_tokens, min(input_tokens, cached_tokens)

# The stats file path lives under the shared data root (GAME_DATA_DIR-aware); it's
# read live from game.logs at flush time so per-session isolation applies here too.


@dataclass
class CallRecord:
    turn: int
    player_input: str
    success: bool
    failure_type: str | None      # None on success
    retry_succeeded: bool         # True if first parse failed but retry worked
    input_tokens: int
    output_tokens: int
    latency_ms: float
    model: str
    cached_input_tokens: int = 0
    # What the packet builder thought this prompt would cost, and where it went.
    # Kept beside the provider's own count so the section allowances in
    # docs/architecture-overview.md can be tuned from measurements.
    estimated_input_tokens: int = 0
    prompt_sections: dict[str, int] | None = None
    stream_requested: bool = False
    first_narrative_ms: float | None = None  # API prose arrival, before UI animation.


@dataclass
class RetrievalRecord:
    turn: int
    reason: str
    requested: dict[str, int]
    found_records: int
    missing_targets: list[str]
    ambiguous_queries: list[str]
    estimated_tokens: int
    empty: bool
    oversized: bool


@dataclass
class SessionStats:
    session_start: str = field(default_factory=lambda: datetime.now().isoformat())
    calls: list[CallRecord] = field(default_factory=list)
    retrievals: list[RetrievalRecord] = field(default_factory=list)
    lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    # running totals — updated after each call
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_cached_input_tokens: int = 0
    total_calls: int = 0
    failed_calls: int = 0
    retry_successes: int = 0

    def record(self, record: CallRecord):
        with self.lock:
            self.calls.append(record)
            self.total_input_tokens  += record.input_tokens
            self.total_output_tokens += record.output_tokens
            self.total_cached_input_tokens += record.cached_input_tokens
            self.total_calls         += 1
            if not record.success:
                self.failed_calls += 1
            if record.retry_succeeded:
                self.retry_successes += 1

    def record_retrieval(self, record: RetrievalRecord):
        with self.lock:
            self.retrievals.append(record)

    def summary(self) -> str:
        with self.lock:
            if self.total_calls == 0:
                return "No LLM calls recorded."
            success_rate = ((self.total_calls - self.failed_calls) / self.total_calls) * 100
            lines = [
                f"Session summary ({self.total_calls} calls)",
                f"  Success rate:    {success_rate:.1f}%",
                f"  Retry successes: {self.retry_successes}",
                f"  Hard failures:   {self.failed_calls}",
                f"  Input tokens:    {self.total_input_tokens:,}",
                f"  Output tokens:   {self.total_output_tokens:,}",
                f"  Cached input:    {self.total_cached_input_tokens:,}",
            ]

            # failure breakdown
            failure_types: dict[str, int] = {}
            for c in self.calls:
                if c.failure_type:
                    failure_types[c.failure_type] = failure_types.get(c.failure_type, 0) + 1
            if failure_types:
                lines.append("  Failure breakdown:")
                for ftype, count in failure_types.items():
                    lines.append(f"    {ftype}: {count}")

            # Token trend — first half vs second half, NARRATIVE turns only (turn >= 0).
            # Background memory calls use turn -1 and would dilute the signal; this is
            # meant to answer "is the per-turn prompt growing as the campaign ages?"
            turn_calls = [c for c in self.calls if c.turn >= 0]
            if len(turn_calls) >= 4 and turn_calls[0].input_tokens:
                mid = len(turn_calls) // 2
                first_half_avg = sum(c.input_tokens for c in turn_calls[:mid]) / mid
                second_half_avg = sum(c.input_tokens for c in turn_calls[mid:]) / (len(turn_calls) - mid)
                delta = ((second_half_avg - first_half_avg) / first_half_avg) * 100
                lines.append(f"  Input token drift: {delta:+.1f}% "
                             "(first half → second half, narrative turns only)")

            # How close the built-in estimator runs to the provider's count. The
            # estimator is deliberately conservative, so expect a positive gap.
            measured = [c for c in self.calls
                        if c.estimated_input_tokens and c.input_tokens]
            if measured:
                gap = sum(c.estimated_input_tokens - c.input_tokens for c in measured)
                actual = sum(c.input_tokens for c in measured)
                lines.append(f"  Estimator gap:     {gap / actual * 100:+.1f}% "
                             f"over {len(measured)} calls")
                worst = max(measured, key=lambda c: c.input_tokens)
                if worst.prompt_sections:
                    parts = ", ".join(
                        f"{name} {size:,}"
                        for name, size in sorted(worst.prompt_sections.items())
                        if name != "total"
                    )
                    lines.append(f"  Largest packet:    {worst.input_tokens:,} actual "
                                 f"({parts})")

            if self.retrievals:
                empty = sum(record.empty for record in self.retrievals)
                ambiguous = sum(bool(record.ambiguous_queries)
                                for record in self.retrievals)
                oversized = sum(record.oversized for record in self.retrievals)
                lines.append(
                    f"  Memory requests:   {len(self.retrievals)} "
                    f"({empty} empty, {ambiguous} ambiguous, {oversized} oversized)"
                )

            return "\n".join(lines)

    def flush(self):
        from game import logs   # lazy: avoids any import cycle; honors GAME_DATA_DIR
        with self.lock:
            os.makedirs(os.path.dirname(logs.STATS_FILE), exist_ok=True)
            # Build a plain dict we can write to JSON (leave the lock object out)
            data = {
                "session_start": self.session_start,
                "calls": [asdict(c) for c in self.calls],
                "retrievals": [asdict(r) for r in self.retrievals],
                "total_input_tokens": self.total_input_tokens,
                "total_output_tokens": self.total_output_tokens,
                "total_cached_input_tokens": self.total_cached_input_tokens,
                "total_calls": self.total_calls,
                "failed_calls": self.failed_calls,
                "retry_successes": self.retry_successes,
            }
            with open(logs.STATS_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
