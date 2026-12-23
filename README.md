# huddle

A tiny conductor for personal AI CLI workers (Codex, Claude Code,
Antigravity CLI, ...). Built for one person with subscriptions, not for
teams with API budgets.

## Why

Putting several AIs in a chat room looks collaborative but wastes tokens:
every bot re-reads the whole transcript, they restate each other, and
nobody enforces a budget. This tool does the opposite:

- **The conductor is code.** Order, budget, and stop conditions are
  deterministic rules, not an AI's judgment.
- **Workers are subscription CLIs** invoked headlessly. No API keys,
  no extracted tokens — each worker runs under its own login and quota.
  Check each service's terms for headless/sub-agent invocation before use.
- **Briefs, not transcripts.** Each worker receives only what its role
  needs. The reviewer never sees the research; the implementer never
  sees the full history.
- **State is files.** Task, research, implementation report, reviews,
  and a run log live in a work directory you can inspect or commit.
- **Review means objections only.** The reviewer must answer `AGREE`
  in one line or list concrete problems. No summaries, no restating.
- **Stall detection.** Identical objections twice stop the loop instead
  of burning quota.

## Pipeline

```
research ──▶ implement ──▶ review ──AGREE──▶ done
                  ▲            │
                  └── objections (max rounds, budget-capped)
```

## Install

```bash
pip install .          # or: uvx --from . huddle detect
huddle detect   # see which AI CLIs you have
```

## Usage

```bash
huddle "your task" \
  --research agy --implement codex --review claude \
  --max-calls 12 --max-rounds 3 --workdir runs/my-task
```

Every run ends with a one-screen summary — calls, time, rounds,
outcome — and leaves all artifacts in the workdir. Identical briefs
are cached, so re-running never spends quota twice on the same call.
See `examples/` for ready-to-copy tasks and `docs/terms.md` for the
terms checklist before using a subscription CLI as a worker.

Command templates may use `{brief}` (brief file path) and `{output}`
(output file path). A worker may either print its answer to stdout or
write it to `{output}`.

Or use a JSON config — see `examples/config.example.json`.

## Pausing and resuming

A run can stop mid-way and continue later with the same run ID.
If the reviewer cannot judge without missing material, it answers
`NEEDS_INPUT: <what is needed>` and the run pauses instead of
bouncing the task back to the implementer:

```bash
huddle "compare the draft against the reference cases" \
  --research agy --implement codex --review claude \
  --workdir runs/compare
# result: waiting for input — cases.json   (exit code 1)
```

`result.json` in the workdir records `"status": "waiting_input"` and
the requested filename in `needs_input`, so shell scripts can tell a
pause from a failure. When the file arrives, attach it and resume —
the original workers and budget are reused automatically, completed
stages are not re-called, and the call budget keeps counting:

```bash
huddle resume runs/compare --input cases.json
# result: reviewer agreed
# reran from review-1: input attached: cases.json
```

Editing a saved artifact or `research.md` while paused also works:
on resume, huddle detects the change, keeps the completed work, and
re-runs only the stages that read the changed input.

## Rosters

Save a participant combination once, then open a roundtable by name.
Define rosters in `~/.huddle/config.json` (or pass `--config`):

```json
{
  "rosters": {
    "mixed-review": {
      "rounds": 2,
      "max_calls": 6,
      "participants": [
        {"id": "claude-seat", "worker": "claude"},
        {"id": "codex-seat", "worker": "codex"},
        {"id": "agy-seat", "worker": "agy"}
      ]
    }
  }
}
```

```bash
huddle "compare the two designs" --roster mixed-review --workdir runs/design
huddle "compare the two designs" --roster mixed-review --dry-run  # preview only
```

Seat IDs are unique per roster; the same model can hold two seats and
keeps separate turns, artifacts, and cache. The run stores its actual
participants and call limit, so editing or deleting the roster later
does not change a paused run — `huddle resume runs/design` continues
with the saved configuration. `result.json` records the roster name,
participants with seat IDs, run ID, and status for other tools to link
against. Direct `--roundtable agy,codex,claude` still works.

`decision.md` shows final positions first, then every completed round
with each seat's full turn and a link to its file under `turns/`, so
intermediate objections and why positions changed stay readable.
`transcript.json` lists run ID, roster, participants, and every turn's
round, seat, and path for other tools. Record the adopted decision
separately with `huddle decide runs/design "adopt option A"`; it lands
in `decision.md`, `result.json`, and `transcript.json`.

## Free-form chat

Not every conversation is a procedure or a fixed agenda. Chat mode is
a group conversation you steer turn by turn — change the topic any
time, call one seat with `@seat`, or everyone with `@all` / `@전체`
(no mention also calls everyone once):

```bash
huddle "hey @claude-seat, what do you think of this name?" --chat --roster mixed-review --workdir runs/chat1
huddle "forget that — lunch ideas? @전체" --chat --workdir runs/chat1
```

Direct participants work too: `--chat agy,codex,claude`. The budget
cap covers the whole session, each worker sees only the most recent
turns (`--context-turns`, default 6) instead of re-reading the full
history, unknown mentions fail with zero calls, and the transcript
lands in `chat.md` with replies in `result.json`. Worker @mentions
are recorded but do not auto-call anyone, so spend stays capped.

## Tests

```bash
python3 -m pytest tests/
```

## Status

v0.1 prototype. Known gaps: no parallel workers yet, no per-worker
quota awareness, briefs are plain text (no schema), and worker output
quality is trusted as-is. Feedback from real use drives the roadmap.
Issues and pull requests welcome.
