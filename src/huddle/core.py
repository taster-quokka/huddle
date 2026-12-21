from __future__ import annotations

import hashlib
import json
import shlex
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Worker:
    """One AI worker. `command` is a shell template; {brief} is replaced
    with the path to the brief file, {output} with the output file path.
    Example: "codex exec --full-auto < {brief}"
    """

    name: str
    role: str  # e.g. "research", "implement", "review"
    command: str
    timeout_secs: int = 600
    retries: int = 1  # retry once on timeout / non-zero exit with no output


@dataclass
class Budget:
    max_calls: int = 12
    max_seconds: int = 3600
    max_rounds: int = 3


@dataclass
class RunState:
    task: str
    workdir: Path
    calls: int = 0
    started_at: float = field(default_factory=time.time)
    log: list[dict] = field(default_factory=list)

    def record(self, **entry) -> None:
        entry["at"] = round(time.time() - self.started_at, 1)
        self.log.append(entry)
        (self.workdir / "run-log.json").write_text(
            json.dumps(self.log, ensure_ascii=False, indent=2), encoding="utf-8"
        )


class BudgetExceeded(Exception):
    pass


class WorkerFailed(Exception):
    """A worker exited non-zero or timed out after retries.

    The pipeline stops instead of feeding error text to the next role.
    """


def _check_budget(state: RunState, budget: Budget) -> None:
    if state.calls >= budget.max_calls:
        raise BudgetExceeded(f"call budget reached ({budget.max_calls})")
    if time.time() - state.started_at > budget.max_seconds:
        raise BudgetExceeded(f"time budget reached ({budget.max_seconds}s)")


def call_worker(
    worker: Worker, brief: str, state: RunState, budget: Budget, label: str
) -> str:
    """Run one worker with a brief file; return its output text.

    The worker only ever sees the brief the conductor wrote for it —
    never the full conversation. That is the main token saving.
    """
    # Cache: identical brief + command never spends quota twice.
    cache_key = hashlib.sha256(
        (worker.command + "\0" + brief).encode("utf-8")
    ).hexdigest()
    cache_path = state.workdir / ".cache" / f"{cache_key}.md"
    if cache_path.exists():
        output = cache_path.read_text(encoding="utf-8")
        state.record(
            worker=worker.name, role=worker.role, label=label,
            status="cache-hit", seconds=0.0, output_chars=len(output),
        )
        return output

    _check_budget(state, budget)
    brief_path = state.workdir / f"brief-{label}.md"
    output_path = state.workdir / f"out-{label}.md"
    brief_path.write_text(brief, encoding="utf-8")

    cmd = worker.command.format(
        brief=shlex.quote(str(brief_path)), output=shlex.quote(str(output_path))
    )
    started = time.time()
    output, status = "", "not-run"
    for attempt in range(worker.retries + 1):
        if attempt:
            _check_budget(state, budget)
            if output_path.exists():
                output_path.unlink()
        state.calls += 1
        try:
            proc = subprocess.run(
                cmd,
                shell=True,
                capture_output=True,
                text=True,
                timeout=worker.timeout_secs,
                cwd=state.workdir,
            )
            output = ""
            if output_path.exists():
                output = output_path.read_text(encoding="utf-8").strip()
            if not output:
                output = proc.stdout.strip()
            status = "ok" if proc.returncode == 0 else f"exit {proc.returncode}"
            if proc.returncode != 0 and proc.stderr.strip():
                output = output or proc.stderr.strip()[-2000:]
        except subprocess.TimeoutExpired:
            output, status = "", "timeout"
        if status == "ok" and output:
            break

    if status == "ok" and output:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(output, encoding="utf-8")

    state.record(
        worker=worker.name,
        role=worker.role,
        label=label,
        status=status,
        seconds=round(time.time() - started, 1),
        output_chars=len(output),
    )
    if status != "ok":
        raise WorkerFailed(f"{worker.name} ({label}) failed: {status}: {output[-500:]}")
    return output


REVIEW_RULE = (
    "Review rule: if you agree, reply with exactly one line starting with "
    "'AGREE'. Otherwise list only concrete problems, each with evidence. "
    "Do not restate or summarize the work."
)


def run_pipeline(
    task: str,
    workers: dict[str, Worker],
    workdir: Path,
    budget: Budget | None = None,
) -> dict:
    """research -> implement -> review, looping while the reviewer objects.

    workers must contain roles: research, implement, review.
    Returns a summary dict; all artifacts stay in workdir.
    """
    budget = budget or Budget()
    workdir.mkdir(parents=True, exist_ok=True)
    state = RunState(task=task, workdir=workdir)
    (workdir / "task.md").write_text(task, encoding="utf-8")

    result: dict = {"task": task, "rounds": 0, "agreed": False}
    try:
        research = call_worker(
            workers["research"],
            f"# Task\n{task}\n\nResearch only. Return findings, options, "
            "and risks. Do not implement.",
            state,
            budget,
            "research",
        )
        (workdir / "research.md").write_text(research, encoding="utf-8")

        feedback = ""
        for round_no in range(1, budget.max_rounds + 1):
            result["rounds"] = round_no
            brief = (
                f"# Task\n{task}\n\n# Research\n{research}\n"
            )
            if feedback:
                brief += f"\n# Reviewer objections to address\n{feedback}\n"
            brief += "\nImplement the task. Report what you changed and how you verified it."
            impl = call_worker(
                workers["implement"], brief, state, budget, f"implement-{round_no}"
            )
            (workdir / "implementation.md").write_text(impl, encoding="utf-8")

            review = call_worker(
                workers["review"],
                f"# Task\n{task}\n\n# Implementation report\n{impl}\n\n{REVIEW_RULE}",
                state,
                budget,
                f"review-{round_no}",
            )
            (workdir / f"review-{round_no}.md").write_text(review, encoding="utf-8")
            if review.strip().upper().startswith("AGREE"):
                result["agreed"] = True
                break
            if review.strip() == feedback.strip():
                # Same objections twice: no progress, stop instead of burning budget.
                result["stalled"] = True
                break
            feedback = review
    except BudgetExceeded as exc:
        result["budget_exceeded"] = str(exc)
    except WorkerFailed as exc:
        result["worker_failed"] = str(exc)

    result["calls"] = state.calls
    result["seconds"] = round(time.time() - state.started_at, 1)
    (workdir / "result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return result
