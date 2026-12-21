"""A small orchestrator for personal AI CLI workers.

Design principles:
- The conductor is deterministic code, not an AI.
- Workers are subscription CLIs invoked headlessly; no API keys, no tokens.
- Shared state lives in files; workers receive briefs, not full transcripts.
- Budgets and stop conditions are enforced by code.
"""

__version__ = "0.1.0"
