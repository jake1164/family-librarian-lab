"""Base-profile deployment and real ClamAV security-gate scenarios.

Every case here needs a real, ready CWA destination now, even though this
suite's whole point is testing the security/malware pipeline independent of
publishing: BookRequestService.CreateRequestAsync (app commit acb1ff7,
"Implemented by-check cleanup") added a FormatReadinessService gate that
rejects creating a request at all -- HTTP 400, before any upload happens --
unless a ready destination exists for that media type. `extra_profiles`
brings up a real `cwa` container so every case's own scenario factory can
auto-enable it (`_wire_destinations()`), same as `base-restart`; unlike that
suite, `cwa` is left running (not stopped) here, since these cases don't need
CWA unavailable, just ready.

That has one real behavioral consequence beyond satisfying the gate:
CwaPublishingService.PublishAsync now actually publishes any asset that
reaches Trusted storage (`MediaAssetPublishingCoordinator` dispatches every
Trusted asset there), where before, with no destination at all, a clean
upload's LibraryImport/delivery queue stayed empty by construction. SEC-01
below is the only case that changes because of it -- SEC-02/03/04 all end in
a non-Trusted state (Rejected, blocked-before-evaluation, or Unmatched) that
never reaches the publish coordinator, so their existing "no destination
record" assertions still hold exactly as before.
"""

from __future__ import annotations

import time
from typing import Any, Callable

from agent.suites import suite

from family_librarian_lab import clients
from family_librarian_lab.commands import ensure_shared_clamav, teardown_shared_clamav
from family_librarian_lab.fixtures import clean_epub, eicar_epub, identity_mismatched_epub, invalid_epub


SUITE = suite("base-security", group="base", order=10, extra_profiles=(clients.CWA_PROFILE,))


@SUITE.setup
def _setup(scenario_factory):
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


@SUITE.case("BASE-01")
def fresh_deployment(ctx, scenario_factory):
    def operation() -> dict[str, object]:
        with scenario_factory("BASE-01") as scenario:
            me = scenario.api.me()
            if "Admin" not in me.get("roles", []):
                raise AssertionError("Bootstrap account authenticated but is not an administrator.")
            if not scenario.readiness_passed:
                raise AssertionError("Compose or HTTP readiness check did not pass before authentication.")
            return {"compose_project": scenario.project_name, "administrator": me.get("email")}

    _run(ctx, "BASE-01", operation)


@SUITE.case("BASE-02")
def fresh_state_isolation(ctx, scenario_factory):
    def operation() -> dict[str, object]:
        with scenario_factory("BASE-02") as scenario:
            accounts = scenario.api.list_accounts()
            requests = scenario.api.list_requests()
            assets = scenario.api.list_assets()
            queue = scenario.api.publishing_queue()
            imports = queue.get("libraryImports")
            deliveries = queue.get("deliveries")
            if len(accounts) != 1 or not accounts[0].get("isAdmin"):
                raise AssertionError("Fresh deployment did not contain exactly the bootstrap administrator.")
            if requests or assets or imports or deliveries:
                raise AssertionError("Fresh Compose volumes contained request, asset, import, or delivery state.")
            return {"compose_project": scenario.project_name, "accounts": len(accounts)}

    _run(ctx, "BASE-02", operation)


# BASE-03 (restart-preserves-durable-application-state) lives in
# test_base_restart.py, not here: it needs a real, then-stopped CWA
# destination to reach the AwaitingVerification state it asserts on
# (CwaPublishingService.PublishAsync no-ops entirely when CWA isn't enabled,
# and enabling requires a real passing OPDS test -- see CWA-L-08). It's a
# separate suite (with its own extra_profiles) rather than a case here so
# SEC-01/SEC-02, which assert no destination is configured, can never pick up
# CWA's wiring -- sharing one factory pointed at a single fixed profile set
# for a whole run already broke them exactly that way once before (see
# handle_run()'s _scoped_for_run(), which now points the shared factory at
# each suite's own required profile(s) only while that suite's own
# setup/case/teardown is actually running).


