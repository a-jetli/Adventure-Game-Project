"""Replay the first fallback batch on a database copy, without changing the campaign."""

import argparse
import json
import sqlite3
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

from game import config
from game.memory import ArchiveCandidate, CampaignStore, CompactionProposal, compact_candidate


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--campaign", type=Path, required=True)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    if not args.execute:
        parser.error("--execute is required to spend provider credits")
    args.run_dir.mkdir(parents=True, exist_ok=False)
    copy = args.run_dir / "campaign.sqlite3"
    with sqlite3.connect(f"file:{args.campaign.resolve()}?mode=ro", uri=True) as source:
        with sqlite3.connect(copy) as destination:
            source.backup(destination)
    store = CampaignStore(copy)
    with store._connect() as db:
        jobs = db.execute("SELECT * FROM background_jobs ORDER BY first_turn_id").fetchall()
        job = next(j for j in jobs if json.loads(j["result_json"] or "{}").get("fallback"))
        turns = tuple(store._row_to_turn(r) for r in db.execute(
            "SELECT * FROM turns WHERE id BETWEEN ? AND ? ORDER BY id",
            (job["first_turn_id"], job["last_turn_id"])))
    entities, hooks, arcs = store._worker_context(turns)
    candidate = ArchiveCandidate(revision=0, turns=turns, job_id=job["id"],
                                 entities=entities, hooks=hooks, arcs=arcs)
    (args.run_dir / "candidate.json").write_text(json.dumps(asdict(candidate), indent=2) + "\n")
    client = config.make_client()
    results = []
    for effort in ("none", "low"):
        for repetition in range(3):
            usage = {}
            def parse(**kwargs):
                kwargs.update(config.reasoning_kwargs(effort))
                completion = client.chat.completions.parse(**kwargs)
                usage.update(completion.usage.model_dump())
                return completion
            proxy = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(parse=parse)))
            output = compact_candidate(proxy, candidate, config.MODEL_SUMMARY)
            with store._connect() as db:
                error = store._story_memory_error(db, CompactionProposal(candidate, output))
            results.append(dict(effort=effort, repetition=repetition + 1, error=error,
                                output=output.model_dump(mode="json"), usage=usage))
            (args.run_dir / "results.json").write_text(json.dumps(results, indent=2) + "\n")
            print(f"{effort} {repetition + 1}: {error or 'accepted'}", flush=True)


if __name__ == "__main__":
    main()
