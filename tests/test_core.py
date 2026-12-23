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


def test_revision_round_seeded_with_previous_artifacts(tmp_path):
    # Round 2 must start from round 1's outputs (private copy, relative
    # paths preserved), revise only what review asked for, and leave
    # both the companion file and round 1's artifacts untouched.
    workers = {
        "research": script_worker("research", "findings"),
        "implement": Worker(
            name="maker", role="implement",
            command=(
                "if [ -f report.txt ]; then printf revised > report.txt; "
                "printf 'revised the draft'; "
                "else printf draft > report.txt; printf keep > companion.txt; "
                "printf 'wrote the draft'; fi"
            ),
        ),
        "review": Worker(
            name="checker", role="review",
            command=(
                "grep -qx revised shared/report.txt && "
                "grep -qx keep shared/companion.txt && printf AGREE "
                "|| printf 'problem: report needs revision'"
            ),
        ),
    }
    workdir = tmp_path / "run"
    result = run_pipeline("task", workers, workdir)
    assert result["agreed"] is True
    assert result["rounds"] == 2
    assert (workdir / "roles" / "implement-1" / "report.txt").read_text() == "draft"
    assert (workdir / "roles" / "implement-2" / "report.txt").read_text() == "revised"
    assert (workdir / "roles" / "implement-2" / "companion.txt").read_text() == "keep"


def test_deletion_propagates_in_reused_workdir(tmp_path):
    # Run 1 keeps obsolete.txt in round 2; run 2 (same workdir) deletes
    # it. The persisted round-2 snapshot and shared_to_review must not
    # resurrect it, while round 1 keeps it.
    def workers(round2_cmd):
        return {
            "research": script_worker("research", "findings"),
            "implement": Worker(
                name="maker", role="implement",
                command=(
                    "if grep -q objections {brief}; then " + round2_cmd +
                    "; else printf draft > draft.txt; printf old > obsolete.txt; "
                    "printf 'round one'; fi"
                ),
            ),
            "review": Worker(
                name="checker", role="review",
                command=(
                    "if test -e shared/obsolete.txt; then "
                    "printf 'problem: obsolete present'; else printf AGREE; fi"
                ),
            ),
        }

    workdir = tmp_path / "run"
    first = run_pipeline(
        "task", workers("printf draft2 > draft.txt; printf 'round two'"),
        workdir, Budget(max_rounds=2),
    )
    assert (workdir / "roles" / "implement-2" / "obsolete.txt").exists()

    second = run_pipeline(
        "task",
        workers("printf draft2 > draft.txt; rm obsolete.txt; printf 'round two'"),
        workdir, Budget(max_rounds=2),
    )
    assert second["agreed"] is True
    assert not (workdir / "roles" / "implement-2" / "obsolete.txt").exists()
    assert (workdir / "roles" / "implement-1" / "obsolete.txt").exists()
    paths = {e["path"] for e in second["shared_to_review"]}
    assert "obsolete.txt" not in paths


def test_resume_after_implement_saved(tmp_path):
    # Acceptance: stop after implement is saved, resume in a new
    # process, research+implement are not re-called, review runs once.
    workdir = tmp_path / "run"
    workers = {
        "research": script_worker("research", "findings"),
        "implement": script_worker("implement", "done"),
        "review": script_worker("review", "AGREE"),
    }
    first = run_pipeline("task", workers, workdir, Budget(max_calls=2))
    assert "budget_exceeded" in first
    assert first["calls"] == 2

    boom = Worker(name="boom", role="x", command="false", retries=0)
    resumed_workers = {
        "research": boom, "implement": boom,
        "review": script_worker("review", "AGREE"),
    }
    second = run_pipeline("task", resumed_workers, workdir, Budget(max_calls=12), allow_config_change=True)
    assert second["agreed"] is True
    assert second["run_id"] == first["run_id"]
    assert second["calls"] == 3  # budget kept counting; only review called


def test_unknown_attempt_stops_for_operator(tmp_path):
    import json as _json
    workdir = tmp_path / "run"
    workers = {
        "research": script_worker("research", "findings"),
        "implement": script_worker("implement", "done"),
        "review": script_worker("review", "AGREE"),
    }
    run_pipeline("task", workers, workdir, Budget(max_calls=2))
    state = _json.loads((workdir / "state.json").read_text())
    state["attempt"] = "review-1"  # process died mid-call
    (workdir / "state.json").write_text(_json.dumps(state))
    result = run_pipeline("task", workers, workdir)
    assert "unknown attempt" in result["worker_failed"]
    assert result["calls"] == 2  # no blind re-call
    forced = run_pipeline("task", workers, workdir, Budget(max_calls=12), force_retry_unknown=True, allow_config_change=True)
    assert forced["agreed"] is True


