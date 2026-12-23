from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from .core import (Budget, Worker, run_chat, run_pipeline,
                   run_roundtable, run_single)
from .queue import add_task, claim_next, complete_task, default_queue_path, load_queue

# Command templates for common subscription CLIs. Adjust to your install.
# {brief} = brief file path, {output} = output file path.
DEFAULT_COMMANDS = {
    "codex": "codex exec --skip-git-repo-check < {brief}",
    "claude": "claude -p < {brief}",
    "agy": "agy -p \"$(cat {brief})\"",
    "mock": "cat {brief}",
}

# Binary name to look for when auto-detecting installed workers.
PRESET_BINARIES = {"codex": "codex", "claude": "claude", "agy": "agy"}


def detect_workers() -> dict[str, str | None]:
    """Return preset -> resolved binary path (or None if not installed)."""
    return {name: shutil.which(binary) for name, binary in PRESET_BINARIES.items()}


def load_config(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def summarize(result: dict, workdir: Path) -> str:
    lines = [
        f"calls: {result.get('calls', 0)}  "
        f"time: {result.get('seconds', 0)}s  "
        f"rounds: {result.get('rounds', 0)}",
    ]
    if result.get("agreed"):
        lines.append("result: reviewer agreed")
    elif result.get("status") == "completed":
        lines.append("result: completed")
    elif result.get("status") == "open":
        lines.append("result: chat open — send the next message to continue")
    elif result.get("status") == "waiting_input":
        lines.append(f"result: waiting for input — {result.get('needs_input', '')}")
    elif result.get("status") == "busy":
        lines.append("result: busy — another huddle operation is active in this workdir")
    elif result.get("stalled"):
        lines.append("result: stopped — same objections twice (no progress)")
    elif result.get("worker_failed"):
        lines.append(f"result: stopped — {result['worker_failed']}")
    elif result.get("budget_exceeded"):
        lines.append(f"result: stopped — {result['budget_exceeded']}")
    else:
        lines.append("result: finished without agreement")
    if result.get("rerun_from"):
        lines.append(
            f"reran from {result['rerun_from']}: "
            + "; ".join(result.get("changed_inputs", []))
        )
    lines.append(f"artifacts: {workdir}")
    return "\n".join(lines)


def queue_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="huddle queue")
    parser.add_argument("action", choices=["add", "list", "run"])
    parser.add_argument("task", nargs="?", help="task text for add")
    parser.add_argument("--queue", type=Path, default=default_queue_path())
    parser.add_argument("--research", default="mock")
    parser.add_argument("--implement", default="mock")
    parser.add_argument("--review", default="mock")
    parser.add_argument("--max-calls", type=int, default=12)
    parser.add_argument("--max-rounds", type=int, default=3)
    parser.add_argument("--workdir", type=Path, default=Path("runs"))
    args = parser.parse_args(argv)

    if args.action == "add":
        if not args.task:
            parser.error("add needs a task")
        add_task(args.queue, args.task)
        print(f"queued: {args.task}")
        return 0

    entries = load_queue(args.queue)
    if args.action == "list":
        for i, e in enumerate(entries):
            print(f"{i}: [{e.get('status', 'pending')}] {e['task']}")
        if not entries:
            print("queue is empty")
        return 0

    # run: claim tasks atomically so overlapping runners and
    # concurrent submissions cannot lose or duplicate work
    def make_worker(role: str, spec: str) -> Worker:
        return Worker(name=spec, role=role, command=DEFAULT_COMMANDS.get(spec, spec))

    workers = {
        "research": make_worker("research", args.research),
        "implement": make_worker("implement", args.implement),
        "review": make_worker("review", args.review),
    }
    budget = Budget(max_calls=args.max_calls, max_rounds=args.max_rounds)
    ran = failed = 0
    while True:
        entry = claim_next(args.queue)
        if entry is None:
            break
        workdir = (args.workdir / f"queue-{entry['id']}").resolve()
        result = run_pipeline(entry["task"], workers, workdir, budget)
        if result.get("agreed"):
            status = "done"
        elif result.get("worker_failed") or result.get("budget_exceeded"):
            status = "failed"
            failed += 1
        else:
            status = "finished"
            failed += 1
        complete_task(
            args.queue,
            entry["id"],
            entry["claim"],
            status,
            {
                "result": {
                    k: result.get(k)
                    for k in ("agreed", "calls", "seconds", "rounds")
                },
                "workdir": str(workdir),
            },
        )
        print(summarize(result, workdir))
        ran += 1
    if not ran:
        print("no pending tasks")
    return 1 if failed else 0

