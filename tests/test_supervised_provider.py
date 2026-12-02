"""Supervised provider approval against a real Family Librarian stack and a provider's supervised test runtime.

The runtime (clients.SUPERVISED_PROVIDER_*) is the provider's own routes, authorization, worker, staging and output
streaming over synthetic doubles, so these cases prove the whole path across the product boundary: a supervised search
finds a copy that needs approval, an administrator approves it, the provider's eligibility checks and downloader run
against simulated responses, and FL validates the staged file and delivers it to CWA. Nothing here names, reaches or
verifies a real source; eligibility is whatever the case tells the runtime it is.

Reuse contract (warm group, see scenario_reuse): the application, database and CWA stay up. Before each case the
previous case's requests and provider jobs are retired and the destination is emptied by the shared reset; each case
then calls the runtime's `/test/reset`, which retires its own earlier work, builds a fresh case store without a
container restart, keeps its instance identity and refuses (409) while a submission is unresolved. Each case registers
its own FL provider row (the previous rows are disabled by the retirement), so job, offer and history identities are
never shared. A dedicated group and profile exist because the runtime image is built from another repository and no
other group should need it; there is no per-case `up`/`down`.
"""

from __future__ import annotations

import time
from typing import Any, Callable
from uuid import uuid4

from agent.suites import suite

from family_librarian_lab import clients, fixtures
from family_librarian_lab.api import FamilyLibrarianApi
from family_librarian_lab.commands import ensure_shared_clamav, teardown_shared_clamav

SUITE = suite(
    "supervised-provider", group="supervised-provider", order=42,
    extra_profiles=(clients.SUPERVISED_PROVIDER_PROFILE, clients.CWA_PROFILE),
)

# The runtime's three approval actions (the provider's own ids; FL only sends back what it was offered).
FREE, COUNTED, OVERRIDE = "when-free", "allow-cost", "override-cost"
RELEASE = "The Hobbit - J. R. R. Tolkien.epub"
TITLE, AUTHOR = "The Hobbit", "J. R. R. Tolkien"
# Longer than the runtime's default approval window (an hour) so one control call expires it.
PAST_THE_WINDOW = 3700
# Past the runtime's second eligibility check, so a changed source state is read without waiting.
PAST_THE_NEXT_CHECK = 130
FL_POLL_SECONDS = 150


@SUITE.setup
def _setup(scenario_factory):
    # Every acquisition here is validated by the real security pipeline before it reaches CWA.
    scenario_factory.extra_env = ensure_shared_clamav()


@SUITE.teardown
def _teardown():
    teardown_shared_clamav()


def _run(ctx, test_id: str, operation: Callable[[], dict[str, object]]) -> None:
    try:
        detail = operation()
    except AssertionError as error:
        ctx.fail(test_id, str(error))
    except Exception as error:  # suite runner keeps later scenarios independent
        ctx.fail(test_id, f"Scenario failed unexpectedly: {error}")
    else:
        ctx.ok(test_id, "Scenario assertions passed.", detail)


def _wait(description: str, probe: Callable[[], Any], *, timeout: float = FL_POLL_SECONDS) -> Any:
    deadline = time.monotonic() + timeout
    while True:
        value = probe()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"Timed out after {timeout:.0f}s waiting for {description}.")
        time.sleep(2)