def test_needs_input_waits_then_resumes(tmp_path):
    workdir = tmp_path / "run"
    workers = {
        "research": script_worker("research", "findings"),
        "implement": script_worker("implement", "done"),
        "review": script_worker("review", "NEEDS_INPUT: original CSV missing"),
    }
    first = run_pipeline("task", workers, workdir)
    assert first["status"] == "waiting_input"
    assert first["needs_input"] == "original CSV missing"
    workers["review"] = script_worker("review", "AGREE")
    second = run_pipeline("task", workers, workdir, allow_config_change=True)
    assert second["agreed"] is True
    assert second["calls"] == 4  # only the review re-ran


def test_needs_input_resume_with_input_file_same_command(tmp_path):
    # Same reviewer command throughout: pause -> attach input ->
    # exactly one more review call -> AGREE, same run ID.
    workdir = tmp_path / "run"
    workers = {
        "research": script_worker("research", "findings"),
        "implement": script_worker("implement", "done"),
        "review": Worker(
            name="checker", role="review",
            command=(
                "test -e shared/inputs/source.csv && printf AGREE "
                "|| printf 'NEEDS_INPUT: source.csv'"
            ),
        ),
    }
    first = run_pipeline("task", workers, workdir)
    assert first["status"] == "waiting_input"
    assert first["calls"] == 3

    source = tmp_path / "source.csv"
    source.write_text("a,b\n1,2\n")
    second = run_pipeline("task", workers, workdir, inputs=[source])
    assert second["agreed"] is True
    assert second["run_id"] == first["run_id"]
    assert second["calls"] == 4


def test_same_named_attachment_and_artifact_both_arrive(tmp_path):
    import hashlib
    workdir = tmp_path / "run"
    workers = {
        "research": script_worker("research", "findings"),
        "implement": Worker(
            name="maker", role="implement",
            command="printf generated > report.txt; printf done",
        ),
        "review": Worker(
            name="checker", role="review",
            command=(
                "grep -qx generated shared/report.txt && "
                "grep -qx reference shared/inputs/report.txt && printf AGREE "
                "|| printf 'problem: collision'"
            ),
        ),
    }
    reference = tmp_path / "report.txt"
    reference.write_text("reference")
    result = run_pipeline("task", workers, workdir, inputs=[reference])
    assert result["agreed"] is True
    manifest = {e["path"]: e["sha256"] for e in result["shared_to_review"]}
    assert manifest["report.txt"] == hashlib.sha256(b"generated").hexdigest()
    assert manifest["inputs/report.txt"] == hashlib.sha256(b"reference").hexdigest()


def test_resume_reference_file_reruns_review_only(tmp_path):
    workdir = tmp_path / "run"
    workers = {
        "research": script_worker("research", "findings"),
        "implement": script_worker("implement", "done"),
        "review": Worker(
            name="checker", role="review",
            command=(
                "test -e shared/inputs/ref.txt && printf AGREE "
                "|| printf 'NEEDS_INPUT: ref.txt'"
            ),
        ),
    }
    first = run_pipeline("task", workers, workdir)
    assert first["status"] == "waiting_input"
    boom = Worker(name="boom", role="x", command="false", retries=0)
    workers["research"] = boom
    workers["implement"] = boom
    ref = tmp_path / "ref.txt"; ref.write_text("reference")
    second = run_pipeline("task", workers, workdir, inputs=[ref])
    assert second["agreed"] is True
    assert second["calls"] == first["calls"] + 1


def test_resume_artifact_change_invalidates_review(tmp_path):
    # Incomplete run, implement artifact edited while paused: review
    # must judge the new version, not replay the old verdict.
    workdir = tmp_path / "run"
    workers = {
        "research": script_worker("research", "findings"),
        "implement": Worker(
            name="maker", role="implement",
            command="printf v1 > draft.txt; printf done",
        ),
        "review": Worker(
            name="checker", role="review",
            command=(
                "grep -qx v2 shared/draft.txt && printf AGREE "
                "|| printf 'NEEDS_INPUT: v2 draft'"
            ),
        ),
    }
    first = run_pipeline("task", workers, workdir)
    assert first["status"] == "waiting_input"
    (workdir / "roles" / "implement-1" / "draft.txt").write_text("v2")
    boom = Worker(name="boom", role="x", command="false", retries=0)
    workers["research"] = boom
    workers["implement"] = boom
    second = run_pipeline("task", workers, workdir)
    assert second["agreed"] is True
    assert second["rerun_from"] == "review-1"
    assert second["calls"] == first["calls"] + 1