def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "decide":
        if len(argv) < 3:
            print('usage: huddle decide WORKDIR "adopted decision"')
            return 2
        workdir = Path(argv[1])
        decision_text = " ".join(argv[2:])
        state_path = workdir / "state.json"
        if not state_path.exists():
            print(f"error: no run state in {workdir}")
            return 2
        saved = json.loads(state_path.read_text(encoding="utf-8"))
        saved["operator_decision"] = decision_text
        state_path.write_text(json.dumps(saved, ensure_ascii=False, indent=2),
                              encoding="utf-8")
        for name in ("result.json", "transcript.json"):
            path = workdir / name
            if path.exists():
                data = json.loads(path.read_text(encoding="utf-8"))
                data["operator_decision"] = decision_text
                path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                                encoding="utf-8")
        brief = workdir / "decision.md"
        if brief.exists():
            text = brief.read_text(encoding="utf-8")
            marker = "\n# Operator decision\n"
            if marker in text:
                text = text[:text.index(marker)]
            brief.write_text(
                text.rstrip() + f"{marker}\n{decision_text}\n",
                encoding="utf-8")
        print(f"operator decision recorded for run {saved.get('run_id')}")
        return 0
    if argv and argv[0] == "resume":
        # huddle resume <workdir> [--research X ...] : task comes from state
        workdir = Path(argv[1])
        task = json.loads((workdir / "state.json").read_text(encoding="utf-8"))["task"]
        return main([task, "--workdir", str(workdir), *argv[2:]])
    if argv and argv[0] == "queue":
        return queue_main(argv[1:])
    if argv and argv[0] == "detect":
        found = detect_workers()
        for name, path in found.items():
            print(f"{name}: {path or 'not found'}")
        usable = [n for n, p in found.items() if p]
        if usable:
            print(f"\nready to use: {', '.join(usable)}")
            print(
                "example: huddle \"your task\" "
                f"--research {usable[0]} --implement {usable[0]} --review {usable[0]}"
            )
        else:
            print("\nno supported CLI found; install one or pass a command template")
        return 0

    parser = argparse.ArgumentParser(
        prog="huddle",
        description="Conductor for personal AI CLI workers. "
        "Code decides order, budget, and stopping; AIs only do their role. "
        "Run `huddle detect` to see installed workers.",
    )
    parser.add_argument("task", help="task description")
    parser.add_argument("--config", type=Path, help="JSON config with workers/budget")
    parser.add_argument("--workdir", type=Path, default=Path("runs/latest"))
    parser.add_argument("--worker", help="single-worker mode: one preset or command")
    parser.add_argument("--roundtable", help="peer roundtable: comma-separated presets/commands")
    parser.add_argument("--roster", help="named participant roster from config")
    parser.add_argument("--chat", nargs="?", const="", default=None,
                        help="free-form group chat; optional comma-separated "
                             "participants, or use --roster / saved chat")
    parser.add_argument("--context-turns", type=int, default=6,
                        help="chat: recent turns each worker sees")
    parser.add_argument("--dry-run", action="store_true",
                        help="show participants, rounds, and call limit without calling")
    parser.add_argument("--research", default="mock", help="worker preset or command")
    parser.add_argument("--implement", default="mock")
    parser.add_argument("--review", default="mock")
    parser.add_argument("--max-calls", type=int, default=12)
    parser.add_argument("--max-rounds", type=int, default=3)
    parser.add_argument("--input", type=Path, action="append", default=[],
                        help="input file to stage for the reviewer (repeatable)")
    parser.add_argument("--override-config", action="store_true",
                        help="allow resuming with different workers/budget than saved")
    parser.add_argument("--force-retry-unknown", action="store_true",
                        help="retry a stage whose previous attempt outcome is unknown")
    args = parser.parse_args(argv)

    def make_worker(role: str, spec: str) -> Worker:
        command = DEFAULT_COMMANDS.get(spec, spec)
        return Worker(name=spec, role=role, command=command)

    workers = {
        "research": make_worker("research", args.research),
        "implement": make_worker("implement", args.implement),
        "review": make_worker("review", args.review),
    }
    budget = Budget(max_calls=args.max_calls, max_rounds=args.max_rounds)

    if args.config:
        cfg = load_config(args.config)
        for role, spec in cfg.get("workers", {}).items():
            if isinstance(spec, str):
                workers[role] = make_worker(role, spec)
            else:
                workers[role] = Worker(role=role, **spec)
        budget = Budget(**{**budget.__dict__, **cfg.get("budget", {})})

    specified = any(
        flag in argv for flag in
        ("--research", "--implement", "--review", "--config",
         "--max-calls", "--max-rounds", "--worker", "--roundtable", "--roster")
    )
    state_path = args.workdir / "state.json"
    saved_mode = None
    if state_path.exists():
        saved_mode = json.loads(state_path.read_text(encoding="utf-8")).get("mode")
    common = dict(
        force_retry_unknown=args.force_retry_unknown, inputs=args.input,
        allow_config_change=args.override_config,
    )
    if args.dry_run and not args.roster:
        # Preview guarantee: zero worker calls, no run-state changes,
        # for every mode.
        if args.chat is not None:
            print("mode: chat")
            for raw in (args.chat or "").split(","):
                if raw.strip():
                    print(f"  {raw.strip()}: {make_worker(raw.strip(), raw.strip()).command}")
        elif args.worker:
            print(f"mode: single\n  worker: {make_worker('worker', args.worker).command}")
        elif args.roundtable:
            print("mode: roundtable")
            for raw in args.roundtable.split(","):
                if raw.strip():
                    print(f"  {raw.strip()}: {make_worker(raw.strip(), raw.strip()).command}")
            print("rounds: 2")
        elif state_path.exists():
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            print(f"mode: resume ({saved.get('mode')})")
            print(f"  run: {saved.get('run_id')}  status: {saved.get('status')}"
                  f"  calls so far: {saved.get('calls')}")
            for name, spec in (saved.get("config") or {}).get("workers", {}).items():
                print(f"  {name}: {spec.get('command')}")
        else:
            print("mode: pipeline")
            for role, worker in workers.items():
                print(f"  {role}: {worker.command}")
        print(f"max calls: {budget.max_calls}")
        return 0
    if args.worker or (not specified and saved_mode == "single"):
        worker = make_worker("worker", args.worker) if args.worker else None
        result = run_single(
            args.task, worker, args.workdir,
            budget if specified else None, **common,
        )
    elif args.roster:
        cfg_path = args.config or (Path.home() / ".huddle" / "config.json")
        rosters = {}
        if cfg_path.exists():
            rosters = load_config(cfg_path).get("rosters", {})
        roster = rosters.get(args.roster)
        if roster is None:
            print(f"error: roster '{args.roster}' not found in {cfg_path}")
            return 2
        seats = [entry.get("id") for entry in roster.get("participants", [])]
        if not seats or len(seats) != len(set(seats)) or None in seats:
            print(f"error: roster '{args.roster}' has duplicate or missing seat IDs: {seats}")
            return 2
        participants = []
        for entry in roster["participants"]:
            spec = entry.get("worker")
            if isinstance(spec, str):
                participant = make_worker(entry["id"], spec)
            else:
                participant = Worker(role=entry["id"], **spec)
            participant.name = entry["id"]
            participants.append(participant)
        rounds = int(roster.get("rounds", 2))
        roster_budget = Budget(
            max_calls=int(roster.get("max_calls", rounds * len(participants))),
            max_rounds=rounds,
        )
        if "--max-calls" in argv:
            roster_budget.max_calls = args.max_calls
        print(f"roster: {args.roster}")
        for participant in participants:
            print(f"  {participant.name}: {participant.command}")
        print(f"rounds: {rounds}  max calls: {roster_budget.max_calls}")
        if args.dry_run:
            return 0
        if args.chat is not None:
            result = run_chat(
                args.task, participants, args.workdir, roster_budget,
                context_turns=args.context_turns,
                roster_name=args.roster, **common,
            )
        else:
            result = run_roundtable(
                args.task, participants, args.workdir, roster_budget,
                rounds=rounds, roster_name=args.roster, **common,
            )
    elif args.chat is not None:
        participants = None
        if args.chat:
            seats = {}
            participants = []
            for raw in args.chat.split(","):
                spec = raw.strip()
                if not spec:
                    continue
                seats[spec] = seats.get(spec, 0) + 1
                seat = spec if seats[spec] == 1 else f"{spec}-{seats[spec]}"
                participant = make_worker(seat, spec)
                participant.name = seat
                participants.append(participant)
        budget_arg = budget if ("--max-calls" in argv or participants) else None
        result = run_chat(
            args.task, participants, args.workdir, budget_arg,
            context_turns=args.context_turns, **common,
        )
    elif args.roundtable or (not specified and saved_mode == "roundtable"):
        participants = None
        if args.roundtable:
            # Repeated presets get distinct seat IDs (mock, mock-2, ...)
            # so each seat keeps its own turn and artifacts.
            seats: dict[str, int] = {}
            participants = []
            for raw in args.roundtable.split(","):
                spec = raw.strip()
                if not spec:
                    continue
                seats[spec] = seats.get(spec, 0) + 1
                seat = spec if seats[spec] == 1 else f"{spec}-{seats[spec]}"
                participant = make_worker(seat, spec)
                participant.name = seat
                participants.append(participant)
        result = run_roundtable(
            args.task, participants, args.workdir,
            budget if specified else None, **common,
        )
    else:
        if not specified and state_path.exists():
            workers_arg, budget_arg = None, None
        else:
            workers_arg, budget_arg = workers, budget
        result = run_pipeline(args.task, workers_arg, args.workdir, budget_arg, **common)
    for reply in result.get("replies", []):
        print(f"{reply['seat']}: {reply['text']}")
    print(summarize(result, args.workdir))
    return 0 if result.get("agreed") or result.get("status") in (
        "completed", "open") else 1


if __name__ == "__main__":
    sys.exit(main())
