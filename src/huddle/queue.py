from __future__ import annotations

import fcntl
import json
import time
import uuid
from contextlib import contextmanager
from pathlib import Path


def default_queue_path() -> Path:
    return Path.home() / ".huddle" / "queue.jsonl"


@contextmanager
def _locked(queue_path: Path):
    """Exclusive lock for queue read-modify-write cycles.

    Appends and claims/completions all take this lock, so a task added
    while a runner is working is never overwritten by the runner's
    older snapshot, and two runners cannot claim the same task.
    """
    queue_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = queue_path.with_suffix(queue_path.suffix + ".lock")
    with lock_path.open("a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


def add_task(queue_path: Path, task: str) -> dict:
    entry = {
        "id": _new_id(),
        "task": task,
        "status": "pending",
        "added_at": int(time.time()),
    }
    with _locked(queue_path):
        with queue_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def load_queue(queue_path: Path) -> list[dict]:
    if not queue_path.exists():
        return []
    entries = []
    for line in queue_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("{"):
            entries.append(json.loads(line))
        else:
            # Plain-text line added by hand (e.g. from a phone): treat as a task.
            entries.append({"task": line, "status": "pending"})
    return entries


def _save(queue_path: Path, entries: list[dict]) -> None:
    tmp = queue_path.with_suffix(queue_path.suffix + ".tmp")
    tmp.write_text(
        "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries),
        encoding="utf-8",
    )
    tmp.replace(queue_path)


def save_queue(queue_path: Path, entries: list[dict]) -> None:
    with _locked(queue_path):
        _save(queue_path, entries)


def claim_next(queue_path: Path, stale_after_secs: int = 7200) -> dict | None:
    """Atomically claim the oldest pending task. Returns it or None.

    A task claimed longer than stale_after_secs ago (runner died) is
    returned to pending and can be claimed again.
    """
    with _locked(queue_path):
        entries = load_queue(queue_path)
        now = int(time.time())
        changed = False
        for entry in entries:
            if entry.get("status") == "claimed" and (
                now - int(entry.get("claimed_at", 0)) > stale_after_secs
            ):
                entry["status"] = "pending"
                entry.pop("claimed_at", None)
                entry.pop("claim", None)
                changed = True
        claimed = None
        for entry in entries:
            if entry.get("status", "pending") == "pending":
                entry.setdefault("id", _new_id())
                entry["status"] = "claimed"
                entry["claimed_at"] = now
                entry["claim"] = _new_id()
                claimed = dict(entry)
                changed = True
                break
        if changed:
            _save(queue_path, entries)
        return claimed


def complete_task(
    queue_path: Path, task_id: str, claim: str, status: str, extra: dict
) -> bool:
    """Record a claimed task's outcome without losing concurrent appends.

    Reloads under the lock, so tasks added while this one ran survive.
    Returns False if the claim no longer owns the task.
    """
    with _locked(queue_path):
        entries = load_queue(queue_path)
        for entry in entries:
            if entry.get("id") == task_id:
                if entry.get("claim") != claim:
                    return False
                entry["status"] = status
                entry.update(extra)
                entry.pop("claim", None)
                _save(queue_path, entries)
                return True
        return False
