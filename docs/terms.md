# Using subscription CLIs as workers — terms notes

This tool invokes AI CLIs you already installed and logged into, in
their headless modes, under your own account and quota. It never
extracts, copies, or reuses login tokens, and it never routes one
service's entitlement through another program's API.

Before using a worker preset, check that service's current terms for:

- headless / non-interactive invocation (`-p`, `exec`, etc.)
- being called by another program as a tool or sub-agent
- automated use under a personal subscription

Terms change. What was permitted when this note was written may not
stay permitted. If a service prohibits automated invocation, do not
use it as a worker — use its API with an API key instead, or pick a
different worker.

General rules that keep you on the safe side with every service:

1. Use the official, unmodified CLI.
2. Log in yourself, through the official flow.
3. Never share, pool, or resell your personal entitlement.
4. Respect rate limits; this tool's budgets help, but your quota is
   still yours to watch.
