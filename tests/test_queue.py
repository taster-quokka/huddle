import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from huddle.queue import add_task, claim_next, complete_task, load_queue


def test_concurrent_append_survives_completion(tmp_path):
    q = tmp_path / "queue.jsonl"
    add_task(q, "first")
    claimed = claim_next(q)
    add_task(q, "added while running")  # submission during execution
    assert complete_task(q, claimed["id"], claimed["claim"], "done", {})
    tasks = {e["task"]: e["status"] for e in load_queue(q)}
    assert tasks == {"first": "done", "added while running": "pending"}


def test_second_runner_cannot_claim_same_task(tmp_path):
    q = tmp_path / "queue.jsonl"
    add_task(q, "only")
    assert claim_next(q) is not None
    assert claim_next(q) is None


def test_stale_claim_is_reconciled(tmp_path):
    q = tmp_path / "queue.jsonl"
    add_task(q, "orphaned")
    claimed = claim_next(q)
    entries = load_queue(q)
    entries[0]["claimed_at"] = 0  # runner died long ago
    from huddle.queue import save_queue
    save_queue(q, entries)
    reclaimed = claim_next(q)
    assert reclaimed is not None
    assert reclaimed["id"] == claimed["id"]
    assert reclaimed["claim"] != claimed["claim"]
