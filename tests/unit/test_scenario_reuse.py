"""Warm groups preserve exact counts and reject contaminated cleanup."""
from types import SimpleNamespace
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "se-lab"))

from family_librarian_lab.scenario_reuse import (
    CaseApi, usage_delta, validate_group_policies, retire_previous_case, assert_settled_publishing)
from family_librarian_lab.api import ApiResponse, FamilyLibrarianApi


def row(calls, outcome="Succeeded", role="CandidateTriage"):
    return {"role": role, "outcome": outcome, "calls": calls, "reportedTokens": calls * 10,
            "callsWithoutUsage": 0}


def test_usage_delta_retains_new_calls_and_unexpected_roles():
    baseline = {"rows": [row(4)]}
    current = {"rows": [row(5), row(1, role="ConversationResponse")]}
    result = usage_delta(current, baseline)
    assert [r["calls"] for r in result["rows"]] == [1, 1]
    assert result["rows"][1]["role"] == "ConversationResponse"
    assert current["rows"][0]["calls"] == 5


def test_old_rows_do_not_turn_a_zero_call_case_into_a_false_positive():
    assert usage_delta({"rows": [row(4)]}, {"rows": [row(4)]})["rows"] == []


@pytest.mark.parametrize("current", [{"rows": [row(3)]}, {"rows": [row(4, "TransportFailure")]}])
def test_changed_previous_usage_is_an_isolation_failure(current):
    with pytest.raises(AssertionError):
        usage_delta(current, {"rows": [row(4)]})


def test_new_suites_cannot_silently_add_a_cold_stack():
    with pytest.raises(AssertionError, match="reset contract"):
        validate_group_policies([SimpleNamespace(name="new-feature")])


def test_every_registered_suite_declares_lifecycle_policy():
    from family_librarian_lab import commands
    validate_group_policies(commands.discover_suites(commands.TESTS_ROOT))


def test_pinned_framework_reuses_the_actual_factory_environment(monkeypatch):
    from contextlib import contextmanager
    from family_librarian_lab import commands, scenario_reuse
    events = []

    @contextmanager
    def environment(*args, **kwargs):
        events.append("start")
        try:
            yield object()
        finally:
            events.append("stop")

    monkeypatch.setattr(commands._BaseScenarioFactory, "_new_scenario", environment)
    monkeypatch.setattr(scenario_reuse, "begin_case", lambda *args: None)
    monkeypatch.setattr(scenario_reuse, "finish_case", lambda *args: None)
    factory = commands._BaseScenarioFactory({}, keep=False)
    factory.active_group = "candidate-triage"
    with factory("CT-01") as first:
        pass
    factory.active_group = "artifact-release"
    with factory("AR-01") as second:
        assert second is first
    factory.close_groups()

    assert events == ["start", "stop"]
    report = factory.lifecycle_report()
    assert report["scenario_starts"] == 1 and report["reused_cases"] == 1


def test_new_case_in_legacy_suite_does_not_inherit_a_container_cycle():
    target = SimpleNamespace(name="smtp", cases=[SimpleNamespace(test_id="SMTP-05")])
    with pytest.raises(AssertionError, match="audited fresh-stack exception"):
        validate_group_policies([target])


def test_new_case_in_legacy_suite_does_not_inherit_a_container_cycle():
    target = SimpleNamespace(name="smtp", cases=[SimpleNamespace(test_id="SMTP-05")])
    with pytest.raises(AssertionError, match="audited fresh-stack exception"):
        validate_group_policies([target])


def test_failed_job_retirement_stops_before_fixture_or_asset_reset():
    class Api:
        def _request(self, method, path, **kwargs):
            assert path == "/api/v1/admin/external-providers/"
            return SimpleNamespace(status=200, body=[])
        def list_requests(self):
            return []
        def release_provider_downloads(self):
            return {"failed": 1}
    with pytest.raises(AssertionError, match="did not retire"):
        retire_previous_case(Api())


@pytest.mark.parametrize("collection,status", [
    ("libraryImports", "AwaitingVerification"), ("deliveries", "Uploading"), ("deliveryAttempts", "Submitting")])
def test_destination_is_not_reset_while_previous_publication_is_running(collection, status):
    with pytest.raises(AssertionError, match="has not settled"):
        assert_settled_publishing({collection: [{"status": status}]})