def test_duplicate_staged_path_fails_clearly(tmp_path):
    workers = {
        "research": script_worker("research", "findings"),
        "implement": Worker(
            name="maker", role="implement",
            command="mkdir -p inputs; printf gen > inputs/report.txt; printf done",
        ),
        "review": script_worker("review", "AGREE"),
    }
    attachment = tmp_path / "report.txt"
    attachment.write_text("reference")
    result = run_pipeline("task", workers, tmp_path / "run", inputs=[attachment])
    assert result["agreed"] is False
    assert "staged path conflict" in result["worker_failed"]
    assert "shared/inputs/report.txt" in result["worker_failed"]


def test_input_resume_reports_rerun_from(tmp_path):
    workdir = tmp_path / "run"
    workers = {
        "research": script_worker("research", "findings"),
        "implement": script_worker("implement", "done"),
        "review": Worker(
            name="checker", role="review",
            command=(
                "test -e shared/inputs/ref.txt && printf AGREE "
                "|| printf 'NEEDS_INPUT: ref.txt'"
            ),
        ),
    }
    run_pipeline("task", workers, workdir)
    ref = tmp_path / "ref.txt"; ref.write_text("reference")
    second = run_pipeline("task", workers, workdir, inputs=[ref])
    assert second["agreed"] is True
    assert second["rerun_from"] == "review-1"
    assert second["changed_inputs"] == ["input attached: ref.txt"]


def test_resume_reuses_saved_config_and_budget(tmp_path):
    workdir = tmp_path / "run"
    workers = {
        "research": script_worker("research", "findings"),
        "implement": script_worker("implement", "done"),
        "review": Worker(
            name="checker", role="review",
            command=(
                "test -e shared/inputs/ref.txt && printf AGREE "
                "|| printf 'NEEDS_INPUT: ref.txt'"
            ),
        ),
    }
    first = run_pipeline("task", workers, workdir, Budget(max_calls=4, max_rounds=1))
    assert first["status"] == "waiting_input"
    assert first["calls"] == 3
    ref = tmp_path / "ref.txt"; ref.write_text("reference")
    # Resume with no workers/budget supplied: saved ones are reused.
    second = run_pipeline("task", None, workdir, None, inputs=[ref])
    assert second["agreed"] is True
    assert second["calls"] == 4


def test_resume_rejects_silent_config_change(tmp_path):
    workdir = tmp_path / "run"
    workers = {
        "research": script_worker("research", "findings"),
        "implement": script_worker("implement", "done"),
        "review": script_worker("review", "NEEDS_INPUT: ref.txt"),
    }
    run_pipeline("task", workers, workdir, Budget(max_calls=4, max_rounds=1))
    other = dict(workers)
    other["review"] = script_worker("review", "AGREE")
    rejected = run_pipeline("task", other, workdir, Budget(max_calls=12))
    assert rejected["status"] == "config_changed"
    assert rejected["calls"] == 3  # stopped before any worker call
    forced = run_pipeline(
        "task", other, workdir, Budget(max_calls=12), allow_config_change=True
    )
    assert forced["agreed"] is True


def test_single_worker_pause_and_resume(tmp_path):
    from huddle.core import run_single
    workdir = tmp_path / "run"
    worker = Worker(
        name="solo", role="worker",
        command=(
            "test -e shared/inputs/ref.txt && printf 'checklist done' "
            "|| printf 'NEEDS_INPUT: ref.txt'"
        ),
    )
    first = run_single("draft a checklist", worker, workdir, Budget(max_calls=4))
    assert first["status"] == "waiting_input"
    assert first["calls"] == 1
    ref = tmp_path / "ref.txt"; ref.write_text("reference")
    second = run_single("draft a checklist", None, workdir, None, inputs=[ref])
    assert second["status"] == "completed"
    assert second["run_id"] == first["run_id"]
    assert second["calls"] == 2


