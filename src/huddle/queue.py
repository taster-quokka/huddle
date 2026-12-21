from __future__ import annotations

import json
import time
from pathlib import Path


def default_queue_path() -> Path:
    return Path.home() / ".huddle" / "queue.jsonl"


def add_task(queue_path: Path, task: str) -> dict:
    queue_path.parent.mkdir(parents=True, exist_ok=True)
    entry = {"task": task, "status": "pending", "added_at": int(time.time())}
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


def save_queue(queue_path: Path, entries: list[dict]) -> None:
    queue_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = queue_path.with_suffix(".jsonl.tmp")
    tmp.write_text(
        "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries),
        encoding="utf-8",
    )
    tmp.replace(queue_path)
