# Examples

First check what you have installed:

```bash
huddle detect
```

## 1. Code review with a second opinion

```bash
huddle "Review the changes in this repo for bugs and missing tests. Do not edit files; report findings." \
  --research codex --implement claude --review agy \
  --workdir runs/review-1
```

## 2. Research report

```bash
huddle "Compare three ways to cache API responses in a small Python service. Recommend one with evidence." \
  --research agy --implement claude --review codex \
  --max-rounds 2 --workdir runs/cache-report
```

## 3. Bug fix loop

```bash
huddle "Fix the failing test in tests/test_parser.py. Run the test suite to verify." \
  --research claude --implement codex --review claude \
  --max-calls 9 --workdir runs/bugfix-1
```

Each run leaves `task.md`, `research.md`, `implementation.md`,
`review-*.md`, `run-log.json`, and `result.json` in the workdir, and
prints a one-screen summary: calls, time, rounds, outcome.

## Config file

```bash
huddle "your task" --config examples/config.example.json
```
