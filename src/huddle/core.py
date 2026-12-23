from __future__ import annotations

import fcntl
import hashlib
import json
import shlex
import shutil
import subprocess
import tempfile
import uuid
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


def _snapshot(directory: Path) -> dict[str, str]:
    """Hash files in a worker's directory (its produced artifacts)."""
    out = {}
    if not directory.exists():
        return out
    for f in sorted(directory.rglob("*")):
        if f.is_file() and f.name not in ("brief.md", "out.md"):
            out[str(f.relative_to(directory))] = hashlib.sha256(
                f.read_bytes()
            ).hexdigest()
    return out


def role_dir(workdir: Path, label: str) -> Path:
    return workdir / "roles" / label


def call_worker(
    worker: Worker,
    brief: str,
    state: RunState,
    budget: Budget,
    label: str,
    shared_files: list[tuple[Path, str]] | None = None,
    seed_files: list[tuple[Path, str]] | None = None,
) -> str:
    """Run one worker with a brief file; return its output text.

    The worker runs in its own directory containing only its brief and
    any explicitly shared files — never the whole workdir, so role
    scoping is enforced by the filesystem, not just the prompt.
    Empty output is a failure, not a result.
    """
    destinations = [rel for _, rel in (shared_files or [])]
    duplicates = sorted({d for d in destinations if destinations.count(d) > 1})
    if duplicates:
        raise WorkerFailed(
            f"staged path conflict at {label}: "
            + ", ".join(f"shared/{d}" for d in duplicates)
            + " would receive two different files"
        )
    workdir = role_dir(state.workdir, label)
    workdir.mkdir(parents=True, exist_ok=True)
    # Shared inputs are replaced wholesale, so stale files from an
    # earlier run in the same workdir cannot leak into this call.
    shutil.rmtree(workdir / "shared", ignore_errors=True)
    for src, rel in shared_files or []:
        dest = workdir / "shared" / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if src.is_file():
            shutil.copy2(src, dest)

    # Cache: identical brief + command never spends quota twice, but a
    # hit is only valid while the artifacts that call produced still
    # exist unchanged. A deleted artifact forces a real rerun.
    # Shared input files are part of the call's identity: if their
    # content changed, a cached verdict about the old content is stale.
    shared_fingerprint = "\0".join(
        [f"shared:{rel}:{hashlib.sha256(src.read_bytes()).hexdigest()}"
         for src, rel in sorted(shared_files or [], key=lambda pair: pair[1])
         if src.is_file()]
        + [f"seed:{rel}:{hashlib.sha256(src.read_bytes()).hexdigest()}"
           for src, rel in sorted(seed_files or [], key=lambda pair: pair[1])
           if src.is_file()]
    )
    cache_key = hashlib.sha256(
        (worker.name + "\0" + worker.command + "\0" + brief
         + "\0" + shared_fingerprint).encode("utf-8")
    ).hexdigest()
    cache_path = state.workdir / ".cache" / f"{cache_key}.json"
    if cache_path.exists():
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
        current = {
            k: v for k, v in _snapshot(workdir).items()
            if Path(k).parts[0] != "shared"
        }
        if cached.get("output") and current == cached.get("artifacts", {}):
            state.record(
                worker=worker.name, role=worker.role, label=label,
                status="cache-hit", seconds=0.0,
                output_chars=len(cached["output"]),
            )
            return cached["output"]

    _check_budget(state, budget)
    # Execute in a throwaway directory holding only the brief and any
    # shared files, so other roles' artifacts are not reachable by
    # relative path. Produced files are copied back afterwards.
    sandbox = Path(tempfile.mkdtemp(prefix="huddle-"))
    brief_path = sandbox / "brief.md"
    output_path = sandbox / "out.md"
    brief_path.write_text(brief, encoding="utf-8")
    for src, rel in shared_files or []:
        dest = sandbox / "shared" / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if src.is_file():
            shutil.copy2(src, dest)
    for src, rel in seed_files or []:
        dest = sandbox / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if src.is_file():
            shutil.copy2(src, dest)
    (workdir / "brief.md").write_text(brief, encoding="utf-8")

    cmd = worker.command.format(
        brief=shlex.quote(str(brief_path)), output=shlex.quote(str(output_path))
    )
    output, status = "", "not-run"
    for attempt in range(worker.retries + 1):
        _check_budget(state, budget)
        remaining = budget.max_seconds - (time.time() - state.started_at)
        if remaining <= 0:
            raise BudgetExceeded(f"time budget reached ({budget.max_seconds}s)")
        if output_path.exists():
            output_path.unlink()
        state.calls += 1
        started = time.time()
        try:
            proc = subprocess.run(
                cmd,
                shell=True,
                capture_output=True,
                text=True,
                timeout=min(worker.timeout_secs, remaining),
                cwd=sandbox,
            )
            output = ""
            if output_path.exists():
                output = output_path.read_text(encoding="utf-8").strip()
            if not output:
                output = proc.stdout.strip()
            if proc.returncode != 0:
                status = f"exit {proc.returncode}"
                if proc.stderr.strip():
                    output = output or proc.stderr.strip()[-2000:]
            elif not output:
                status = "empty-output"
            else:
                status = "ok"
        except subprocess.TimeoutExpired:
            output, status = "", "timeout"
        state.record(
            worker=worker.name,
            role=worker.role,
            label=label,
            attempt=attempt + 1,
            status=status,
            seconds=round(time.time() - started, 1),
            output_chars=len(output),
        )
        if status == "ok":
            break

    if status != "ok":
        raise WorkerFailed(f"{worker.name} ({label}) failed: {status}: {output[-500:]}")

    # Publish the sandbox as a replacement snapshot: files the worker
    # deleted (including seeded ones) disappear from the persisted
    # round directory too, instead of surviving from an earlier run.
    for child in workdir.iterdir():
        if child.name == "brief.md":
            continue
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()
    for f in sorted(sandbox.rglob("*")):
        if f.is_file() and f.name not in ("brief.md", "out.md"):
            dest = workdir / f.relative_to(sandbox)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, dest)
    shutil.rmtree(sandbox, ignore_errors=True)
    after = _snapshot(workdir)
    produced = {
        k: v for k, v in after.items()
        if Path(k).parts[0] != "shared"
    }
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(
        json.dumps({"output": output, "artifacts": produced}, ensure_ascii=False),
        encoding="utf-8",
    )
    return output