class Case:
    """One case's registered source, request and copy, with the views a case asserts on."""

    def __init__(self, scenario, factor: float) -> None:
        self.scenario = scenario
        self.api = scenario.api
        self.control = scenario.supervised_provider_control()
        self.reset = self.control.reset(fixtures.clean_epub(), release_title=RELEASE, factor=factor)
        self.original_sha256 = self.reset["originalSha256"]
        self.provider_id = f"supervised-{uuid4().hex[:8]}"
        # Not the case-scoped override: this source is reached at its own address, so only the id is made unique.
        row = FamilyLibrarianApi.create_external_provider(
            self.api, self.provider_id, "Supervised source (lab runtime)", clients.SUPERVISED_PROVIDER_INTERNAL_URL)
        self.row_id = row["id"]
        key = scenario._values.get(clients.SUPERVISED_PROVIDER_API_KEY_ENV) or "flp-test-provider-key-0123456789"
        assert self.api.set_external_provider_api_key(self.row_id, key).status in (200, 204)
        tested = self.api.test_external_provider(self.row_id)
        assert tested.get("lastTestSucceeded") is True, f"Connection test failed: {tested!r}"
        assert tested.get("supportsFallbackSearch") is True, f"The runtime did not declare supervised features: {tested!r}"
        # Immediate: the case asks for the search itself, so no grace is waited out.
        assert self.api.set_external_provider_fallback_search(self.row_id, True, 0).status in (200, 204)
        assert self.api.set_external_provider_enabled(self.row_id, True).status == 200
        self.request_id, self.format_id = self.api.create_demo_ebook_request(slug="the-hobbit")
        self.job_id: str | None = None

    # -- finding and requesting the copy --------------------------------------------------------------------------

    def request_the_copy(self) -> str:
        searched = self.api.supervised_search_now(self.request_id, self.format_id)
        assert searched.status == 200, f"Supervised search returned HTTP {searched.status}: {searched.body!r}"
        return self.request_the_retained_copy()

    def request_the_retained_copy(self) -> str:
        """Requests the copy the last supervised search kept on offer, with no new search (a new job each time)."""
        overview = self.api.supervised_searches(self.request_id)
        candidates = [
            candidate
            for format_ in overview["formats"] for source in format_["sources"]
            if source["providerId"] == self.provider_id and source["canRequest"] for candidate in source["candidates"]
        ]
        assert len(candidates) == 1, f"Expected one supervised copy, found {candidates!r}"
        candidate = candidates[0]
        assert candidate["requiresApproval"] is True, candidate
        acquired = self.api.acquire_direct(
            self.request_id, self.format_id, self.provider_id, candidate["providerResultId"],
            confirm_low_confidence_match=True, supervised_search=True)
        assert acquired.status == 202, f"Requesting the copy returned HTTP {acquired.status}: {acquired.body!r}"
        self.job_id = acquired.body["providerAcquisitionJobId"]
        return self.job_id

    # -- approvals ------------------------------------------------------------------------------------------------

    def approvals(self) -> dict[str, Any]:
        return self.api.provider_approvals(self.request_id)

    def offer(self) -> dict[str, Any]:
        """The copy's current offer, once the provider has shown one (the provider is asked to poll about every minute)."""
        return _wait("the provider's approval offer", lambda: next(
            (item for item in self.approvals()["approvals"] if item["jobId"] == self.job_id and item["offerId"]), None))

    def approve(self, action: str, *, acknowledged: bool = False) -> dict[str, Any]:
        offer = self.offer()
        assert action in [item["id"] for item in offer["actions"]], f"{action!r} was not offered: {offer['actions']!r}"
        response = self.api.approve_provider_copy(
            self.job_id, offer["offerId"], action, confirmed=True, acknowledged=acknowledged)
        assert response.status == 200, f"Approval returned HTTP {response.status}: {response.body!r}"
        return response.body

    def authorization(self) -> str | None:
        for item in self.approvals()["approvals"]:
            if item["jobId"] == self.job_id and item.get("authorization"):
                return str(item["authorization"]["state"]).lower()
        return None

    def history(self) -> list[str]:
        return [item["type"] for item in self.approvals()["history"] if item["jobId"] == self.job_id]

    # -- what must hold afterwards --------------------------------------------------------------------------------

    def request(self) -> dict[str, Any]:
        return self.api.admin_request(self.request_id)["request"]

    def attempts(self, outcome: str) -> int:
        return sum(1 for row in self.api.provider_attempts(self.request_id) if row.get("outcome") == outcome)

    def runtime(self) -> dict[str, Any]:
        return self.control.state()

    def assert_not_a_failure(self) -> None:
        """An approval that never downloaded is not a failed acquisition: nothing failed, nothing ruled out."""
        assert self.request()["status"] == "PendingAcquisition", self.request()
        assert self.attempts("Failed") == 0, self.api.provider_attempts(self.request_id)
        assert self.runtime()["addRequests"] == 0, self.runtime()

    def assert_delivered(self) -> dict[str, Any]:
        """FL validated the staged file and delivered one copy to CWA; the provider's copy was independent."""
        finished = _wait("the request to become Available", lambda: (
            lambda request: request if request["status"] != "PendingAcquisition" else None)(self.request()))
        assert finished["status"] == "Available", f"Request did not reach Available: {finished!r}"
        evidence = list(self.runtime()["stageEvidence"].values())
        assert len(evidence) == 1, f"Expected one staged output: {self.runtime()!r}"
        staged = evidence[0]
        assert staged.get("independent") is True, f"Staging was not an independent copy: {staged!r}"
        assert staged["stagedSha256"] == staged["originalSha256"] == self.original_sha256, staged
        books = _wait("CWA to list the book", lambda: self.scenario.cwa_client.find_books(TITLE, AUTHOR), timeout=30)
        assert len(books) == 1, f"CWA must receive exactly one copy, found {books!r}"
        imports = [item for item in self.api.publishing_queue().get("libraryImports", [])
                   if item.get("requestId") == self.request_id]
        assert len(imports) == 1 and imports[0].get("status") == "Available", imports
        assert self.attempts("Failed") == 0, self.api.provider_attempts(self.request_id)
        return {"request_id": self.request_id, "job_id": self.job_id, "history": self.history(), "staged": staged}


