"""What a run says about itself afterwards: which log folders belong to it, and which commits it tested."""

from __future__ import annotations

import json
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from agent.suites import Suite
from family_librarian_lab import commands

@pytest.mark.parametrize("replacements", [0, 2])
def test_the_run_summary_names_both_commits_and_any_replaced_cwa(monkeypatch, tmp_path, capsys, replacements) -> None:
    def preflight(*_args) -> bool:
        commands._SHARED_CWA_REPLACEMENTS.extend(
            tmp_path / f"stamp{number}-shared-cwa-diagnostics" for number in range(replacements))
        return False

    for name, value in {
        "_describe_run_plan": lambda _: SimpleNamespace(confirm=lambda **_: True),
        "discover_suites": lambda _: [Suite("base-security")],
        "select_suites": lambda suites, **_: suites,
        "_load_lab_env": lambda: {},
        "_check_no_conflicting_containers": lambda _: None,
        "ensure_shared_postgres": lambda _: None,
        "ensure_shared_cwa": lambda _: None,
        "ensure_shared_clamav": lambda: {},
        "_run_prerequisites": preflight,
        "_stop_shared_cwa": lambda _: None,
        "_stop_shared_postgres": lambda _: None,
        "_stop_shared_clamav": lambda: None,
        "_write_se_lab_report_record": lambda **_: None,
        "RESULTS_ROOT": tmp_path,
        # Left over from an earlier run in the same process: must not be reported again.
        "_SHARED_CWA_REPLACEMENTS": [tmp_path / "earlier-shared-cwa-diagnostics"],
    }.items():
        monkeypatch.setattr(commands, name, value)
    monkeypatch.setattr(commands.lab_common, "run_lock", lambda **_: nullcontext())
    monkeypatch.setattr(commands.lab_common, "is_git_checkout", lambda _: True)
    monkeypatch.setattr(commands.lab_common, "repo_dir", lambda: tmp_path)
    monkeypatch.setattr(commands.lab_common, "repo_current_branch", lambda: "feature/example")
    monkeypatch.setattr(commands.lab_common, "repo_head_commit", lambda **_: "product1")
    monkeypatch.setattr(commands.lab_common, "git_commit", lambda *_, **__: "labrepo2")
    arguments = SimpleNamespace(target=None, skip_build=True, yes=True, test_group="all", case=None, keep=False,
                                supervised_ref=None)

    commands.handle_run(arguments, None)

    output = capsys.readouterr().out
    lines = output.splitlines()
    assert any("Product commit" in line and "product1" in line for line in lines), output
    assert any("Lab commit" in line and "labrepo2" in line for line in lines), output
    run_directory = next(tmp_path.glob("*-suites-all"))
    summary = json.loads((run_directory / "results-suite-run.json").read_text())
    assert len(summary["shared_cwa_replacements"]) == replacements
    assert summary["completed_at_utc"][:15] >= run_directory.name[:15]
    assert ("Shared CWA replaced" in output) is bool(replacements)
    assert "earlier-shared-cwa-diagnostics" not in output


def test_failed_report_is_owned_by_the_shared_framework():
    from agent import registry
    from agent.commands import report

    assert registry._COMMANDS["report failed"].handler is report.handle_report_failed


def test_run_uses_the_shared_summary_writer(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(commands.lab_common, "repo_dir", lambda: tmp_path)
    monkeypatch.setattr(commands.lab_common, "runtime_run_summary_path", lambda _: tmp_path / "summary.json")
    monkeypatch.setattr(commands.lab_common, "is_git_checkout", lambda _: True)
    monkeypatch.setattr(commands.lab_common, "repo_current_branch", lambda: "main")
    monkeypatch.setattr(commands.lab_common, "repo_head_commit", lambda **_: "product1")
    monkeypatch.setattr(commands, "write_suite_run_summary", lambda *args, **kwargs: seen.append((args, kwargs)))
    commands._write_se_lab_report_record(selector="all", all_results=[], failed=True,
        started_at="started", completed_at="finished", run_directory=tmp_path)
    assert len(seen) == 1
    assert seen[0][1]["results_dir"] == tmp_path
    assert seen[0][1]["failed"] is True
    assert seen[0][1]["metadata"]["product_commit"] == "product1"
