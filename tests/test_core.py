import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from huddle.core import Budget, Worker, run_pipeline


def script_worker(role: str, output: str) -> Worker:
    # A fake worker: ignores the brief, prints a fixed answer.
    return Worker(name=f"fake-{role}", role=role, command=f"printf %s '{output}'")


def test_agree_first_round(tmp_path):
    workers = {
        "research": script_worker("research", "findings"),
        "implement": script_worker("implement", "done"),
        "review": script_worker("review", "AGREE"),
    }
    result = run_pipeline("task", workers, tmp_path / "run")
    assert result["agreed"] is True
    assert result["rounds"] == 1
    assert result["calls"] == 3


def test_stall_stops_loop(tmp_path):
    workers = {
        "research": script_worker("research", "findings"),
        "implement": script_worker("implement", "done"),
        "review": script_worker("review", "problem: missing test"),
    }
    result = run_pipeline("task", workers, tmp_path / "run", Budget(max_rounds=5))
    assert result["agreed"] is False
    assert result["stalled"] is True
    assert result["rounds"] == 2


def test_budget_enforced(tmp_path):
    workers = {
        "research": script_worker("research", "findings"),
        "implement": script_worker("implement", "done"),
        "review": script_worker("review", "AGREE"),
    }
    result = run_pipeline("task", workers, tmp_path / "run", Budget(max_calls=1))
    assert "budget_exceeded" in result
    assert result["calls"] == 1


def test_brief_is_role_scoped(tmp_path):
    # The reviewer must not receive the research text: briefs, not transcripts.
    workers = {
        "research": script_worker("research", "SECRET-RESEARCH"),
        "implement": script_worker("implement", "done"),
        "review": script_worker("review", "AGREE"),
    }
    run_pipeline("task", workers, tmp_path / "run")
    review_brief = (tmp_path / "run" / "brief-review-1.md").read_text()
    assert "SECRET-RESEARCH" not in review_brief
