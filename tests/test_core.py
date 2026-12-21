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
    review_brief = (tmp_path / "run" / "roles" / "review-1" / "brief.md").read_text()
    assert "SECRET-RESEARCH" not in review_brief


def test_agreement_not_reached_is_not_agree(tmp_path):
    workers = {
        "research": script_worker("research", "findings"),
        "implement": script_worker("implement", "done"),
        "review": script_worker("review", "AGREEMENT NOT REACHED"),
    }
    result = run_pipeline("task", workers, tmp_path / "run", Budget(max_rounds=1))
    assert result["agreed"] is False


def test_empty_output_fails(tmp_path):
    workers = {
        "research": Worker(name="empty", role="research", command="true", retries=0),
        "implement": script_worker("implement", "done"),
        "review": script_worker("review", "AGREE"),
    }
    result = run_pipeline("task", workers, tmp_path / "run")
    assert "worker_failed" in result
    assert "empty-output" in result["worker_failed"]


def test_reviewer_cannot_read_research_file(tmp_path):
    workers = {
        "research": script_worker("research", "SECRET-RESEARCH"),
        "implement": script_worker("implement", "done"),
        "review": Worker(
            name="peek", role="review",
            command="cat ../../research.md 2>/dev/null || printf AGREE",
        ),
    }
    result = run_pipeline("task", workers, tmp_path / "run")
    review = (tmp_path / "run" / "review-1.md").read_text()
    assert "SECRET-RESEARCH" not in review
    assert result["agreed"] is True


def test_cache_invalidated_when_artifact_deleted(tmp_path):
    workers = {
        "research": script_worker("research", "findings"),
        "implement": Worker(
            name="maker", role="implement",
            command="printf made > artifact.txt; printf done",
        ),
        "review": script_worker("review", "AGREE"),
    }
    workdir = tmp_path / "run"
    first = run_pipeline("task", workers, workdir)
    assert first["calls"] == 3
    artifact = workdir / "roles" / "implement-1" / "artifact.txt"
    assert artifact.exists()
    artifact.unlink()
    second = run_pipeline("task", workers, workdir)
    assert second["calls"] >= 1  # implement reran instead of cache replay
    assert artifact.exists()


def test_review_cache_invalidated_when_shared_file_changes(tmp_path):
    # Same implementation report, different artifact content: the
    # reviewer's cached AGREE about the old content must not replay.
    state = tmp_path / "content.txt"
    state.write_text("valid")
    workers = {
        "research": script_worker("research", "findings"),
        "implement": Worker(
            name="maker", role="implement",
            command=f"cp {state} sample.txt; printf 'Report generated'",
        ),
        "review": Worker(
            name="checker", role="review",
            command="grep -qx valid shared/sample.txt && printf AGREE || printf 'problem: bad content'",
        ),
    }
    workdir = tmp_path / "run"
    first = run_pipeline("task", workers, workdir, Budget(max_rounds=1))
    assert first["agreed"] is True
    workers["implement"] = Worker(
        name="maker", role="implement",
        command="printf changed > sample.txt; printf 'Report generated'",
    )
    second = run_pipeline("task", workers, workdir, Budget(max_rounds=1))
    assert second["agreed"] is False


def test_shared_artifacts_preserve_relative_paths(tmp_path):
    workers = {
        "research": script_worker("research", "findings"),
        "implement": Worker(
            name="maker", role="implement",
            command=(
                "mkdir -p inputs outputs; printf before > inputs/report.txt; "
                "printf after > outputs/report.txt; printf done"
            ),
        ),
        "review": Worker(
            name="checker", role="review",
            command=(
                "grep -qx before shared/inputs/report.txt && "
                "grep -qx after shared/outputs/report.txt && printf AGREE "
                "|| printf 'problem: pair missing'"
            ),
        ),
    }
    result = run_pipeline("task", workers, tmp_path / "run")
    assert result["agreed"] is True
    paths = {entry["path"] for entry in result["shared_to_review"]}
    assert paths == {"inputs/report.txt", "outputs/report.txt"}