REVIEW_RULE = (
    "Review rule: if you agree, reply with exactly one line: AGREE. "
    "If you cannot judge without missing material or a human decision, "
    "reply with one line starting 'NEEDS_INPUT:' naming what is needed. "
    "Otherwise list only concrete problems, each with evidence. "
    "Do not restate or summarize the work."
)


def _load_state(workdir: Path, task: str) -> dict:
    path = workdir / "state.json"
    if path.exists():
        saved = json.loads(path.read_text(encoding="utf-8"))
        if saved.get("task") == task:
            return saved
    return {
        "run_id": uuid.uuid4().hex[:12],
        "task": task,
        "status": "running",
        "calls": 0,
        "stages": {},
        "attempt": None,
    }


def _save_state(workdir: Path, saved: dict, state: RunState) -> None:
    saved["calls"] = state.calls
    (workdir / "state.json").write_text(
        json.dumps(saved, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _run_pipeline_impl(
    task: str,
    workers: dict[str, Worker] | None,
    workdir: Path,
    budget: Budget | None = None,
    force_retry_unknown: bool = False,
    inputs: list[Path] | None = None,
    allow_config_change: bool = False,
) -> dict:
    """research -> implement -> review, looping while the reviewer objects.

    State is persisted after every stage (state.json: run_id, completed
    stages with outputs and artifact fingerprints, call count). Calling
    again with the same workdir and task resumes: completed stages are
    skipped without spending calls, and the budget keeps counting from
    where it left off. If a previous process died mid-call, the attempt
    is marked unknown and the run stops for an operator decision
    instead of blindly re-calling (the external worker may have run);
    pass force_retry_unknown=True to retry it anyway.
    """
    workdir = workdir.resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    saved = _load_state(workdir, task)
    if saved.get("status") in ("agreed", "stalled"):
        # A finished run re-invoked in the same workdir is a new run
        # (cache still applies); only unfinished runs resume.
        saved = {
            "run_id": uuid.uuid4().hex[:12], "task": task,
            "status": "running", "calls": 0, "stages": {}, "attempt": None,
        }
    # Bind the run to its original worker configuration and budget.
    # Resuming without explicit settings reuses the saved ones instead
    # of silently falling back to defaults; explicitly different
    # settings are rejected unless the operator overrides.
    def config_of(ws, b):
        return {
            "workers": {
                role: {"name": w.name, "command": w.command,
                       "timeout_secs": w.timeout_secs, "retries": w.retries}
                for role, w in ws.items()
            },
            "budget": {"max_calls": b.max_calls, "max_seconds": b.max_seconds,
                       "max_rounds": b.max_rounds},
        }

    saved_config = saved.get("config")
    if workers is None and saved_config:
        workers = {
            role: Worker(role=role, **spec)
            for role, spec in saved_config["workers"].items()
        }
    if budget is None and saved_config:
        budget = Budget(**saved_config["budget"])
    budget = budget or Budget()
    if workers is None:
        raise WorkerFailed("no worker configuration supplied or saved")
    current_config = config_of(workers, budget)
    def relevant(config):
        # Workers for completed stages no longer matter; pending
        # roles and the budget are what a resume must preserve.
        pending = {
            role: spec for role, spec in config["workers"].items()
            if not any(k.startswith(role) for k in saved["stages"])
            or role == "review"
        }
        return {"workers": pending, "budget": config["budget"]}

    if saved_config and saved["stages"] and relevant(current_config) != relevant(saved_config):
        if not allow_config_change:
            result = {
                "task": task, "run_id": saved["run_id"], "rounds": 0,
                "agreed": False, "status": "config_changed",
                "calls": saved.get("calls", 0), "seconds": 0.0,
                "worker_failed": (
                    "worker configuration or budget differs from the "
                    "paused run; resume with the original settings or "
                    "pass --override-config to change them explicitly"
                ),
            }
            (workdir / "result.json").write_text(
                json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            return result
    saved["config"] = current_config
    state = RunState(task=task, workdir=workdir, calls=saved.get("calls", 0))
    # Explicit input files (e.g. attached when resuming a NEEDS_INPUT
    # run) are copied into the workdir and staged for the reviewer
    # under shared/, with path+hash in the stage cache identity.
    input_dir = workdir / "inputs"
    for src in inputs or []:
        input_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, input_dir / Path(src).name)
    # Attachments stage under shared/inputs/ so a same-named produced
    # artifact (shared/report.txt) and reference (shared/inputs/report.txt)
    # both arrive without colliding.
    input_files = [
        (f, f"inputs/{f.name}") for f in sorted(input_dir.glob("*")) if f.is_file()
    ] if input_dir.exists() else []
    if input_files:
        saved["inputs"] = [
            {"path": rel,
             "sha256": hashlib.sha256(src.read_bytes()).hexdigest()}
            for src, rel in input_files
        ]
    (workdir / "task.md").write_text(task, encoding="utf-8")

    result: dict = {
        "task": task, "run_id": saved["run_id"], "rounds": 0, "agreed": False,
    }
    changed_inputs: list[str] = []
    if inputs and saved["stages"]:
        impl_rounds = [
            int(k.partition("-")[2]) for k in saved["stages"]
            if k.startswith("implement-")
        ]
        result["rerun_from"] = f"review-{max(impl_rounds, default=1)}"
        changed_inputs.append(
            "input attached: " + ", ".join(Path(i).name for i in inputs)
        )

    def order(label: str) -> tuple[int, int]:
        if label == "research":
            return (0, 0)
        kind, _, num = label.partition("-")
        return (int(num), 1 if kind == "implement" else 2)

    def invalidate_from(label: str, reason: str) -> None:
        for other in list(saved["stages"]):
            if order(other) >= order(label):
                del saved["stages"][other]
        if "rerun_from" not in result:
            result["rerun_from"] = label
        changed_inputs.append(reason)

    # Operator edits while paused: research.md / implementation.md are
    # the visible stage outputs. Adopt an edited version as the new
    # stage output and invalidate everything that read the old one.
    for label, filename, downstream in (
        ("research", "research.md", "implement-1"),
    ):
        done = saved["stages"].get(label)
        visible = workdir / filename
        if done and visible.exists():
            edited = visible.read_text(encoding="utf-8")
            if edited != done["output"]:
                done["output"] = edited
                invalidate_from(downstream, f"{filename} changed")

    def stage(label, worker, brief, **kwargs):
        # Input fingerprint: the brief plus every staged/seeded file's
        # path and hash. A completed stage is reused only while the
        # inputs it actually read are unchanged.
        fingerprint = hashlib.sha256(
            (brief + "\0" + "\0".join(
                f"{rel}:{hashlib.sha256(src.read_bytes()).hexdigest()}"
                for key in ("shared_files", "seed_files")
                for src, rel in sorted(kwargs.get(key) or [], key=lambda p: p[1])
                if src.is_file()
            )).encode("utf-8")
        ).hexdigest()
        done = saved["stages"].get(label)
        if done is not None:
            current = {
                k: v for k, v in _snapshot(role_dir(workdir, label)).items()
                if Path(k).parts[0] != "shared"
            }
            if done.get("input_fingerprint") not in (None, fingerprint):
                invalidate_from(label, f"inputs to {label} changed")
            elif current != done.get("artifacts", {}):
                # Artifacts edited while paused: adopt the new version
                # and invalidate downstream verdicts about the old one.
                done["artifacts"] = current
                kind, _, num = label.partition("-")
                downstream = f"review-{num}" if kind == "implement" else label
                invalidate_from(downstream, f"{label} artifacts changed")
                return done["output"]
            else:
                return done["output"]
        if saved.get("attempt") == label and not force_retry_unknown:
            raise WorkerFailed(
                f"unknown attempt at {label}: previous process ended "
                "mid-call; check the worker, then resume with "
                "force_retry_unknown"
            )
        saved["attempt"] = label
        _save_state(workdir, saved, state)
        try:
            output = call_worker(worker, brief, state, budget, label, **kwargs)
        except (BudgetExceeded, WorkerFailed):
            # A clean failure is known; only a process death leaves the
            # attempt marker behind.
            saved["attempt"] = None
            _save_state(workdir, saved, state)
            raise
        artifacts = {
            k: v for k, v in _snapshot(role_dir(workdir, label)).items()
            if Path(k).parts[0] != "shared"
        }
        saved["stages"][label] = {
            "output": output, "artifacts": artifacts,
            "input_fingerprint": fingerprint,
        }
        saved["attempt"] = None
        _save_state(workdir, saved, state)
        return output

    try:
        research = stage(
            "research", workers["research"],
            f"# Task\n{task}\n\nResearch only. Return findings, options, "
            "and risks. Do not implement.",
        )
        (workdir / "research.md").write_text(research, encoding="utf-8")

        feedback = ""
        prev_artifacts: list[tuple[Path, str]] = []
        for round_no in range(1, budget.max_rounds + 1):
            result["rounds"] = round_no
            brief = f"# Task\n{task}\n\n# Research\n{research}\n"
            if feedback:
                brief += f"\n# Reviewer objections to address\n{feedback}\n"
            if prev_artifacts:
                listing = "\n".join(f"- {rel}" for _, rel in prev_artifacts)
                brief += (
                    "\n# Previous implementation artifacts\n"
                    "Your working directory already contains a copy of the "
                    "previous round's outputs at these relative paths:\n"
                    f"{listing}\nRevise them in place; keep unrelated "
                    "files intact.\n"
                )
            brief += "\nImplement the task. Report what you changed and how you verified it."
            impl = stage(
                f"implement-{round_no}", workers["implement"], brief,
                seed_files=prev_artifacts or None,
            )
            (workdir / "implementation.md").write_text(impl, encoding="utf-8")

            impl_dir = role_dir(workdir, f"implement-{round_no}")
            shared = [
                (f, str(f.relative_to(impl_dir)))
                for f in sorted(impl_dir.rglob("*"))
                if f.is_file() and f.name not in ("brief.md", "out.md")
                and "shared" not in f.relative_to(impl_dir).parts
            ]
            # Manifest lists exactly what the reviewer receives,
            # attachments included, at their staged paths.
            result["shared_to_review"] = [
                {"path": rel,
                 "sha256": hashlib.sha256(src.read_bytes()).hexdigest()}
                for src, rel in shared + input_files
            ]
            prev_artifacts = shared
            review = stage(
                f"review-{round_no}", workers["review"],
                f"# Task\n{task}\n\n# Implementation report\n{impl}\n\n{REVIEW_RULE}",
                shared_files=shared + input_files,
            )
            (workdir / f"review-{round_no}.md").write_text(review, encoding="utf-8")
            text = review.strip()
            if text == "AGREE":
                result["agreed"] = True
                saved["status"] = "agreed"
                break
            if text.startswith("NEEDS_INPUT:"):
                # Waiting on material or a human decision: stop here.
                # The stage is not kept as completed, so resuming after
                # the input arrives re-runs the review.
                result["status"] = "waiting_input"
                result["needs_input"] = text[len("NEEDS_INPUT:"):].strip()
                saved["status"] = "waiting_input"
                saved["needs_input"] = result["needs_input"]
                del saved["stages"][f"review-{round_no}"]
                break
            if text.startswith("REVISE:"):
                text = text[len("REVISE:"):].strip()
            if text == feedback.strip():
                result["stalled"] = True
                saved["status"] = "stalled"
                break
            feedback = text
    except BudgetExceeded as exc:
        result["budget_exceeded"] = str(exc)
        saved["status"] = "budget_exceeded"
    except WorkerFailed as exc:
        result["worker_failed"] = str(exc)
        saved["status"] = (
            "unknown_attempt" if "unknown attempt" in str(exc) else "worker_failed"
        )

    if saved.get("status") in ("running", "budget_exceeded", "worker_failed") and not (
        result.get("budget_exceeded") or result.get("worker_failed")
    ):
        saved["status"] = "finished"
    result["status"] = saved.get("status", "running")
    if changed_inputs:
        result["changed_inputs"] = changed_inputs
    result["calls"] = state.calls
    result["seconds"] = round(time.time() - state.started_at, 1)
    _save_state(workdir, saved, state)
    (workdir / "result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return result


def _mode_state(workdir: Path, task: str, mode: str) -> dict:
    saved = _load_state(workdir, task)
    if saved.get("status") in ("agreed", "stalled", "completed"):
        saved = {
            "run_id": uuid.uuid4().hex[:12], "task": task,
            "status": "running", "calls": 0, "stages": {}, "attempt": None,
        }
    saved["mode"] = mode
    return saved


def _bind_config(saved, workers, budget, allow_config_change, workdir, task):
    """Reuse saved workers/budget on resume; reject silent changes.

    Returns (workers, budget, error_result_or_None).
    """
    def config_of(ws, b):
        return {
            "workers": {
                role: {"name": w.name, "command": w.command,
                       "timeout_secs": w.timeout_secs, "retries": w.retries}
                for role, w in ws.items()
            },
            "budget": {"max_calls": b.max_calls, "max_seconds": b.max_seconds,
                       "max_rounds": b.max_rounds},
        }

    saved_config = saved.get("config")
    if workers is None and saved_config:
        workers = {
            role: Worker(role=role, **spec)
            for role, spec in saved_config["workers"].items()
        }
    if budget is None and saved_config:
        budget = Budget(**saved_config["budget"])
    budget = budget or Budget()
    if workers is None:
        raise WorkerFailed("no worker configuration supplied or saved")
    current = config_of(workers, budget)
    if saved_config and saved["stages"] and current != saved_config \
            and not allow_config_change:
        result = {
            "task": task, "run_id": saved["run_id"], "rounds": 0,
            "agreed": False, "status": "config_changed",
            "calls": saved.get("calls", 0), "seconds": 0.0,
            "worker_failed": (
                "worker configuration or budget differs from the paused "
                "run; resume with the original settings or pass "
                "--override-config to change them explicitly"
            ),
        }
        (workdir / "result.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return workers, budget, result
    saved["config"] = current
    return workers, budget, None


def _input_files(workdir: Path, inputs) -> list[tuple[Path, str]]:
    input_dir = workdir / "inputs"
    for src in inputs or []:
        input_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, input_dir / Path(src).name)
    if not input_dir.exists():
        return []
    return [
        (f, f"inputs/{f.name}") for f in sorted(input_dir.glob("*")) if f.is_file()
    ]


def _run_stage(saved, state, budget, label, worker, brief,
               force_retry_unknown, shared_files=None):
    fingerprint = hashlib.sha256(
        (brief + "\0" + "\0".join(
            f"{rel}:{hashlib.sha256(src.read_bytes()).hexdigest()}"
            for src, rel in sorted(shared_files or [], key=lambda p: p[1])
            if src.is_file()
        )).encode("utf-8")
    ).hexdigest()
    done = saved["stages"].get(label)
    if done is not None and done.get("input_fingerprint") in (None, fingerprint):
        return done["output"], True
    if saved.get("attempt") == label and not force_retry_unknown:
        raise WorkerFailed(
            f"unknown attempt at {label}: previous process ended mid-call; "
            "check the worker, then resume with force_retry_unknown"
        )
    saved["attempt"] = label
    _save_state(state.workdir, saved, state)
    try:
        output = call_worker(
            worker, brief, state, budget, label, shared_files=shared_files
        )
    except (BudgetExceeded, WorkerFailed):
        saved["attempt"] = None
        _save_state(state.workdir, saved, state)
        raise
    saved["attempt"] = None
    if output.strip().startswith("NEEDS_INPUT:"):
        _save_state(state.workdir, saved, state)
        return output, False
    artifacts = {
        k: v for k, v in _snapshot(role_dir(state.workdir, label)).items()
        if Path(k).parts[0] != "shared"
    }
    saved["stages"][label] = {
        "output": output, "artifacts": artifacts,
        "input_fingerprint": fingerprint,
    }
    _save_state(state.workdir, saved, state)
    return output, True


def _finish(saved, state, result):
    result["calls"] = state.calls
    result["seconds"] = round(time.time() - state.started_at, 1)
    _save_state(state.workdir, saved, state)
    (state.workdir / "result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return result


def _run_single_impl(task, worker, workdir, budget=None, inputs=None,
               force_retry_unknown=False, allow_config_change=False):
    """One worker, one stage: artifacts, limits, and pause/resume,
    without the research/review roles. Completion is not approval."""
    workdir = workdir.resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    saved = _mode_state(workdir, task, "single")
    workers = {"worker": worker} if worker is not None else None
    workers, budget, error = _bind_config(
        saved, workers, budget, allow_config_change, workdir, task
    )
    if error:
        return error
    state = RunState(task=task, workdir=workdir, calls=saved.get("calls", 0))
    (workdir / "task.md").write_text(task, encoding="utf-8")
    result = {"task": task, "run_id": saved["run_id"], "rounds": 1,
              "agreed": False, "mode": "single"}
    try:
        output, done = _run_stage(
            saved, state, budget, "worker", workers["worker"],
            f"# Task\n{task}\n\nDo the task. If you cannot proceed without "
            "missing material or a human decision, reply with one line "
            "starting 'NEEDS_INPUT:' naming what is needed.",
            force_retry_unknown, shared_files=_input_files(workdir, inputs),
        )
        (workdir / "output.md").write_text(output, encoding="utf-8")
        if done:
            result["status"] = saved["status"] = "completed"
        else:
            result["status"] = saved["status"] = "waiting_input"
            result["needs_input"] = output.strip()[len("NEEDS_INPUT:"):].strip()
    except BudgetExceeded as exc:
        result["budget_exceeded"] = str(exc)
        result["status"] = saved["status"] = "budget_exceeded"
    except WorkerFailed as exc:
        result["worker_failed"] = str(exc)
        result["status"] = saved["status"] = "worker_failed"
    return _finish(saved, state, result)


def _run_roundtable_impl(task, participants, workdir, budget=None, inputs=None,
                   force_retry_unknown=False, allow_config_change=False,
                   rounds=None, roster_name=None):
    """Peer roundtable: independent positions, then cross-examination.

    Every participant gets the identical brief each round; round two
    sees the frozen, attributed set of round-one positions. The final
    decision brief is compiled from the turns with no extra model call,
    preserving minority views.
    """
    workdir = workdir.resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    saved = _mode_state(workdir, task, "roundtable")
    workers = (
        {w.name: w for w in participants} if participants is not None else None
    )
    workers, budget, error = _bind_config(
        saved, workers, budget, allow_config_change, workdir, task
    )
    if error:
        return error
    state = RunState(task=task, workdir=workdir, calls=saved.get("calls", 0))
    (workdir / "task.md").write_text(task, encoding="utf-8")
    result = {"task": task, "run_id": saved["run_id"], "rounds": 0,
              "agreed": False, "mode": "roundtable",
              "roster": roster_name or saved.get("roster")}
    if roster_name:
        saved["roster"] = roster_name
    if rounds is None:
        rounds = saved.get("rounds", 2)
    saved["rounds"] = rounds
    input_files = _input_files(workdir, inputs)
    result["participants"] = [
        {"seat": name, "worker": w.name, "command": w.command}
        for name, w in workers.items()
    ]
    result["max_calls"] = budget.max_calls
    try:
        positions = {}
        for name, worker in workers.items():
            output, done = _run_stage(
                saved, state, budget, f"round1-{name}", worker,
                f"# Decision\n{task}\n\nState your proposal, its strongest "
                "reason, and one uncertainty. Be concise.",
                force_retry_unknown, shared_files=input_files,
            )
            if not done:
                result["status"] = saved["status"] = "waiting_input"
                result["needs_input"] = output.strip()[len("NEEDS_INPUT:"):].strip()
                return _finish(saved, state, result)
            positions[name] = output
        result["rounds"] = 1

        positions_listing = "\n\n".join(
            f"## {name}\n{text}" for name, text in positions.items()
        )
        listing = positions_listing
        responses = {}
        for round_no in range(2, rounds + 1):
            responses = {}
            for name, worker in workers.items():
                output, done = _run_stage(
                    saved, state, budget, f"round{round_no}-{name}", worker,
                    f"# Decision\n{task}\n\n# Positions\n{listing}\n\n"
                    "Challenge or improve another participant's proposal, "
                    "and state whether your own position changed and why. "
                    "Be concise.",
                    force_retry_unknown, shared_files=input_files,
                )
                if not done:
                    result["status"] = saved["status"] = "waiting_input"
                    result["needs_input"] = output.strip()[len("NEEDS_INPUT:"):].strip()
                    return _finish(saved, state, result)
                responses[name] = output
            result["rounds"] = round_no
            listing = "\n\n".join(
                f"## {name}\n{text}" for name, text in responses.items()
            )

        # Deterministic transcript from saved turns; no extra model call.
        turns = []
        for round_no in range(1, rounds + 1):
            for name in workers:
                label = f"round{round_no}-{name}"
                stage = saved["stages"].get(label)
                if stage is None:
                    continue
                rel = f"turns/{label}.md"
                turn_path = workdir / rel
                turn_path.parent.mkdir(parents=True, exist_ok=True)
                turn_path.write_text(stage["output"], encoding="utf-8")
                turns.append({"round": round_no, "seat": name, "path": rel})
        final_listing = listing
        sections = [f"# Decision brief\n\n{task}",
                    f"# Final positions\n\n{final_listing}"]
        for round_no in range(1, rounds + 1):
            body = "\n\n".join(
                f"## {t['seat']} ([turn]({t['path']}))\n\n"
                + saved["stages"][f"round{round_no}-{t['seat']}"]["output"]
                for t in turns if t["round"] == round_no
            )
            sections.append(f"# Round {round_no}\n\n{body}")
        sections.append(
            "# Next\n\nThe operator decides whether to adopt an option; "
            "disagreements above are preserved as stated. Record the "
            "adopted decision with `huddle decide <workdir> \"...\"`.")
        (workdir / "decision.md").write_text(
            "\n\n".join(sections) + "\n", encoding="utf-8")
        transcript = {
            "run_id": saved["run_id"], "roster": result.get("roster"),
            "participants": result["participants"], "turns": turns,
            "operator_decision": saved.get("operator_decision"),
        }
        (workdir / "transcript.json").write_text(
            json.dumps(transcript, ensure_ascii=False, indent=2),
            encoding="utf-8")
        result["transcript"] = "transcript.json"
        result["turns"] = turns
        result["status"] = saved["status"] = "completed"
    except BudgetExceeded as exc:
        result["budget_exceeded"] = str(exc)
        result["status"] = saved["status"] = "budget_exceeded"
    except WorkerFailed as exc:
        result["worker_failed"] = str(exc)
        result["status"] = saved["status"] = "worker_failed"
    return _finish(saved, state, result)


def _with_workdir_lock(impl):
    """One active mutating operation per workdir; a concurrent run or
    resume gets a clear busy result instead of double-calling workers."""
    def wrapper(task, *args, **kwargs):
        workdir = Path(kwargs.get("workdir") or args[1]).resolve() \
            if len(args) > 1 or "workdir" in kwargs else None
        # run_pipeline(task, workers, workdir, ...); single/roundtable
        # (task, worker-or-participants, workdir, ...)
        workdir.mkdir(parents=True, exist_ok=True)
        lock_path = workdir / ".huddle.lock"
        handle = lock_path.open("a+")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            return {"task": task, "status": "busy", "calls": 0,
                    "agreed": False,
                    "busy": "another huddle operation is active in this workdir"}
        try:
            return impl(task, *args, **kwargs)
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
            handle.close()
    return wrapper


run_pipeline = _with_workdir_lock(_run_pipeline_impl)
run_single = _with_workdir_lock(_run_single_impl)
run_roundtable = _with_workdir_lock(_run_roundtable_impl)


def _run_chat_impl(message, participants, workdir, budget=None, inputs=None,
                   force_retry_unknown=False, allow_config_change=False,
                   context_turns=6, roster_name=None):
    """Free-form group chat with the same budget/record discipline.

    Each invocation is one human turn. @seat mentions call only those
    seats; @all/@전체 (or no mention) calls everyone once. Workers see
    only the most recent context_turns turns, never the whole history,
    so a long chat does not re-bill the full transcript every turn.
    The topic can change any turn; the human steers. Worker @mentions
    are recorded but do not auto-call, keeping spend under the cap.
    """
    import re as _re
    workdir = workdir.resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    state_path = workdir / "state.json"
    saved = (json.loads(state_path.read_text(encoding="utf-8"))
             if state_path.exists() else {})
    if saved.get("mode") != "chat":
        saved = {"run_id": uuid.uuid4().hex[:12], "task": message,
                 "status": "open", "calls": 0, "stages": {}, "attempt": None}
    saved["mode"] = "chat"
    workers = ({w.name: w for w in participants}
               if participants is not None else None)
    workers, budget, error = _bind_config(
        saved, workers, budget, allow_config_change, workdir, message)
    if error:
        return error
    if roster_name:
        saved["roster"] = roster_name
    mentions = _re.findall(r"@([\w\-]+)", message)
    everyone = {"all", "everyone", "전체", "모두"}
    unknown = [m for m in mentions if m not in workers and m not in everyone]
    result = {"task": message, "run_id": saved["run_id"], "rounds": 0,
              "agreed": False, "mode": "chat",
              "roster": saved.get("roster"),
              "participants": [{"seat": n, "worker": w.name,
                                "command": w.command}
                               for n, w in workers.items()],
              "max_calls": budget.max_calls}
    state = RunState(task=message, workdir=workdir,
                     calls=saved.get("calls", 0))
    if unknown:
        result["status"] = "error"
        result["worker_failed"] = (
            f"unknown mention(s): {', '.join('@' + u for u in unknown)}; "
            f"seats are {', '.join(workers)}")
        return _finish(saved, state, result)
    called = [m for m in mentions if m in workers]
    if not called or everyone.intersection(mentions):
        called = list(workers)
    turns = saved.setdefault("chat_turns", [])
    turns.append({"speaker": "human", "text": message})
    _save_state(workdir, saved, state)
    replies = []
    try:
        for seat in called:
            recent = turns[-context_turns:]
            history = "\n\n".join(
                f"{t['speaker']}: {t['text']}" for t in recent)
            brief = (
                f"# Group chat\nYou are {seat}. Participants: "
                f"{', '.join(workers)}.\n\n# Recent conversation\n{history}"
                "\n\nReply to the latest human message as yourself, "
                "concisely. The topic may have changed; follow the human."
            )
            label = f"chat-{len(turns)}-{seat}"
            output, done = _run_stage(
                saved, state, budget, label, workers[seat], brief,
                force_retry_unknown,
                shared_files=_input_files(workdir, inputs))
            turns.append({"speaker": seat, "text": output})
            replies.append({"seat": seat, "text": output})
            _save_state(workdir, saved, state)
        result["status"] = saved["status"] = "open"
    except BudgetExceeded as exc:
        result["budget_exceeded"] = str(exc)
        result["status"] = saved["status"] = "budget_exceeded"
    except WorkerFailed as exc:
        result["worker_failed"] = str(exc)
        result["status"] = saved["status"] = "worker_failed"
    result["replies"] = replies
    result["turns"] = turns
    (workdir / "chat.md").write_text(
        "# Chat\n\n" + "\n\n".join(
            f"**{t['speaker']}**: {t['text']}" for t in turns) + "\n",
        encoding="utf-8")
    return _finish(saved, state, result)


run_chat = _with_workdir_lock(_run_chat_impl)
