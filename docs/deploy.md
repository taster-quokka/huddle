# Where huddle runs

huddle is not a server. It runs when there is work and exits when the
work is done. Pick the tier that matches what you already have.

## Tier 1 — your own computer (default)

Install huddle where your AI CLIs are already logged in and run tasks
directly. No server, no extra cost, nothing to maintain.

```bash
huddle "your task" --research agy --implement codex --review claude
```

## Tier 2 — an always-on machine you own

A home server, a mini PC, or an old laptop that stays on. This is the
tier for scheduled or long-running work. Put tasks in the queue from
anywhere; the machine picks them up.

```bash
huddle queue add "your task"
huddle queue run --research agy --implement codex --review claude
```

Run `queue run` from cron/systemd, or leave it in a loop with your
own scheduler. The queue is a plain file (`~/.huddle/queue.jsonl` by
default, override with `--queue`), so you can sync it with git, a
cloud drive, or any file sync you already use, and add tasks from
your phone by appending a line.

## Tier 3 — a personal-agent computer

Services that give you an always-on personal computer with an AI
agent on it can host huddle the same way as Tier 2, with scheduling
and notifications handled by the service. Requirements:

- Install huddle and the worker CLIs inside that computer.
- Log in to each worker CLI yourself, through its official flow.
- Check each service's terms for headless invocation (docs/terms.md).

Your subscription logins then live in that service's computer. Weigh
that against the convenience; it is an option, not the default.

## Tier 4 — cloud VM / API fallback

A small cloud VM works like Tier 2. Using provider APIs instead of
subscription CLIs also works (pass any command template), but it
gives up huddle's main advantage — running on quotas you already
pay for — so treat it as a fallback.

## Choosing

| Situation | Tier |
|---|---|
| Computer usually on, tasks are interactive | 1 |
| You have a machine that stays on | 2 |
| Computer off, but you use a personal-agent service | 3 |
| Nothing stays on and you cannot wait | 4, or queue + Tier 1 |