@SUITE.case("SEC-01")
def clean_epub_passes_real_security_gate(ctx, scenario_factory):
    def operation() -> dict[str, object]:
        with scenario_factory("SEC-01") as scenario:
            if scenario.cwa_client is None:
                raise AssertionError("Scenario did not bring up a CWA destination.")

            request_id, format_id = scenario.api.create_demo_ebook_request()
            uploaded = scenario.api.upload_manual_epub(request_id, format_id, clean_epub(), "clean-the-hobbit.epub")
            if uploaded.status != 200 or not isinstance(uploaded.body, dict):
                raise AssertionError(f"Clean EPUB upload returned HTTP {uploaded.status} rather than success.")
            asset_id = uploaded.body.get("mediaAssetId")
            if not isinstance(asset_id, str):
                raise AssertionError("Clean EPUB success response did not contain a media asset id.")
            if any(asset.get("assetId") == asset_id for asset in scenario.api.list_assets()):
                raise AssertionError("Clean EPUB remained in the active security queue after successful evaluation.")

            # A Trusted asset now genuinely gets published (see the module
            # docstring): this is the real publish pipeline, same as
            # CWA-L-01/02, checked here mainly because FormatReadinessService
            # requires this destination to exist just to create the request.
            library_import = _poll_library_import(scenario.api, request_id, timeout_seconds=90)
            if library_import is None:
                raise AssertionError("Clean EPUB did not reach a published LibraryImport with a ready CWA destination.")
            return {"asset_id": asset_id, "library_import_id": library_import.get("id")}

    _run(ctx, "SEC-01", operation)


@SUITE.case("SEC-02")
def eicar_cannot_cross_security_gate(ctx, scenario_factory):
    try:
        with scenario_factory("SEC-02") as scenario:
            request_id, format_id = scenario.api.create_demo_ebook_request()
            uploaded = scenario.api.upload_manual_epub(request_id, format_id, eicar_epub(), "eicar-the-hobbit.epub")
            if uploaded.status != 200 or not isinstance(uploaded.body, dict):
                raise AssertionError(f"EICAR EPUB upload returned HTTP {uploaded.status} rather than reaching evaluation.")
            asset_id = uploaded.body.get("mediaAssetId")
            # Confirmed malware is destroyed at once and only its evidence remains (docs/01 section 11,
            # docs/02 workflows), so the asset ends Destroyed. It leaves the active security queue; the recent
            # listing is where its evidence stays visible.
            if any(item.get("assetId") == asset_id for item in scenario.api.list_assets()):
                raise AssertionError("A destroyed EICAR asset is still offered in the active security queue.")
            asset = next((item for item in scenario.api.list_recent_assets() if item.get("assetId") == asset_id), None)
            queue = scenario.api.publishing_queue()
            if queue.get("libraryImports") or queue.get("deliveries"):
                raise AssertionError("EICAR created a destination import or delivery record.")
            if asset is None:
                raise AssertionError("The EICAR asset left no security evidence in the recent asset listing.")
            evaluation = _require_evaluation(asset)
            if asset.get("storageState") != "Destroyed":
                raise AssertionError(f"EICAR asset finished in {asset.get('storageState')!r}, not Destroyed.")
            if evaluation.get("status") != "Failed":
                raise AssertionError(f"EICAR evaluation was {evaluation.get('status')!r}, not Failed.")
            _require_scan_status(evaluation, "Detected")
            ctx.ok("SEC-02", "Scenario assertions passed.", {"asset_id": asset_id, "evaluation": evaluation.get("status")})
    except AssertionError as error:
        ctx.fail("SEC-02", str(error))
    except Exception as error:  # suite runner keeps later scenarios independent
        ctx.fail("SEC-02", f"Scenario failed unexpectedly: {error}")


@SUITE.case("SEC-03")
def scanner_unavailable_blocks_then_allows_retry(ctx, scenario_factory):
    def operation() -> dict[str, object]:
        with scenario_factory("SEC-03") as scenario:
            request_id, format_id = scenario.api.create_demo_ebook_request()
            scenario.stop_clamav()
            blocked = scenario.api.upload_manual_epub(request_id, format_id, clean_epub(), "scanner-down.epub")
            if blocked.status != 503:
                raise AssertionError(f"Upload while ClamAV was stopped returned HTTP {blocked.status}, not 503.")
            if scenario.api.list_assets():
                raise AssertionError("Scanner-unavailable upload created a media asset before the security boundary.")
            if scenario.api.publishing_queue().get("libraryImports") or scenario.api.publishing_queue().get("deliveries"):
                raise AssertionError("Scanner-unavailable upload created a destination record.")
            scenario.start_clamav()
            retried = scenario.api.upload_manual_epub(request_id, format_id, clean_epub(), "scanner-recovered.epub")
            if retried.status != 200 or not isinstance(retried.body, dict):
                raise AssertionError(f"Re-upload after ClamAV recovery returned HTTP {retried.status}.")
            recovery_asset_id = retried.body.get("mediaAssetId")
            if not isinstance(recovery_asset_id, str):
                raise AssertionError("Recovered upload did not return a media asset id.")
            if any(asset.get("assetId") == recovery_asset_id for asset in scenario.api.list_assets()):
                raise AssertionError("The documented re-upload path did not clear the active security queue.")
            return {"recovery_asset_id": recovery_asset_id}

    _run(ctx, "SEC-03", operation)