def test_roundtable_two_rounds_six_calls(tmp_path):
    from huddle.core import run_roundtable
    def participant(name, position, response):
        return Worker(
            name=name, role=name,
            command=(
                f"grep -q Positions {{brief}} && printf '{response}' "
                f"|| printf '{position}'"
            ),
        )
    participants = [
        participant("alpha", "alpha proposal", "alpha changed position"),
        participant("beta", "beta proposal", "beta keeps objection"),
        participant("gamma", "gamma proposal", "gamma agrees with alpha"),
    ]
    result = run_roundtable("pick an approach", participants, tmp_path / "run")
    assert result["status"] == "completed"
    assert result["calls"] == 6
    assert result["rounds"] == 2
    decision = (tmp_path / "run" / "decision.md").read_text()
    assert "alpha changed position" in decision
    assert "beta keeps objection" in decision
    # Every round-two brief carried the same frozen positions.
    for name in ("alpha", "beta", "gamma"):
        brief = (tmp_path / "run" / "roles" / f"round2-{name}" / "brief.md").read_text()
        for proposal in ("alpha proposal", "beta proposal", "gamma proposal"):
            assert proposal in brief


def test_roundtable_duplicate_names_get_distinct_seats(tmp_path):
    from huddle.core import run_roundtable
    participants = [
        Worker(name=f"mock{'' if i == 0 else f'-{i + 1}'}", role="mock",
               command="cat {brief}")
        for i in range(3)
    ]
    result = run_roundtable("pick", participants, tmp_path / "run")
    assert result["calls"] == 6


def test_roster_cli_and_resume_keeps_saved_participants(tmp_path):
    import json as _json
    from huddle.cli import main
    config = tmp_path / "config.json"
    config.write_text(_json.dumps({"rosters": {"mixed-review": {
        "rounds": 2, "max_calls": 7,
        "participants": [
            {"id": "a", "worker": "test -e shared/inputs/ref.txt && printf A2 || printf 'NEEDS_INPUT: ref.txt'"},
            {"id": "b", "worker": "printf B"},
            {"id": "c", "worker": "printf B"},
        ],
    }}}))
    workdir = tmp_path / "run"
    assert main(["discuss", "--roster", "mixed-review", "--config", str(config),
                 "--workdir", str(workdir), "--dry-run"]) == 0
    assert not (workdir / "result.json").exists()
    assert main(["discuss", "--roster", "mixed-review", "--config", str(config),
                 "--workdir", str(workdir)]) == 1  # waiting_input
    # Roster definition changes while paused; resume must keep the
    # saved participants and remaining budget.
    config.write_text(_json.dumps({"rosters": {}}))
    ref = tmp_path / "ref.txt"; ref.write_text("reference")
    assert main(["resume", str(workdir), "--input", str(ref)]) == 0
    result = _json.loads((workdir / "result.json").read_text())
    assert result["roster"] == "mixed-review"
    assert [p["seat"] for p in result["participants"]] == ["a", "b", "c"]
    assert result["status"] == "completed"
    # Same model in two seats: separate artifacts.
    assert (workdir / "roles" / "round1-b").exists()
    assert (workdir / "roles" / "round1-c").exists()


def test_roster_validation_calls_nothing(tmp_path):
    import json as _json
    from huddle.cli import main
    config = tmp_path / "config.json"
    config.write_text(_json.dumps({"rosters": {"dup": {"participants": [
        {"id": "a", "worker": "printf A"}, {"id": "a", "worker": "printf B"},
    ]}}}))
    assert main(["x", "--roster", "dup", "--config", str(config),
                 "--workdir", str(tmp_path / "r1")]) == 2
    assert main(["x", "--roster", "missing", "--config", str(config),
                 "--workdir", str(tmp_path / "r2")]) == 2
    assert not (tmp_path / "r1" / "result.json").exists()
    assert not (tmp_path / "r2" / "result.json").exists()


def test_roster_round_count_preserved_on_resume(tmp_path):
    import json as _json
    from huddle.cli import main
    config = tmp_path / "config.json"
    config.write_text(_json.dumps({"rosters": {"trio": {
        "rounds": 3, "max_calls": 10,
        "participants": [
            {"id": "a", "worker": "test -e shared/inputs/ref.txt && printf A || printf 'NEEDS_INPUT: ref.txt'"},
            {"id": "b", "worker": "printf B-$(md5sum {brief} | cut -c1-6)"},
            {"id": "c", "worker": "printf C-$(md5sum {brief} | cut -c1-6)"},
        ],
    }}}))
    workdir = tmp_path / "run"
    assert main(["discuss", "--roster", "trio", "--config", str(config),
                 "--workdir", str(workdir)]) == 1
    config.write_text(_json.dumps({"rosters": {}}))
    ref = tmp_path / "ref.txt"; ref.write_text("reference")
    assert main(["resume", str(workdir), "--input", str(ref)]) == 0
    result = _json.loads((workdir / "result.json").read_text())
    assert result["rounds"] == 3
    assert result["calls"] == 10
    assert (workdir / "roles" / "round3-a").exists()


