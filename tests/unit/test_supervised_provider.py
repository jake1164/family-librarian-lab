"""The supervised-provider suite's wiring: reuse contract, profile, compose service and control client."""

from __future__ import annotations

import base64
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def suite_module(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "se-lab"))
    spec = importlib.util.spec_from_file_location("supervised_provider_suite_under_test", ROOT / "tests/test_supervised_provider.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_suite_has_the_approval_cases_and_reuses_a_warm_group(suite_module, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT))
    from family_librarian_lab import scenario_reuse

    assert [case.test_id for case in suite_module.SUITE.cases] == [f"SUP-0{n}" for n in range(1, 8)]
    assert suite_module.SUITE.name in scenario_reuse.WARM_GROUPS, "A new group must reuse the running stack."
    scenario_reuse.validate_group_policies([suite_module.SUITE])


def test_the_runtime_profile_is_removed_with_every_other_profile_and_has_its_own_service(suite_module):
    from family_librarian_lab import clients, commands

    assert clients.SUPERVISED_PROVIDER_PROFILE in commands.ALL_PROFILES
    assert suite_module.SUITE.extra_profiles == (clients.SUPERVISED_PROVIDER_PROFILE, clients.CWA_PROFILE)
    compose = (ROOT / "compose.base.yaml").read_text(encoding="utf-8")
    service = compose.split(f"  {clients.SUPERVISED_PROVIDER_SERVICE}:\n", 1)[1].split("\n\n", 1)[0]
    assert f"profiles: [{clients.SUPERVISED_PROVIDER_PROFILE}]" in service
    assert clients.SUPERVISED_PROVIDER_IMAGE_ENV in service
    assert ":?" not in service, "Compose interpolates every service, so a required variable would break other groups."
    assert "pull_policy: never" in service, "The image is built locally, never pulled."
    assert "build:" not in service, "The production image is built by the provider's own source, not by this lab."
    assert f":9700" in service


def test_the_control_client_authenticates_and_sends_what_the_runtime_expects(monkeypatch):
    from family_librarian_lab import clients

    sent = []

    def http(url, **kwargs):
        sent.append((url, kwargs))
        return 200, b'{"fixture": true}'

    monkeypatch.setattr(clients, "_http", http)
    control = clients.SupervisedProviderControl("http://127.0.0.1:1/", "key-1")
    control.reset(b"epub", release_title="Title.epub", factor=1)
    control.control(factor=0, advanceSeconds=130)
    control.state()

    reset, change, state = sent
    assert reset[0] == "http://127.0.0.1:1/test/reset" and reset[1]["method"] == "POST"
    assert reset[1]["json_body"] == {
        "epubBase64": base64.b64encode(b"epub").decode(), "releaseTitle": "Title.epub", "factor": 1}
    assert change[0].endswith("/test/control") and change[1]["json_body"] == {"factor": 0, "advanceSeconds": 130}
    assert state[0].endswith("/test/state") and state[1]["method"] == "GET"
    assert {call[1]["bearer_token"] for call in sent} == {"key-1"}


def test_a_refused_control_call_fails_loudly(monkeypatch):
    from family_librarian_lab import clients

    monkeypatch.setattr(clients, "_http", lambda *args, **kwargs: (409, b"Reconcile the previous case first"))
    with pytest.raises(AssertionError, match="409"):
        clients.SupervisedProviderControl("http://127.0.0.1:1", "key").reset(b"x", release_title="t", factor=0)


def test_supervised_search_and_approval_calls_use_the_products_routes(monkeypatch):
    from family_librarian_lab.api import FamilyLibrarianApi

    calls = []

    class Api(FamilyLibrarianApi):
        def __init__(self):
            pass

        def _request(self, method, path, **kwargs):
            calls.append((method, path, kwargs.get("json_body")))
            return type("R", (), {"status": 200, "body": {}})()

    api = Api()
    api.set_external_provider_fallback_search("p1", True, 0)
    api.supervised_search_now("r1", "f1")
    api.approve_provider_copy("j1", "offer-1", "when-free", acknowledged=True)
    api.check_provider_copy("j1")
    api.acquire_direct("r1", "f1", "prov", "ref", confirm_low_confidence_match=True, supervised_search=True)

    assert calls[0] == ("PUT", "/api/v1/admin/external-providers/p1/fallback-search", {"enabled": True, "graceMinutes": 0})
    assert calls[1][:2] == ("POST", "/api/v1/admin/requests/r1/formats/f1/supervised-searches")
    assert calls[2] == ("POST", "/api/v1/admin/requests/provider-interactions/j1/approve",
                        {"offerId": "offer-1", "actionId": "when-free", "confirmed": True, "acknowledged": True})
    assert calls[3][:2] == ("POST", "/api/v1/admin/requests/provider-interactions/j1/check")
    assert calls[4][1].endswith("/direct-acquisitions/prov/ref?confirmLowConfidenceMatch=true&supervisedSearch=true")