def test_repeated_case_gets_distinct_provider_and_reader_identities(monkeypatch):
    base = FamilyLibrarianApi("http://fixture")
    monkeypatch.setattr(FamilyLibrarianApi, "_request", lambda *a, **k: ApiResponse(200, {"rows": [], "assets": []}))
    first, second = CaseApi(base, "AR-13"), CaseApi(base, "AR-13")
    providers, readers = [], []
    monkeypatch.setattr(FamilyLibrarianApi, "create_external_provider", lambda self, *args: providers.append(args))
    monkeypatch.setattr(FamilyLibrarianApi, "create_reader", lambda self, *args: readers.append(args))
    for api in (first, second):
        api.create_external_provider("source-a", "source", "http://fixture/source-a")
        api.create_reader("reader@example.test", "fixture-password")
    assert providers[0][0] != providers[1][0] and providers[0][2] != providers[1][2]
    assert readers[0][0] != readers[1][0] and all(row[0].endswith("@example.test") for row in readers)


def test_case_view_excludes_only_known_asset_ids_and_keeps_unexpected_new_assets(monkeypatch):
    base = FamilyLibrarianApi("http://fixture")
    monkeypatch.setattr(FamilyLibrarianApi, "_request", lambda *a, **k: ApiResponse(200, {"rows": [], "assets": [{"assetId": "old"}]}))
    api = CaseApi(base, "AR-01")
    monkeypatch.setattr(FamilyLibrarianApi, "_request", lambda *a, **k: ApiResponse(200, {
        "assets": [{"assetId": "old"}, {"assetId": "new"}, {"assetId": "late-previous-job"}]}))
    result = api._request("GET", "/api/v1/admin/media-assets/recent?limit=100")
    assert [row["assetId"] for row in result.body["assets"]] == ["new", "late-previous-job"]


def _limits_api(monkeypatch, get_response):
    calls = []

    def request(self, method, path, **kwargs):
        calls.append((method, path, kwargs.get("json_body")))
        return get_response if method == "GET" else ApiResponse(200, {})

    monkeypatch.setattr(FamilyLibrarianApi, "_request", request)
    return FamilyLibrarianApi("http://example.test"), calls


def _limits(customized):
    values = {"globalQuota": {"unlimited": False, "limit": 200, "period": "Daily"},
              "globalOutstanding": {"unlimited": False, "limit": 100}, "maxConcurrentWorkflows": 5,
              "userQuota": {"unlimited": False, "limit": 50, "period": "Daily"},
              "userOutstanding": {"unlimited": False, "limit": 50}}
    return values, ApiResponse(200, {"values": values, "timeZoneId": "UTC", "isCustomized": customized})


def test_testing_turns_off_only_the_daily_request_quotas(monkeypatch):
    values, response = _limits(customized=False)
    api, calls = _limits_api(monkeypatch, response)

    assert api.turn_off_default_request_quotas() is True

    method, path, body = calls[-1]
    assert (method, path) == ("PUT", "/api/v1/admin/acquisition/limits")
    unlimited = {"unlimited": True, "limit": 0, "period": "Daily"}
    assert body == {"values": {**values, "globalQuota": unlimited, "userQuota": unlimited}, "timeZoneId": "UTC"}


@pytest.mark.parametrize("response", [
    _limits(customized=True)[1], ApiResponse(404, None), ApiResponse(200, {"non_json_bytes": 900})],
    ids=["saved-by-someone", "older-product-404", "older-product-web-page"])
def test_saved_limits_and_older_products_are_left_alone(monkeypatch, response):
    api, calls = _limits_api(monkeypatch, response)

    assert api.turn_off_default_request_quotas() is False
    assert [method for method, _, _ in calls] == ["GET"]


@pytest.mark.parametrize("status", [401, 403, 500])
def test_a_failing_limits_read_is_not_mistaken_for_an_older_product(monkeypatch, status):
    api, calls = _limits_api(monkeypatch, ApiResponse(status, None))

    with pytest.raises(AssertionError, match="acquisition limits"):
        api.turn_off_default_request_quotas()
    assert [method for method, _, _ in calls] == ["GET"]


def test_every_lab_setup_turns_the_quotas_off_even_with_no_destinations(capsys):
    from family_librarian_lab import commands

    events = []
    api = SimpleNamespace(turn_off_default_request_quotas=lambda: events.append("off") or True)

    commands._wire_destinations({}, "lab-unit", (), api)

    assert events == ["off"]
    assert "daily request quotas" in capsys.readouterr().out