@SUITE.case("SUP-01")
def already_eligible_is_approved_downloaded_validated_and_delivered(ctx, scenario_factory):
    """The release is free when approval is given: the provider adds it at once, stages an independent copy, and FL
    validates and delivers exactly that copy to CWA."""
    def operation() -> dict[str, object]:
        with scenario_factory("SUP-01") as scenario:
            case = Case(scenario, factor=0)
            case.request_the_copy()
            applied = case.approve(FREE)
            assert applied["outcome"] == "Applied", applied
            # The runtime's worker is asynchronous: the check is counted when it runs, not when approval returns.
            _wait("the provider to read eligibility", lambda: case.runtime()["checks"] >= 1, timeout=30)
            detail = case.assert_delivered()
            assert case.runtime()["addRequests"] == 1, case.runtime()
            return detail

    _run(ctx, "SUP-01", operation)


@SUITE.case("SUP-02")
def conditional_approval_waits_then_downloads_when_the_release_becomes_free(ctx, scenario_factory):
    """Counted at approval: nothing is added and FL keeps the hold. When the source later reads free, the provider adds
    and the copy is delivered, with no second approval."""
    def operation() -> dict[str, object]:
        with scenario_factory("SUP-02") as scenario:
            case = Case(scenario, factor=1)
            case.request_the_copy()
            assert case.approve(FREE)["outcome"] == "Applied"
            assert case.authorization() == "active", case.approvals()
            assert case.runtime()["addRequests"] == 0, "A counted release must not be added under a free-only approval."
            case.control.control(factor=0, advanceSeconds=PAST_THE_NEXT_CHECK)
            detail = case.assert_delivered()
            assert case.runtime()["addRequests"] == 1, case.runtime()
            assert case.attempts("ApprovalEnded") == 0, "Nothing ended: the approval simply waited."
            return detail

    _run(ctx, "SUP-02", operation)


@SUITE.case("SUP-03")
def override_needs_its_own_acknowledgement_and_then_downloads_a_counted_release(ctx, scenario_factory):
    """An override that permits a cost is refused without the separate acknowledgement and sends nothing; with it, the
    counted release is added and delivered."""
    def operation() -> dict[str, object]:
        with scenario_factory("SUP-03") as scenario:
            case = Case(scenario, factor=1)
            case.request_the_copy()
            offer = case.offer()
            override = next((item for item in offer["actions"] if item["id"] == OVERRIDE), None)
            assert override is not None and override["allowsCost"] is True and override.get("acknowledgement"), offer
            refused = case.api.approve_provider_copy(
                case.job_id, offer["offerId"], OVERRIDE, confirmed=True, acknowledged=False)
            assert refused.status != 200 or (refused.body or {}).get("outcome") != "Applied", refused.body
            assert case.authorization() in (None, "none"), "Nothing may be approved without the acknowledgement."
            assert case.runtime()["addRequests"] == 0
            assert case.approve(OVERRIDE, acknowledged=True)["outcome"] == "Applied"
            detail = case.assert_delivered()
            assert case.runtime()["addRequests"] == 1, case.runtime()
            return detail

    _run(ctx, "SUP-03", operation)