@SUITE.case("SEC-04")
def malformed_and_identity_mismatched_epubs_stay_out_of_trusted_storage(ctx, scenario_factory):
    def operation() -> dict[str, object]:
        with scenario_factory("SEC-04") as scenario:
            request_id, format_id = scenario.api.create_demo_ebook_request()
            malformed = scenario.api.upload_manual_epub(request_id, format_id, invalid_epub(), "malformed.epub")
            if malformed.status not in (200, 400):
                raise AssertionError(f"Malformed EPUB returned unexpected HTTP {malformed.status}: {malformed.body!r}")
            if malformed.status == 200 and isinstance(malformed.body, dict):
                malformed_asset = _find_asset(scenario.api.list_assets(), malformed.body.get("mediaAssetId"))
                if malformed_asset.get("storageState") == "Trusted":
                    raise AssertionError("Malformed EPUB reached trusted storage.")

            mismatched = scenario.api.upload_manual_epub(
                request_id, format_id, identity_mismatched_epub(), "identity-mismatched.epub"
            )
            if mismatched.status != 200 or not isinstance(mismatched.body, dict):
                raise AssertionError(f"Identity-mismatched EPUB did not reach security evaluation: {mismatched!r}")
            mismatch_asset_id = mismatched.body.get("mediaAssetId")
            mismatch_asset = _find_asset(scenario.api.list_assets(), mismatch_asset_id)
            mismatch_evaluation = _require_evaluation(mismatch_asset)
            # Identity mismatch is tracked on storageState, not evaluation.status: a
            # clean scan proves the file is safe, not that it's the requested book
            # (see ApprovalService.ApproveCoreAsync and the Manual V1 workflow in
            # docs/02-domain-workflows.md, which treats them as separate branches).
            if mismatch_asset.get("storageState") != "Unmatched":
                raise AssertionError(
                    "Identity-mismatched EPUB did not land in the Unmatched security "
                    f"state: {mismatch_asset.get('storageState')!r}."
                )
            if mismatch_evaluation.get("status") != "Passed":
                raise AssertionError(
                    "Identity-mismatched EPUB's clean scan was not recorded as Passed "
                    f"before identity verification held it: {mismatch_evaluation.get('status')!r}."
                )
            queue = scenario.api.publishing_queue()
            if queue.get("libraryImports") or queue.get("deliveries"):
                raise AssertionError("Rejected or identity-mismatched EPUB created a destination publication record.")
            return {
                "malformed_status": malformed.status,
                "mismatched_asset_id": mismatch_asset_id,
                "mismatched_evaluation": mismatch_evaluation.get("status"),
            }

    _run(ctx, "SEC-04", operation)


def _find_asset(assets: list[dict[str, Any]], asset_id: object) -> dict[str, Any]:
    if not isinstance(asset_id, str):
        raise AssertionError("Upload response did not contain a media asset id.")
    asset = next((item for item in assets if item.get("assetId") == asset_id), None)
    if asset is None:
        raise AssertionError("Uploaded asset was absent from the administrative security queue.")
    return asset


def _find_library_import(queue: dict[str, Any], request_id: str) -> dict[str, Any] | None:
    imports = queue.get("libraryImports")
    if not isinstance(imports, list):
        raise AssertionError("Publishing queue did not contain library imports.")
    return next((item for item in imports if item.get("requestId") == request_id), None)


def _poll_library_import(api, request_id: str, *, timeout_seconds: float) -> dict[str, Any] | None:
    deadline = time.monotonic() + timeout_seconds
    while True:
        library_import = _find_library_import(api.publishing_queue(), request_id)
        if library_import is not None and library_import.get("status") == "Available":
            return library_import
        if time.monotonic() >= deadline:
            return None
        time.sleep(2)


def _require_evaluation(asset: dict[str, Any]) -> dict[str, Any]:
    evaluation = asset.get("latestEvaluation")
    if not isinstance(evaluation, dict):
        raise AssertionError("Uploaded asset did not retain security evaluation evidence.")
    return evaluation


def _require_scan_status(evaluation: dict[str, Any], expected: str) -> None:
    scans = evaluation.get("scanResults")
    if not isinstance(scans, list) or not any(
        isinstance(scan, dict) and scan.get("scannerId") == "clamav" and scan.get("status") == expected
        for scan in scans
    ):
        raise AssertionError(f"No ClamAV scan result reported {expected!r}.")