def test_decision_brief_keeps_intermediate_rounds(tmp_path):
    import json as _json
    from huddle.cli import main
    # Fixture: round 2 (brief contains Positions) raises a unique
    # objection; round 3 (brief contains that objection) moves on.
    script = (
        "if grep -q 'unclear criteria objection' {brief}; then printf 'final view'; "
        "elif grep -q '# Positions' {brief}; then printf 'unclear criteria objection'; "
        "else printf 'initial view'; fi"
    )
    config = tmp_path / "config.json"
    config.write_text(_json.dumps({"rosters": {"trio": {
        "rounds": 3, "max_calls": 9,
        "participants": [{"id": s, "worker": script} for s in "abc"],
    }}}))
    workdir = tmp_path / "run"
    assert main(["discuss", "--roster", "trio", "--config", str(config),
                 "--workdir", str(workdir)]) == 0
    result = _json.loads((workdir / "result.json").read_text())
    assert result["calls"] == 9
    brief = (workdir / "decision.md").read_text()
    assert "unclear criteria objection" in brief
    assert "# Round 2" in brief and "# Final positions" in brief
    transcript = _json.loads((workdir / "transcript.json").read_text())
    assert transcript["run_id"] == result["run_id"]
    assert len(transcript["turns"]) == 9
    assert {(t["round"], t["seat"]) for t in transcript["turns"]} == {
        (r, s) for r in (1, 2, 3) for s in "abc"}
    for turn in transcript["turns"]:
        assert (workdir / turn["path"]).exists()
    assert main(["decide", str(workdir), "adopt option A"]) == 0
    assert _json.loads((workdir / "result.json").read_text())["operator_decision"] == "adopt option A"
    assert "adopt option A" in (workdir / "decision.md").read_text()


def test_dry_run_calls_nothing_any_mode(tmp_path):
    from huddle.cli import main
    log = tmp_path / "calls.log"
    fixture = f"echo called >> {log}; printf ok"
    for argv in (
        ["t", "--worker", fixture],
        ["t", "--roundtable", f"{fixture},{fixture}"],
        ["t", "--research", fixture, "--implement", fixture, "--review", fixture],
    ):
        workdir = tmp_path / f"run{len(list(tmp_path.iterdir()))}"
        assert main([*argv, "--workdir", str(workdir), "--dry-run"]) == 0
        assert not (workdir / "state.json").exists()
    assert not log.exists()


def test_concurrent_resume_is_busy(tmp_path):
    import fcntl
    from huddle.cli import main
    workdir = tmp_path / "run"
    assert main(["t", "--worker", "printf 'NEEDS_INPUT: x'",
                 "--workdir", str(workdir)]) == 1
    # Hold the workdir lock as a concurrent operation would.
    handle = (workdir / ".huddle.lock").open("a+")
    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        assert main(["resume", str(workdir)]) == 1
    finally:
        fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()
    import json as _json
    result = _json.loads((workdir / "result.json").read_text())
    assert result["calls"] == 1  # busy attempt made no call


def test_chat_mentions_topic_change_and_budget(tmp_path):
    import json as _json
    from huddle.cli import main
    config = tmp_path / "config.json"
    config.write_text(_json.dumps({"rosters": {"crew": {
        "max_calls": 4,
        "participants": [
            {"id": "a", "worker": "printf A"},
            {"id": "b", "worker": "printf B"},
        ],
    }}}))
    workdir = tmp_path / "chat"
    # Mention calls only that seat.
    assert main(["hi @a", "--chat", "--roster", "crew",
                 "--config", str(config), "--workdir", str(workdir)]) == 0
    result = _json.loads((workdir / "result.json").read_text())
    assert result["calls"] == 1
    assert [r["seat"] for r in result["replies"]] == ["a"]
    # Topic change + @all calls everyone, saved participants reused.
    assert main(["new topic, lunch? @all", "--chat",
                 "--workdir", str(workdir)]) == 0
    result = _json.loads((workdir / "result.json").read_text())
    assert result["calls"] == 3
    assert [r["seat"] for r in result["replies"]] == ["a", "b"]
    # Unknown mention: zero calls.
    assert main(["@nobody hi", "--chat", "--workdir", str(workdir)]) == 1
    result = _json.loads((workdir / "result.json").read_text())
    assert result["calls"] == 3
    # Budget cap enforced across the session.
    assert main(["again @all", "--chat", "--workdir", str(workdir)]) == 1
    result = _json.loads((workdir / "result.json").read_text())
    assert result["status"] == "budget_exceeded"
    assert result["calls"] == 4
    assert "new topic" in (workdir / "chat.md").read_text()