@SUITE.case("SUP-04")
def an_expired_approval_ends_cleanly_and_the_retained_copy_can_be_approved_anew(ctx, scenario_factory):
    """The window runs out while the release is still counted: the job ends (it is terminal, not a failed download), the
    format is released with no failure or ruled-out copy, and the retained copy is requested again as a new job with
    its own offer, which is approved."""
    def operation() -> dict[str, object]:
        with scenario_factory("SUP-04") as scenario:
            case = Case(scenario, factor=1)
            old_job = case.request_the_copy()
            first_offer = case.offer()["offerId"]
            assert case.approve(FREE)["outcome"] == "Applied"
            case.control.control(advanceSeconds=PAST_THE_WINDOW)
            _wait("the approval to end", lambda: case.attempts("ApprovalEnded") == 1)
            case.assert_not_a_failure()
            assert old_job not in [item["jobId"] for item in case.approvals()["approvals"]],                 "The ended job must no longer be offered; it is terminal."
            assert case.history(), "The history must say what happened to the approval."

            new_job = case.request_the_retained_copy()
            assert new_job != old_job, "An ended approval is approved again through a new job."
            renewed = case.offer()
            assert renewed["offerId"] != first_offer, "A new job carries a new offer."
            assert case.approve(FREE)["outcome"] == "Applied"
            assert case.authorization() == "active", case.approvals()
            assert case.runtime()["addRequests"] == 0, "Still counted: nothing is added under a free-only approval."
            return {"request_id": case.request_id, "old_job": old_job, "new_job": new_job, "history": case.history()}

    _run(ctx, "SUP-04", operation)


@SUITE.case("SUP-05")
def an_approval_invalidated_at_the_source_releases_the_format_without_failing(ctx, scenario_factory):
    """The source withdraws permission (its rules changed) after approval: FL records no failure and no ruled-out copy
    and releases the hold. Only once the source's policy is restored is the copy approvable again."""
    def operation() -> dict[str, object]:
        with scenario_factory("SUP-05") as scenario:
            case = Case(scenario, factor=1)
            case.request_the_copy()
            first_offer = case.offer()["offerId"]
            assert case.approve(FREE)["outcome"] == "Applied"
            case.control.control(invalidate=True)
            _wait("the approval to be withdrawn", lambda: case.authorization() != "active")
            case.assert_not_a_failure()
            case.control.control(invalidate=False)
            offer = _wait("a new, approvable offer", lambda: next(
                (item for item in case.approvals()["approvals"]
                 if item["jobId"] == case.job_id and item["offerId"] and item["offerId"] != first_offer
                 and item["actions"] and item["canApprove"]), None))
            assert FREE in [action["id"] for action in offer["actions"]], offer
            return {"request_id": case.request_id, "history": case.history()}

    _run(ctx, "SUP-05", operation)


@SUITE.case("SUP-06")
def an_add_that_may_have_happened_is_held_then_adopted_without_a_second_download(ctx, scenario_factory):
    """The add reaches the downloader but its reply is lost while the downloader is unreachable: the provider cannot
    say whether it started (uncertain). FL keeps the hold and records no failure or attempt. When the downloader
    returns and the provider recovers, it finds the torrent by tag and hash, adopts it and finishes; one add only."""
    def operation() -> dict[str, object]:
        with scenario_factory("SUP-06") as scenario:
            case = Case(scenario, factor=0)
            case.request_the_copy()
            case.control.control(addOutcome="uncertain-present")
            assert case.approve(FREE)["outcome"] == "Applied"
            _wait("the provider to report the add as unknown", lambda: case.authorization() == "uncertain")
            assert case.request()["status"] == "PendingAcquisition"
            assert case.attempts("Failed") == 0, case.api.provider_attempts(case.request_id)
            case.control.control(available=True, recover=True)
            detail = case.assert_delivered()
            assert case.runtime()["addRequests"] == 1, f"The add must never be repeated blindly: {case.runtime()!r}"
            return detail

    _run(ctx, "SUP-06", operation)


@SUITE.case("SUP-07")
def an_add_that_did_not_happen_is_added_again_only_after_the_provider_confirms_it(ctx, scenario_factory):
    """Same uncertain add, but nothing reached the downloader. FL holds and records no failure. After recovery finds the
    torrent absent, the provider re-checks eligibility and adds once more under the still-valid approval."""
    def operation() -> dict[str, object]:
        with scenario_factory("SUP-07") as scenario:
            case = Case(scenario, factor=0)
            case.request_the_copy()
            case.control.control(addOutcome="uncertain-absent")
            assert case.approve(FREE)["outcome"] == "Applied"
            _wait("the provider to report the add as unknown", lambda: case.authorization() == "uncertain")
            assert case.attempts("Failed") == 0, case.api.provider_attempts(case.request_id)
            # The second add needs a fresh check, which the provider spaces out: move its clock past the next one.
            case.control.control(available=True, addOutcome="present", advanceSeconds=PAST_THE_NEXT_CHECK, recover=True)
            detail = case.assert_delivered()
            assert case.runtime()["addRequests"] == 2, case.runtime()
            return detail

    _run(ctx, "SUP-07", operation)
