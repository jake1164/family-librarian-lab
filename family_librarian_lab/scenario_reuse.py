"""Product reset contract for live functional groups; all mutations use real admin APIs.

Keep the application and its database alive. Requests/jobs and assets are retired
before fixture reconfiguration; the destination is emptied using the existing
lab reset. The usage ledger remains durable and cases assert its measured delta.
Daily request quotas also accumulate across cases and retiring a request does not
return them; the shared destination wiring turns them off for every lab stack.
"""
from __future__ import annotations

from copy import deepcopy
import json
import time
from uuid import uuid4

from family_librarian_lab.api import ApiResponse, FamilyLibrarianApi


WARM_GROUPS = frozenset({
    "candidate-triage", "artifact-decision", "artifact-release", "artifact-excerpt", "supervised-provider"})
# Audited exceptions. New suites must select a reset contract or justify a cold lifecycle.
FRESH_GROUP_REASONS = {
    "base-security": "Bootstrap and scanner/security fault isolation.",
    "base-restart": "Verifies persistent state across application restart.",
    "backup-restore": "Restores a separate PostgreSQL server and database.",
    "cwa-local": "Mixed destination faults, restart and reader/device mutations; reset contract pending.",
    "abs": "Destination restart/outage and configuration mutations; reset contract pending.",
    "abs-bundle": "Multi-user restart and 130-second safety observation.",
    "cwa-sftp-key": "SSH credentials/host-key rotation and interruption faults.",
    "cwa-sftp-password": "SSH authentication rejection and transport mutations.",
    "smtp": "Mutates credentials and connection settings under test.",
    "communications": "Dispatcher restart and recipient isolation; reset contract pending.",
    "matrix": "Identity linking, rate limits and homeserver membership need separate reset contract.",
    "gutenberg": "Fresh catalog sync and language acceptance state need separate reset contract.",
    "external-provider": "Provider network and acquisition fault isolation.",
    "acquisition-questions": "Saved preferences and durable declined-candidate state need reset contract.",
    "acquisition-questions-matrix": "Matrix cursor/membership and question state need reset contract.",
    "search-review": "Multiple source/query cache state needs separate reset contract.",
}

# This is the existing inventory, not a prefix allowlist. Adding a new case to
# a legacy suite must revisit reuse rather than silently inheriting its cost.
FRESH_CASES = {
    "base-security": "BASE-01 BASE-02 SEC-01 SEC-02 SEC-03 SEC-04",
    "base-restart": "BASE-03", "backup-restore": "BASE-04",
    "cwa-local": "CWA-L-01 CWA-L-02 CWA-L-03 CWA-L-04 CWA-L-05 CWA-L-06 CWA-L-07 CWA-L-08 CWA-L-09 CWA-L-10 CWA-L-11 CWA-L-12 KIN-01 KIN-02 KIN-03",
    "abs": "ABS-01 ABS-02 ABS-03 ABS-06 ABS-07 ABS-09 ABS-10",
    "abs-bundle": "ABS-05 ABS-08",
    "cwa-sftp-key": "CWA-S-01 CWA-S-02 CWA-S-03 CWA-S-04 CWA-S-05 CWA-S-06",
    "cwa-sftp-password": "CWA-S-02 CWA-S-03",
    "smtp": "SMTP-01 SMTP-02 SMTP-03 SMTP-04", "communications": "COMM-01 COMM-02 COMM-03 COMM-04",
    "matrix": "MTX-01 MTX-02 MTX-03 MTX-04 MTX-05 MTX-06 MTX-07 MTX-08 MTX-09",
    "gutenberg": "GUT-01 GUT-02 GUT-06 GUT-11 GUT-12 GUT-13",
    "external-provider": "EXTPROV-01 EXTPROV-02 EXTPROV-03 EXTPROV-04",
    "acquisition-questions": "Q-01 Q-02 Q-14 Q-03 Q-04 Q-05 Q-06 Q-07 Q-08 Q-09 Q-11 Q-12 Q-13",
    "acquisition-questions-matrix": "Q-10", "search-review": "SR-01 SG-01 SG-02 SG-03 SG-04 SG-05 SG-06 SG-07 SG-08",
}

def validate_group_policies(suites):
    missing = {s.name for s in suites} - WARM_GROUPS - FRESH_GROUP_REASONS.keys()
    if missing:
        raise AssertionError(f"Declare a reusable group reset contract or a fresh-stack reason for: {sorted(missing)}")
    for target in suites:
        if target.name in FRESH_CASES:
            extra = {case.test_id for case in target.cases} - set(FRESH_CASES[target.name].split())
            if extra:
                raise AssertionError(f"New cases {sorted(extra)} need a reuse contract or an audited fresh-stack exception.")



def usage_delta(current, baseline):
    counters = ("calls", "reportedTokens", "callsWithoutUsage")
    def key(row):
        return json.dumps({k: v for k, v in row.items() if k not in counters}, sort_keys=True)
    previous = {key(row): row for row in baseline.get("rows", [])}
    rows = []
    for row in current.get("rows", []):
        old = previous.pop(key(row), {})
        delta = {**row, **{k: row.get(k, 0) - old.get(k, 0) for k in counters}}
        if any(delta[k] < 0 for k in counters):
            raise AssertionError("Usage changed underneath the case baseline; previous work is not settled.")
        if delta["calls"]:
            rows.append(delta)
    if any(row.get("calls", 0) for row in previous.values()):
        raise AssertionError("A previous usage row changed during the case; the group is not isolated.")
    return {**current, "rows": rows}


