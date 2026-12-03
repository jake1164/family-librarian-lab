"""The helpers behind the destination-unavailable and malware-evidence cases."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from family_librarian_lab import commands
from family_librarian_lab.api import ApiResponse, FamilyLibrarianApi


def test_recent_assets_come_from_the_unfiltered_listing_that_keeps_destroyed_evidence():
    requested = []
    api = FamilyLibrarianApi.__new__(FamilyLibrarianApi)
    api._request = lambda method, path, **_: requested.append((method, path)) or ApiResponse(200, {"assets": [{"assetId": "a"}]})

    assert api.list_recent_assets() == [{"assetId": "a"}]
    assert requested == [("GET", "/api/v1/admin/media-assets/recent?limit=100")]


@pytest.mark.parametrize("writable, mode", [(False, "555"), (True, "775")])
def test_the_ingest_directory_is_made_unwritable_and_restored_with_the_modes_the_lab_uses(monkeypatch, writable, mode):
    calls = []
    scenario = SimpleNamespace(
        _values={}, _cwa_exec=lambda *arguments: (["exec", *arguments], {}))
    monkeypatch.setattr(commands.subprocess, "run", lambda command, **_: calls.append(command) or SimpleNamespace(
        returncode=0, stderr=""))

    commands._BaseScenario.set_cwa_ingest_writable(scenario, writable)

    assert calls == [["exec", "sh", "-c", f"chmod {mode} /cwa-book-ingest"]]


def test_a_refused_permission_change_fails_the_case_loudly(monkeypatch):
    scenario = SimpleNamespace(_values={}, _cwa_exec=lambda *arguments: (["exec"], {}))
    monkeypatch.setattr(commands.subprocess, "run", lambda *_, **__: SimpleNamespace(returncode=1, stderr="denied"))

    with pytest.raises(AssertionError, match="denied"):
        commands._BaseScenario.set_cwa_ingest_writable(scenario, False)
