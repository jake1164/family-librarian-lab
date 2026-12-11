"""Scenario failures must retain the logs generated after readiness."""

import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agent.reporting.suites import find_case_artifact_dir

from family_librarian_lab.commands import _BaseScenario
from family_librarian_lab import commands


class ScenarioArtifactTests(unittest.TestCase):
    def test_reused_project_keeps_a_separate_case_artifact_link(self):
        import json
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.CompletedProcess([], 0, "[]", "")
            with patch.object(commands, "RESULTS_ROOT", Path(directory)), \
                    patch.object(commands, "_compose", return_value=result), \
                    patch.object(commands.subprocess, "run", return_value=result):
                record_path = commands._capture_result({}, "family-librarian-lab-ct-01-123", {}, "pass", case_id="CT-02")
                found = find_case_artifact_dir("CT-02", "00000000T000000", "99999999T999999",
                                               root=Path(directory), project_prefix=commands.LAB_PROJECT_PREFIX)
                self.assertEqual(found, record_path.parent)
                self.assertEqual(json.loads(record_path.read_text())["compose_project"], "family-librarian-lab-ct-01-123")

    def test_failed_retirement_does_not_drop_the_database_under_running_workers(self):
        scenario = _BaseScenario({}, "STOP-01", keep=False)
        result = subprocess.CompletedProcess([], 1, "", "retirement failed")
        with patch.object(commands, "_compose", return_value=result), patch.object(scenario, "_drop_database") as drop:
            with self.assertRaisesRegex(RuntimeError, "Could not retire"):
                scenario.__exit__(None, None, None)
            drop.assert_not_called()

    def test_failure_refreshes_logs_before_teardown_and_redacts_secrets(self):
        with tempfile.TemporaryDirectory() as directory:
            scenario = _BaseScenario(
                {"FAMILY_LIBRARIAN_ADMIN_PASSWORD": "fixture-secret"}, "LOG-01", keep=False)
            scenario._result_directory = Path(directory)
            scenario.api = SimpleNamespace(trace=[])
            log_path = Path(directory) / "compose-logs.txt"
            log_path.write_text("Readiness only")

            def compose(values, project, *arguments, **kwargs):
                if arguments[0] == "logs":
                    return subprocess.CompletedProcess(arguments, 0, "Identity held after readiness; fixture-secret", "")
                self.assertEqual(arguments[0], "down")
                self.assertIn("Identity held after readiness", log_path.read_text())
                self.assertNotIn("fixture-secret", log_path.read_text())
                return subprocess.CompletedProcess(arguments, 0, "", "")

            with patch("family_librarian_lab.commands._compose", side_effect=compose):
                self.assertFalse(scenario.__exit__(AssertionError, AssertionError("wrong language"), None))
            self.assertIn("[REDACTED]", log_path.read_text())