class CaseApi(FamilyLibrarianApi):
    """Case-local evidence views; records remain in the live database.

Only pre-existing asset IDs are excluded. Any late asset from an unsettled
previous case remains visible and fails the current case's exact-count checks.
    """
    def __init__(self, api, case_id):
        self.__dict__.update(api.__dict__)
        self.case_scope = case_id.lower() + "-" + uuid4().hex[:8]
        response = api._request("GET", "/api/v1/admin/model-gateway/usage")
        assert response.status == 200, response
        self._usage_baseline = deepcopy(response.body)
        assets = api._request("GET", "/api/v1/admin/media-assets/recent?limit=100")
        assert assets.status == 200, assets
        self._previous_assets = {asset["assetId"] for asset in assets.body["assets"]}

    def _request(self, method, path, **kwargs):
        response = super()._request(method, path, **kwargs)
        if method == "GET" and path == "/api/v1/admin/model-gateway/usage" and response.status == 200:
            return ApiResponse(response.status, usage_delta(response.body, self._usage_baseline))
        if method == "GET" and path in ("/api/v1/admin/media-assets/", "/api/v1/admin/media-assets/recent?limit=100") \
                and response.status == 200:
            return ApiResponse(response.status, {**response.body, "assets": [asset for asset in response.body["assets"]
                if asset["assetId"] not in self._previous_assets]})
        return response

    def create_external_provider(self, provider_id, display_name, base_url):
        # Provider identity participates in durable semantic cache keys. A
        # fresh registration scopes that cache without deleting history or
        # changing production cache behavior. The same fixture serves aliases.
        return super().create_external_provider(provider_id + "-" + self.case_scope, display_name,
                                                base_url.rstrip("/") + "-" + self.case_scope)

    def create_reader(self, email, password):
        local, domain = email.rsplit("@", 1)
        return super().create_reader(f"{local}+{self.case_scope}@{domain}", password)


def retire_previous_case(api):
    providers = api._request("GET", "/api/v1/admin/external-providers/")
    assert providers.status == 200, providers
    # Stop new searches before cancelling downloads; otherwise a request can resubmit.
    for provider in providers.body:
        if provider.get("isEnabled") is False:
            continue
        response = api.set_external_provider_enabled(provider["id"], False)
        assert response.status == 200, response
    for entry in api.list_requests():
        request = entry["request"]
        if request["status"] in ("PendingAcquisition", "NeedsReview"):
            current = api.admin_request(request["id"])["request"]
            response = api.admin_transition_request(request["id"], "Cancelled", expected_version=current["version"])
            assert response.status == 200, response
    released = api.release_provider_downloads()
    assert released.get("failed") == 0, f"Previous provider jobs did not retire: {released}"
    assert_settled_publishing(api.publishing_queue())
    # Retain assets and audit/outcome history. An administrator discard would
    # create decision feedback and change what the following case is testing.
    assert not any(r["request"]["status"] in ("PendingAcquisition", "NeedsReview") for r in api.list_requests()), \
        "Previous requests are still active."


def assert_settled_publishing(queue):
    terminal = {"libraryImports": {"Available", "Failed"}, "deliveries": {"Delivered", "Failed"},
                "deliveryAttempts": {"Submitted", "Failed", "Cancelled", "SubmissionUnknown"}}
    for collection, statuses in terminal.items():
        pending = [row for row in queue.get(collection, []) if row["status"] not in statuses]
        assert not pending, f"Previous publishing has not settled: {collection}: {pending}"


def begin_case(scenario, case_id, fresh):
    # Import lazily: commands owns product wiring and imports this reset contract.
    from family_librarian_lab import commands
    scenario._started_at = commands.datetime.now(commands.UTC)
    if fresh:
        scenario._group_api = scenario.api
        (scenario._result_directory / "group-startup-api-trace.json").write_text(
            json.dumps(scenario.api.trace, indent=2) + "\n", encoding="utf-8")
        (scenario._result_directory / "group-startup-compose-logs.txt").write_bytes(
            (scenario._result_directory / "compose-logs.txt").read_bytes())
    else:
        # Allocate evidence before resetting so a reset failure links to this
        # case, not to the last successful case on the shared project.
        scenario._result_directory = commands._capture_result(
            scenario._values, scenario.project_name, {}, "preparing", case_id=case_id).parent
        retire_previous_case(scenario._group_api)
        commands.reset_shared_cwa(scenario._lab_values)
        commands._verify_destination_readiness(scenario._group_api, scenario._profiles)
        checks, ready = commands._readiness(scenario._values, scenario.project_name)
        assert ready, "Reused group is not ready."
        record_path = scenario._result_directory / "results-base-readiness.json"
        record = json.loads(record_path.read_text(encoding="utf-8"))
        record.update(health_checks=checks, outcome="pass", case_id=case_id)
        record_path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    scenario._group_api.trace.clear()
    scenario.api = CaseApi(scenario._group_api, case_id)
    scenario._case_started = time.monotonic()
    commands._announce(f"==== {case_id} {'starting' if fresh else 'reusing'} ({scenario.project_name}) ====")


def finish_case(scenario, case_id, failed):
    keep = scenario._keep
    try:
        scenario._keep = True
        scenario.__exit__(None, None, None)
    finally:
        scenario._keep = keep
    (scenario._result_directory / "case-lifecycle.json").write_text(json.dumps({
        "case": case_id, "compose_project": scenario.project_name, "failed": failed,
        "action_seconds": time.monotonic() - scenario._case_started,
        "usage_scope": "delta since case start; database and ledger remain live",
        "previous_asset_ids": sorted(scenario.api._previous_assets),
    }, indent=2) + "\n", encoding="utf-8")
