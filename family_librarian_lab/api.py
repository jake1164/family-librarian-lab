"""Thin cookie-authenticated HTTP client for Family Librarian's public API."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from http.cookiejar import CookieJar
from typing import Any
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import HTTPCookieProcessor, Request, build_opener


@dataclass(frozen=True, slots=True)
class ApiResponse:
    status: int
    body: Any


class FamilyLibrarianApi:
    """Exercise the deployed host exactly as a cookie-authenticated browser does."""

    def __init__(self, base_url: str) -> None:
        self._base_url = base_url.rstrip("/")
        self._opener = build_opener(HTTPCookieProcessor(CookieJar()))
        self._csrf_token: str | None = None
        self.trace: list[dict[str, object]] = []

    def authenticate(self, email: str, password: str) -> dict[str, Any]:
        response = self._request(
            "POST",
            "/api/auth/login",
            json_body={"email": email, "password": password, "rememberMe": False},
        )
        _require_status(response, 204, "bootstrap administrator login")
        token = self._request("GET", "/api/v1/antiforgery/token")
        _require_status(token, 200, "anti-forgery token")
        self._csrf_token = _object(token.body, "anti-forgery token")["token"]
        return self.me()

    def me(self) -> dict[str, Any]:
        response = self._request("GET", "/api/v1/me")
        _require_status(response, 200, "current user")
        return _object(response.body, "current user")

    def list_accounts(self) -> list[dict[str, Any]]:
        response = self._request("GET", "/api/v1/admin/accounts/")
        _require_status(response, 200, "accounts")
        return _list_field(response.body, "accounts", "accounts")

    def list_requests(self) -> list[dict[str, Any]]:
        response = self._request("GET", "/api/v1/admin/requests/")
        _require_status(response, 200, "admin requests")
        return _list_field(response.body, "requests", "admin requests")

    def admin_request(self, request_id: str) -> dict[str, Any]:
        response = self._request("GET", f"/api/v1/admin/requests/{request_id}")
        _require_status(response, 200, "admin request")
        return _object(response.body, "admin request")

    def admin_transition_request(
        self, request_id: str, status: str, *, expected_version: int, reason: str | None = None
    ) -> ApiResponse:
        """Drives BookRequestService.AdminTransitionAsync directly, the
        endpoint behind the admin UI's status-change actions. Returns the
        raw response (not an auto-raised assertion) because a caller proving
        a stale expected_version needs to see the rejection, the same way
        set_smtp_enabled() does.

        Unlike every other admin-picked transition, `status="Available"` is
        real and allowed here even though the admin UI never offers it as a
        button: RequestStatusTransitions.IsAllowed() -- the only gate this
        endpoint actually enforces -- permits PendingAcquisition/NeedsReview
        -> Available directly; BookRequestService's AdminTransitions array
        (confirmed against real code) is a UI-suggestion list, not an
        authorization check. Available is normally only ever reached
        automatically via BookRequest.MarkFormatAvailable once every
        requested format is delivered, but nothing stops an administrator
        from forcing it through this endpoint, which is exactly what makes
        it usable here to reach the Available branch of
        BookRequestService.AdminTransitionAsync's notification/outbound-
        communication logic without driving the full upload/CWA-import
        pipeline CWA-L-02 uses."""
        return self._request(
            "POST",
            f"/api/v1/admin/requests/{request_id}/transitions",
            json_body={"status": status, "reason": reason, "expectedVersion": expected_version},
        )

    def list_assets(self) -> list[dict[str, Any]]:
        response = self._request("GET", "/api/v1/admin/media-assets/")
        _require_status(response, 200, "media assets")
        return _list_field(response.body, "assets", "media assets")

    def list_recent_assets(self, limit: int = 100) -> list[dict[str, Any]]:
        """Every recent asset in any state. Unlike `list_assets`, this includes destroyed (malware) assets, whose
        security evidence stays visible here after their bytes are gone."""
        response = self._request("GET", f"/api/v1/admin/media-assets/recent?limit={limit}")
        _require_status(response, 200, "recent media assets")
        return _list_field(response.body, "assets", "recent media assets")

    def publishing_queue(self) -> dict[str, Any]:
        """Every publishing record, finished or not, newest first.

        The host's /queue lists only unresolved work and pages finished records under /history. Cases need both,
        including the ones asserting that nothing was recorded at all. A host that predates /history returns
        everything from /queue.
        """
        response = self._request("GET", "/api/v1/admin/publishing/queue")
        _require_status(response, 200, "publishing queue")
        records = {
            name: {row["id"]: row for row in _list_field(response.body, name, "publishing queue")}
            for name in ("libraryImports", "deliveries", "deliveryAttempts")
        }

        # Read history second, so work that finishes between the two reads is seen with its final status.
        page = 1
        while True:
            response = self._request("GET", f"/api/v1/admin/publishing/history?page={page}&pageSize=100")
            _require_status(response, 200, "publishing history")
            history = _object(response.body, "publishing history")
            # Such a host answers an unknown path with the web app's HTML page, not a 404.
            if page == 1 and "non_json_bytes" in history:
                break
            items = _list_field(history, "items", "publishing history")
            for item in items:
                for name, row in (("libraryImports", item.get("libraryImport")),
                                  ("deliveries", item.get("delivery")),
                                  ("deliveryAttempts", item.get("deliveryAttempt")),
                                  *(("deliveryAttempts", attempt) for attempt in item.get("attempts") or [])):
                    if row is not None:
                        records[name][row["id"]] = row
            if not items or page * history["pageSize"] >= history["totalCount"]:
                break
            page += 1

        return {name: sorted(rows.values(), key=lambda row: row.get("createdAtUtc") or "", reverse=True)
                for name, rows in records.items()}

    def recheck_delivery(self, delivery_id: str) -> None:
        """Audiobookshelf deliveries have no background verification hosted
        service (unlike CWA's CwaVerificationHostedService) -- a delivery
        left Verifying after its one synchronous check stays there until
        this is called explicitly."""
        response = self._request("POST", f"/api/v1/admin/publishing/deliveries/{delivery_id}/recheck")
        _require_status(response, 204, "delivery recheck")

    def recheck_library_import(self, library_import_id: str) -> None:
        response = self._request("POST", f"/api/v1/admin/publishing/library-imports/{library_import_id}/recheck")
        _require_status(response, 204, "library-import recheck")

    def cwa_settings(self) -> dict[str, Any]:
        response = self._request("GET", "/api/v1/admin/publishing/cwa/")
        _require_status(response, 200, "CWA settings")
        return _object(response.body, "CWA settings")

    def test_cwa_ingest(self, request: dict[str, object]) -> dict[str, Any]:
        response = self._request("POST", "/api/v1/admin/publishing/cwa/test-ingest", json_body=request)
        _require_status(response, 200, "CWA ingest probe")
        return _object(response.body, "CWA ingest probe")

    def set_cwa_sftp_private_key(self, private_key: str) -> dict[str, Any]:
        response = self._request(
            "PUT", "/api/v1/admin/publishing/cwa/sftp-key", json_body={"value": private_key}
        )
        _require_status(response, 200, "CWA SFTP private key")
        return _object(response.body, "CWA settings")

    def set_cwa_sftp_password(self, password: str) -> dict[str, Any]:
        response = self._request(
            "PUT", "/api/v1/admin/publishing/cwa/sftp-password", json_body={"value": password}
        )
        _require_status(response, 200, "CWA SFTP password")
        return _object(response.body, "CWA settings")

    def test_cwa_opds(self, request: dict[str, object]) -> dict[str, Any]:
        response = self._request("POST", "/api/v1/admin/publishing/cwa/test-opds", json_body=request)
        _require_status(response, 200, "CWA OPDS probe")
        return _object(response.body, "CWA OPDS probe")

    def test_cwa(self) -> dict[str, Any]:
        """Tests the *saved* CWA configuration (ingest + OPDS combined) and
        records the result on the settings row. Enabling CWA requires a pass
        for the currently saved configuration (docs/01 §12.1.1); when none is
        recorded, the enable request runs this same test itself.
        Unlike test_cwa_ingest()/test_cwa_opds(), this takes no request body --
        it always tests what's already saved, never a draft/candidate config."""
        response = self._request("POST", "/api/v1/admin/publishing/cwa/test", json_body={})
        _require_status(response, 200, "CWA connection test")
        return _object(response.body, "CWA connection test")

    def audiobookshelf_settings(self) -> dict[str, Any]:
        response = self._request("GET", "/api/v1/admin/publishing/audiobookshelf/")
        _require_status(response, 200, "Audiobookshelf settings")
        return _object(response.body, "Audiobookshelf settings")

    def test_audiobookshelf(self, request: dict[str, object]) -> dict[str, Any]:
        response = self._request("POST", "/api/v1/admin/publishing/audiobookshelf/test", json_body=request)
        _require_status(response, 200, "Audiobookshelf connection probe")
        return _object(response.body, "Audiobookshelf connection probe")

    def discover_audiobookshelf_libraries(self, request: dict[str, object]) -> dict[str, Any]:
        response = self._request("POST", "/api/v1/admin/publishing/audiobookshelf/libraries", json_body=request)
        _require_status(response, 200, "Audiobookshelf library discovery")
        return _object(response.body, "Audiobookshelf library discovery")

    def smtp_settings(self) -> dict[str, Any]:
        response = self._request("GET", "/api/v1/admin/communications/smtp/")
        _require_status(response, 200, "SMTP settings")
        return _object(response.body, "SMTP settings")

    def set_smtp_settings(
        self,
        *,
        host: str | None,
        port: int | None,
        security_mode: str,
        username: str | None,
        from_address: str | None,
        from_name: str | None,
    ) -> dict[str, Any]:
        response = self._request(
            "PUT",
            "/api/v1/admin/communications/smtp/",
            json_body={
                "host": host,
                "port": port,
                "securityMode": security_mode,
                "username": username,
                "fromAddress": from_address,
                "fromName": from_name,
            },
        )
        _require_status(response, 200, "SMTP settings")
        return _object(response.body, "SMTP settings")

    def set_smtp_password(self, password: str) -> dict[str, Any]:
        response = self._request(
            "PUT", "/api/v1/admin/communications/smtp/password", json_body={"password": password}
        )
        _require_status(response, 200, "SMTP password")
        return _object(response.body, "SMTP settings")

    def clear_smtp_password(self) -> dict[str, Any]:
        response = self._request("DELETE", "/api/v1/admin/communications/smtp/password")
        _require_status(response, 200, "SMTP password clear")
        return _object(response.body, "SMTP settings")

    def set_smtp_enabled(self, enabled: bool) -> ApiResponse:
        """Returns the raw response because enabling can legitimately return a
        validation-problem 400. SMTP needs a passing test of the *currently
        saved* settings; when none is recorded, SetEnabledAsync sends one to
        the signed-in administrator's address and refuses if it fails
        (SMTP-02), so a caller proving that rejection needs the raw response,
        not an auto-raised assertion."""
        return self._request("PUT", "/api/v1/admin/communications/smtp/enabled", json_body={"enabled": enabled})

    def send_smtp_test(
        self,
        recipient_address: str,
        *,
        host: str | None = None,
        port: int | None = None,
        security_mode: str = "StartTls",
        username: str | None = None,
        password: str | None = None,
        from_address: str | None = None,
        from_name: str | None = None,
    ) -> dict[str, Any]:
        """Always HTTP 200 for a well-formed request, whether or not the SMTP
        transport itself succeeded -- SmtpSettingsEndpoints.SendTestAsync
        only returns a non-200 for a request-validation failure (e.g. a
        malformed recipient address, or a missing/invalid securityMode). The
        real transport outcome is the `succeeded`/`message` fields on the
        returned object; the caller decides what a failed `succeeded` means
        for its own scenario, the same way test_cwa_ingest()/
        test_audiobookshelf() already work.

        Unlike CWA/ABS's connection probes, this tests the *draft* values
        passed here, not whatever is already persisted (SmtpSettingsService.
        SendTestAsync's own remarks) -- host/port/securityMode/username/
        fromAddress/fromName have no fallback and must be supplied on every
        call; `password` is the one exception, falling back to the currently
        saved password when left None, so a caller that already saved a
        password via set_smtp_password() need not resend it here. The result
        is recorded only when the tested values match the saved ones.
        """
        response = self._request(
            "POST",
            "/api/v1/admin/communications/smtp/test",
            json_body={
                "recipientAddress": recipient_address,
                "host": host,
                "port": port,
                "securityMode": security_mode,
                "username": username,
                "password": password,
                "fromAddress": from_address,
                "fromName": from_name,
            },
        )
        _require_status(response, 200, "SMTP test send")
        return _object(response.body, "SMTP test send")

    def configure_smtp(
        self,
        *,
        host: str,
        port: int,
        username: str | None,
        password: str | None,
        from_address: str,
        from_name: str,
        security_mode: str = "StartTls",
    ) -> dict[str, Any]:
        """One-shot SMTP setup for suites that only need it working, mirroring
        configure_cwa_local()/configure_audiobookshelf(): save settings, save
        the password, prove a real test send against the saved config, then
        enable. Enabling would run that test itself (SMTP-02), but testing
        first reports a broken setup clearly and keeps the probe at a
        fixture address. The probe email itself lands in Mailpit, so a
        caller that wants a clean inbox for its own assertions should
        `scenario.smtp_client.clear()` after calling this, not before."""
        self.set_smtp_settings(
            host=host,
            port=port,
            security_mode=security_mode,
            username=username,
            from_address=from_address,
            from_name=from_name,
        )
        if password is not None:
            self.set_smtp_password(password)

        probe = self.send_smtp_test(
            f"smtp-configure-probe-{uuid.uuid4().hex}@example.test",
            host=host,
            port=port,
            security_mode=security_mode,
            username=username,
            from_address=from_address,
            from_name=from_name,
        )
        if not probe.get("succeeded"):
            raise AssertionError(f"SMTP test send did not succeed before enabling: {probe!r}")

        enabled = self._request("PUT", "/api/v1/admin/communications/smtp/enabled", json_body={"enabled": True})
        _require_status(enabled, 200, "SMTP enable")
        return self.smtp_settings()

    def matrix_settings(self) -> dict[str, Any]:
        response = self._request("GET", "/api/v1/admin/communications/matrix/")
        _require_status(response, 200, "Matrix settings")
        return _object(response.body, "Matrix settings")

    def set_matrix_settings(self, *, homeserver_url: str | None, bot_user_id: str | None) -> dict[str, Any]:
        response = self._request(
            "PUT",
            "/api/v1/admin/communications/matrix/",
            json_body={"homeserverUrl": homeserver_url, "botUserId": bot_user_id},
        )
        _require_status(response, 200, "Matrix settings")
        return _object(response.body, "Matrix settings")

    def set_matrix_access_token(self, access_token: str) -> dict[str, Any]:
        response = self._request(
            "PUT", "/api/v1/admin/communications/matrix/access-token", json_body={"accessToken": access_token}
        )
        _require_status(response, 200, "Matrix access token")
        return _object(response.body, "Matrix settings")

    def clear_matrix_access_token(self) -> dict[str, Any]:
        response = self._request("DELETE", "/api/v1/admin/communications/matrix/access-token")
        _require_status(response, 200, "Matrix access token clear")
        return _object(response.body, "Matrix settings")

    def set_matrix_enabled(self, enabled: bool) -> ApiResponse:
        """Like set_smtp_enabled(), this can legitimately return a
        validation-problem 400 -- MatrixSettingsService.SetEnabledAsync tests
        the saved connection when no pass is recorded and refuses if it
        fails -- so a caller proving that rejection needs the raw response,
        not an auto-raised assertion."""
        return self._request("PUT", "/api/v1/admin/communications/matrix/enabled", json_body={"enabled": enabled})

    def send_matrix_test(
        self, *, homeserver_url: str | None = None, bot_user_id: str | None = None, access_token: str | None = None
    ) -> dict[str, Any]:
        """Tests the given draft values, falling back to whatever is already
        saved for any field left None -- MatrixSettingsEndpoints.SendTestAsync's
        own contract, the same "draft overrides, no fallback needed for a
        plain re-test of the saved config" shape as send_smtp_test(), except
        here every field (not just password) has a real saved fallback."""
        response = self._request(
            "POST",
            "/api/v1/admin/communications/matrix/test",
            json_body={"homeserverUrl": homeserver_url, "botUserId": bot_user_id, "accessToken": access_token},
        )
        _require_status(response, 200, "Matrix test")
        return _object(response.body, "Matrix test")

    def configure_matrix(self, *, homeserver_url: str, bot_user_id: str, access_token: str) -> dict[str, Any]:
        """One-shot Matrix admin setup mirroring configure_smtp(): save
        settings, save the bot's access token, prove a real connection test
        against the saved config, then enable. Enabling would run that test
        itself; testing first reports a broken setup clearly."""
        self.set_matrix_settings(homeserver_url=homeserver_url, bot_user_id=bot_user_id)
        self.set_matrix_access_token(access_token)

        probe = self.send_matrix_test()
        if not probe.get("succeeded"):
            raise AssertionError(f"Matrix test did not succeed before enabling: {probe!r}")

        enabled = self._request("PUT", "/api/v1/admin/communications/matrix/enabled", json_body={"enabled": True})
        _require_status(enabled, 200, "Matrix enable")
        return self.matrix_settings()

    def metadata_providers(self) -> list[dict[str, Any]]:
        response = self._request("GET", "/api/v1/admin/integrations/metadata/")
        _require_status(response, 200, "metadata provider prerequisites")
        return _list_field(response.body, "providers", "metadata provider prerequisites")

    def set_metadata_credential(self, provider_id: str, credential: str) -> ApiResponse:
        """Store a metadata provider's API key or token (``PUT .../integrations/metadata/{id}/credential``)."""
        return self._request(
            "PUT", f"/api/v1/admin/integrations/metadata/{provider_id}/credential", json_body={"credential": credential}
        )

    def release_provider_downloads(self) -> dict[str, Any]:
        """Ask Family Librarian to have every provider cancel running downloads and delete every job's staged files
        (``POST /api/v1/admin/external-providers/release-downloads``). Returns ``{cancelled, released, failed}``."""
        response = self._request("POST", "/api/v1/admin/external-providers/release-downloads", data=b"")
        if response.status in (404, 405):
            # An older build has no such route (the unknown path falls through to the web client, which answers 405).
            raise AssertionError(
                "the running Family Librarian predates this feature; run './lab up --refresh' to deploy the current "
                "build, then reset again"
            )
        _require_status(response, 200, "release provider downloads")
        return _object(response.body, "release provider downloads")

    def configure_model_gateway(
        self, *, endpoint_url: str, api_key: str | None, roles: list[dict[str, Any]], allow_model_hold_release: bool = False
    ) -> dict[str, Any]:
        """Save the AI endpoint and every role, store the key (if any), then enable the gateway. Local-only:
        cloud stays off, and limits are left at Family Librarian's own defaults."""
        saved = self._request(
            "PUT",
            "/api/v1/admin/model-gateway/",
            json_body={"endpointUrl": endpoint_url, "allowCloud": False, "roles": roles,
                       "allowModelHoldRelease": allow_model_hold_release},
        )
        _require_status(saved, 200, "Model gateway settings")
        if api_key:
            keyed = self._request("PUT", "/api/v1/admin/model-gateway/api-key", json_body={"apiKey": api_key})
            _require_status(keyed, 200, "Model gateway API key")
        enabled = self._request("PUT", "/api/v1/admin/model-gateway/enabled", json_body={"enabled": True})
        _require_status(enabled, 200, "Model gateway enable")
        return _object(enabled.body, "Model gateway settings")

    def set_model_hold_release(self, allow: bool) -> ApiResponse:
        """Change the explicit release permission through the administrator-only audited settings endpoint."""
        current = self._request("GET", "/api/v1/admin/model-gateway/")
        _require_status(current, 200, "Model gateway settings")
        value = _object(current.body, "Model gateway settings")
        return self._request("PUT", "/api/v1/admin/model-gateway/", json_body={
            "endpointUrl": value.get("endpointUrl"), "allowCloud": value.get("allowCloud", False),
            "roles": value.get("roles", []), "allowModelHoldRelease": allow,
        })

    def matrix_link_status(self) -> dict[str, Any]:
        """Household member's own Matrix identity link state -- call on a
        *reader's* FamilyLibrarianApi instance (create_reader()/ensure_reader()),
        never the admin's; MatrixIdentityLinkEndpoints requires only plain
        authentication, not the Admin policy."""
        response = self._request("GET", "/api/v1/me/communications/matrix/")
        _require_status(response, 200, "Matrix link status")
        return _object(response.body, "Matrix link status")

    def request_matrix_link(self, matrix_user_id: str) -> dict[str, Any]:
        """Triggers the bot to DM `matrix_user_id` a one-time verification
        code -- call on a reader instance, same as matrix_link_status()."""
        response = self._request(
            "POST", "/api/v1/me/communications/matrix/", json_body={"matrixUserId": matrix_user_id}
        )
        _require_status(response, 200, "Matrix link request")
        return _object(response.body, "Matrix link status")

    def unlink_matrix(self) -> dict[str, Any]:
        response = self._request("DELETE", "/api/v1/me/communications/matrix/")
        _require_status(response, 200, "Matrix unlink")
        return _object(response.body, "Matrix link status")

    # -- acquisition limits -----------------------------------------------

    def turn_off_default_request_quotas(self) -> bool:
        """Admin: turn off the household and per-account request quotas, leaving every other limit alone.
        Changes nothing, and returns False, when someone has saved their own limits (so a hand-tested
        deployment keeps them) or when the product under test predates acquisition limits."""
        path = "/api/v1/admin/acquisition/limits"
        current = self._request("GET", path)
        # An older product has no such route: an unmatched read answers 404, or 200 with the web client's page.
        if current.status in (404, 405) or (
                current.status == 200 and not (isinstance(current.body, dict) and "values" in current.body)):
            return False
        _require_status(current, 200, "acquisition limits")
        if current.body["isCustomized"]:
            return False
        values = dict(current.body["values"])
        for quota in ("globalQuota", "userQuota"):
            values[quota] = {**values[quota], "unlimited": True, "limit": 0}
        saved = self._request("PUT", path, json_body={"values": values, "timeZoneId": current.body["timeZoneId"]})
        _require_status(saved, 200, "turn off daily request quotas")
        return True

    # -- first-time setup -------------------------------------------------

    def set_kindle_guidance(self, *, sender_address: str | None, amazon_store: str | None = None) -> bool:
        """Admin: the sender family members are told to approve, and the Amazon store their links open.
        False when the product under test predates setup guidance."""
        return self._put_setup_guidance(
            "kindle", {"kindleSenderAddress": sender_address, "amazonStore": amazon_store}
        )

    def set_messaging_guidance(
        self,
        *,
        server_name: str | None = None,
        sign_in_instructions: str | None = None,
        help_url: str | None = None,
        web_app_url: str | None = None,
    ) -> bool:
        """Admin: how family members sign in to messaging. A blank server name means the bot ID's server."""
        return self._put_setup_guidance(
            "messaging",
            {
                "serverName": server_name,
                "signInInstructions": sign_in_instructions,
                "helpUrl": help_url,
                "webAppUrl": web_app_url,
            },
        )

    def set_show_element_help(self, enabled: bool) -> bool:
        return self._put_setup_guidance("messaging/element-help", {"enabled": enabled})

    def _put_setup_guidance(self, section: str, body: dict[str, object]) -> bool:
        response = self._request("PUT", f"/api/v1/admin/setup-guidance/{section}", json_body=body)
        # An older product has no such route: an unmatched write answers 404 or 405.
        if response.status in (404, 405):
            return False
        _require_status(response, 200, f"setup guidance ({section})")
        return True

    def my_setup(self) -> dict[str, Any]:
        """The signed-in account's own setup overview -- call on a reader's instance."""
        response = self._request("GET", "/api/v1/me/setup/")
        _require_status(response, 200, "setup overview")
        return _object(response.body, "setup overview")

    def mark_setup_seen(self) -> None:
        response = self._request("POST", "/api/v1/me/setup/seen")
        _require_status(response, 204, "setup seen")

    def skip_setup_steps(self, steps: list[str]) -> None:
        response = self._request("POST", "/api/v1/me/setup/skipped", json_body={"steps": steps})
        _require_status(response, 204, "setup skip")

    def create_reader(self, email: str, password: str) -> "FamilyLibrarianApi":
        """Provision a member with an independent cookie jar; never trace credentials."""
        invitation = self._request("POST", "/api/v1/admin/invitations/",
                                   json_body={"email": email, "asAdmin": False})
        _require_status(invitation, 200, "member invitation")
        reader = FamilyLibrarianApi(self._base_url)
        reader.trace = self.trace
        redeemed = reader._request("POST", "/api/v1/invitations/redeem", json_body={
            "token": _required_string(_object(invitation.body, "invitation"), "token", "invitation"),
            "displayName": email.split("@")[0], "password": password,
        })
        _require_status(redeemed, 204, "member redemption")
        reader.authenticate(email, password)
        return reader

    def ensure_reader(self, email: str, password: str) -> "FamilyLibrarianApi":
        """Idempotent create_reader() for manual `up`/`down` reuse across a
        persisted database (unlike every automated scenario's always-fresh
        one) -- re-inviting an address that's already registered 400s, so
        this logs straight in with the same fixed password instead when the
        account already exists."""
        existing = any(account.get("email") == email for account in self.list_accounts())
        if not existing:
            return self.create_reader(email, password)
        reader = FamilyLibrarianApi(self._base_url)
        reader.trace = self.trace
        reader.authenticate(email, password)
        return reader

    def create_request(self, work_id: str, formats: list[str], *, note: str | None = None,
                       version_kind: str | None = None, version_details: str | None = None) -> ApiResponse:
        return self._request("POST", "/api/v1/requests/", json_body={
            "workId": work_id, "formats": formats, "note": note,
            "confirmDuplicate": False, "confirmOwned": False,
            "versionKind": version_kind, "versionDetails": version_details,
        })

    def my_requests(self) -> dict[str, Any]:
        response = self._request("GET", "/api/v1/me/requests")
        _require_status(response, 200, "member requests")
        return _object(response.body, "member requests")

    def withdraw_request(self, request_id: str) -> ApiResponse:
        return self._request("POST", f"/api/v1/requests/{request_id}/transitions",
                             json_body={"status": "Cancelled", "reason": None})

    def recheck_requests(self) -> ApiResponse:
        return self._request("POST", "/api/v1/admin/requests/recheck", json_body={})

    def resolve_needs_review(
        self,
        request_id: str,
        *,
        candidate_id: str | None = None,
        expected_version: int | None = None,
        always_accept: bool = False,
    ) -> ApiResponse:
        """SELFSERV-1: resolve a "PreferenceAmbiguity" review as the caller's
        own authenticated user -- pass `candidate_id` to accept it ("get it
        anyway"), or omit it to decline every candidate ("keep looking")."""
        return self._request("POST", f"/api/v1/requests/{request_id}/needs-review/resolve", json_body={
            "candidateId": candidate_id, "expectedVersion": expected_version, "alwaysAccept": always_accept,
        })

    def admin_resolve_needs_review(
        self, request_id: str, *, candidate_id: str | None = None, expected_version: int | None = None
    ) -> ApiResponse:
        """Admin counterpart of `resolve_needs_review` -- additive, not exclusive, per SELFSERV-1."""
        return self._request("POST", f"/api/v1/admin/requests/{request_id}/needs-review/resolve", json_body={
            "candidateId": candidate_id, "expectedVersion": expected_version,
        })

    def notifications(self) -> list[dict[str, Any]]:
        response = self._request("GET", "/api/v1/notifications/")
        _require_status(response, 200, "notifications")
        return _list_field(response.body, "notifications", "notifications")

    def acquisition_preferences(self) -> list[dict[str, Any]]:
        """The caller's own saved "always accept" choices (Phase 5c)."""
        response = self._request("GET", "/api/v1/me/acquisition-preferences/")
        _require_status(response, 200, "acquisition preferences")
        if not isinstance(response.body, list):
            raise AssertionError("Acquisition preferences did not return a list.")
        return response.body

    def provider_attempts(self, request_id: str) -> list[dict[str, Any]]:
        response = self._request("GET", f"/api/v1/admin/requests/{request_id}/provider-attempts")
        _require_status(response, 200, "provider attempts")
        if not isinstance(response.body, list):
            raise AssertionError("Provider attempts did not return a list.")
        return response.body

    def create_demo_ebook_request(self, *, slug: str = "the-hobbit") -> tuple[str, str]:
        return self.create_demo_request("Ebook", slug=slug)

    def create_demo_audiobook_request(self) -> tuple[str, str]:
        return self.create_demo_request("Audiobook")

    def create_demo_request(self, media_type: str, *, slug: str = "the-hobbit") -> tuple[str, str]:
        work_id = self.resolve_demo_work(slug)
        created = self.create_request(work_id, [media_type])
        _require_status(created, 201, f"{media_type.lower()} request creation")
        request = _object(created.body, "created request")
        formats = request.get("formats")
        if not isinstance(formats, list):
            raise AssertionError("Created request did not contain formats.")
        format_id = next(
            (item.get("formatId") for item in formats if isinstance(item, dict) and item.get("mediaType") == media_type),
            None,
        )
        if not isinstance(format_id, str):
            raise AssertionError(f"Created request did not contain a {media_type} format.")
        return _required_string(request, "id", "created request"), format_id

    def resolve_demo_work(self, slug: str = "the-hobbit") -> str:
        """Resolve one of DemoBookMetadataProvider's fixed catalog entries
        into a real Work. `slug` defaults to "the-hobbit" (every other
        existing suite's target) -- the gutenberg suite uses
        "project-hail-mary" instead so its Gutenberg-catalog fixtures (built
        with a matching title/author) don't share a Work with unrelated
        suites."""
        work = self._request("POST", f"/api/v1/catalog/candidates/demo/{slug}/resolve", data=b"")
        _require_status(work, (200, 201), "demo catalog work resolution")
        return _required_string(_object(work.body, "catalog work"), "id", "catalog work")

    def catalog_work(self, work_id: str) -> dict[str, Any]:
        response = self._request("GET", f"/api/v1/catalog/works/{work_id}")
        _require_status(response, 200, "catalog work")
        return _object(response.body, "catalog work")

    def resolve_candidate(self, provider_id: str, external_id: str) -> str:
        """Resolve a provider's candidate into a Work by its stable identity (no search), returning the work id."""
        work = self._request(
            "POST", f"/api/v1/catalog/candidates/{quote(provider_id, safe='')}/{quote(external_id, safe='')}/resolve",
            data=b"",
        )
        _require_status(work, (200, 201), "catalog candidate resolution")
        return _required_string(_object(work.body, "catalog work"), "id", "catalog work")

    def request_formats(self) -> dict[str, Any]:
        """Which media types the host will take requests for right now, and the reason when it will not."""
        response = self._request("GET", "/api/v1/catalog/request-formats")
        _require_status(response, 200, "request formats")
        return _object(response.body, "request formats")

    def list_external_providers(self) -> list[dict[str, Any]]:
        response = self._request("GET", "/api/v1/admin/external-providers/")
        _require_status(response, 200, "external providers")
        if not isinstance(response.body, list):
            raise AssertionError("External providers did not return a list.")
        return response.body

    def fulfillment_options(self, work_id: str) -> dict[str, Any]:
        response = self._request("GET", f"/api/v1/catalog/works/{work_id}/fulfillment-options")
        _require_status(response, 200, "work fulfillment options")
        return _object(response.body, "work fulfillment options")

    def gutenberg_status(self) -> dict[str, Any]:
        response = self._request("GET", "/api/v1/admin/gutenberg/status")
        _require_status(response, 200, "gutenberg catalog status")
        return _object(response.body, "gutenberg catalog status")

    def gutenberg_sync(self) -> ApiResponse:
        """Trigger a Gutenberg catalog sync (incremental if the catalog is
        already ready, full otherwise -- GutenbergCatalogEndpoints' own
        rule). 202 once queued (older builds ran it in the request and
        answered 200, or 502 on failure); 409 if one is already in progress.
        Callers poll gutenberg_status() for the outcome."""
        return self._request("POST", "/api/v1/admin/gutenberg/sync", data=b"")

    def gutenberg_purge(self) -> ApiResponse:
        return self._request("DELETE", "/api/v1/admin/gutenberg/catalog")

    def set_provider_enabled(self, provider_id: str, enabled: bool) -> ApiResponse:
        """GutenbergProvider.FindDirectAcquisitionsAsync (and every other
        IAutomaticDirectAcquisitionProvider) checks `ProviderState.IsUsable`
        before ever searching -- a synced catalog with real matching data
        still returns zero fulfillment options until this is called, same
        registered/enabled gate CWA/ABS destinations already need
        (confirmed against real code: GutenbergProvider.cs's
        FindDirectAcquisitionsAsync)."""
        return self._request(
            "PUT", f"/api/v1/admin/integrations/metadata/{provider_id}/enabled", json_body={"enabled": enabled}
        )

    def create_external_provider(self, provider_id: str, display_name: str, base_url: str) -> dict[str, Any]:
        """Register an admin-added external provider row (ExternalProviderEndpoints.
        CreateExternalProviderAsync) -- distinct from the hardcoded metadata-provider
        allowlist `set_provider_enabled` toggles above. Returns the parsed
        ExternalProviderResponse, whose `id` (a Guid) is what
        `set_external_provider_enabled`/`test_external_provider` key off."""
        response = self._request(
            "POST", "/api/v1/admin/external-providers/",
            json_body={"providerId": provider_id, "displayName": display_name, "baseUrl": base_url},
        )
        _require_status(response, (200, 201), "external provider registration")
        return _object(response.body, "external provider")

    def set_external_provider_api_key(self, external_provider_id: str, api_key: str) -> ApiResponse:
        """Set the bearer token FL sends as `Authorization: Bearer <api_key>` on
        every protocol route to this provider. Needed for any real provider
        that checks that header (unlike the sample fixture, which needs no
        key at all -- see EXTERNAL_PROVIDER_* in clients.py)."""
        return self._request(
            "PUT", f"/api/v1/admin/external-providers/{external_provider_id}/api-key",
            json_body={"apiKey": api_key},
        )

    def set_external_provider_enabled(self, external_provider_id: str, enabled: bool) -> ApiResponse:
        return self._request(
            "PUT", f"/api/v1/admin/external-providers/{external_provider_id}/enabled",
            json_body={"enabled": enabled},
        )

    def set_external_provider_recheck_schedule(self, external_provider_id: str, schedule: str) -> ApiResponse:
        return self._request(
            "PUT", f"/api/v1/admin/external-providers/{external_provider_id}/recheck-schedule",
            json_body={"recheckSchedule": schedule},
        )

    def set_external_provider_attempt_limit(self, external_provider_id: str, limit: int) -> ApiResponse:
        return self._request(
            "PUT", f"/api/v1/admin/external-providers/{external_provider_id}/automatic-attempt-limit",
            json_body={"limit": limit},
        )

    def set_external_provider_confidence(
        self, external_provider_id: str, level: str, ebook: str | None, audiobook: str | None
    ) -> ApiResponse:
        return self._request(
            "PUT", f"/api/v1/admin/external-providers/{external_provider_id}/confidence-level",
            json_body={"level": level, "ebook": ebook, "audiobook": audiobook},
        )

    def test_external_provider(self, external_provider_id: str) -> dict[str, Any]:
        """Drives ExternalProviderAdminService.TestConnectionAsync for real --
        fetches the fixture's manifest/health and negotiates a protocol
        version, caching the result on the provider row (CachedInstanceId/
        CachedHealthStatus/etc.) the same way the admin UI's "Test connection"
        button does."""
        response = self._request("POST", f"/api/v1/admin/external-providers/{external_provider_id}/test", data=b"")
        _require_status(response, 200, "external provider connection test")
        return _object(response.body, "external provider")

    def set_external_provider_fallback_search(
        self, external_provider_id: str, enabled: bool, grace_minutes: int
    ) -> ApiResponse:
        """The per-source "Supervised searches" switch and its inconclusive-source grace (administrator only)."""
        return self._request(
            "PUT", f"/api/v1/admin/external-providers/{external_provider_id}/fallback-search",
            json_body={"enabled": enabled, "graceMinutes": grace_minutes},
        )

    def supervised_search_now(self, request_id: str, format_id: str) -> ApiResponse:
        return self._request(
            "POST", f"/api/v1/admin/requests/{request_id}/formats/{format_id}/supervised-searches", data=b"",
            timeout=120,
        )

    def supervised_searches(self, request_id: str) -> dict[str, Any]:
        response = self._request("GET", f"/api/v1/admin/requests/{request_id}/supervised-searches")
        _require_status(response, 200, "supervised searches")
        return _object(response.body, "supervised searches")

    def provider_approvals(self, request_id: str) -> dict[str, Any]:
        """What the request's waiting provider jobs offer now, and the record of approvals so far."""
        response = self._request("GET", f"/api/v1/admin/requests/{request_id}/approvals")
        _require_status(response, 200, "provider approvals")
        return _object(response.body, "provider approvals")

    def approve_provider_copy(
        self, job_id: str, offer_id: str, action_id: str, *, confirmed: bool = True, acknowledged: bool = False
    ) -> ApiResponse:
        return self._request(
            "POST", f"/api/v1/admin/requests/provider-interactions/{job_id}/approve", timeout=60,
            json_body={"offerId": offer_id, "actionId": action_id, "confirmed": confirmed, "acknowledged": acknowledged},
        )

    def check_provider_copy(self, job_id: str) -> ApiResponse:
        return self._request(
            "POST", f"/api/v1/admin/requests/provider-interactions/{job_id}/check", data=b"", timeout=60)

    def upload_manual_epub(self, request_id: str, format_id: str, content: bytes, filename: str) -> ApiResponse:
        return self._upload_manual_file(request_id, format_id, content, filename)

    def upload_manual_audio(self, request_id: str, format_id: str, content: bytes, filename: str) -> ApiResponse:
        return self._upload_manual_file(request_id, format_id, content, filename)

    def acquire_direct(
        self, request_id: str, format_id: str, provider_id: str, provider_result_id: str,
        *, confirm_low_confidence_match: bool = False, supervised_search: bool = False,
    ) -> ApiResponse:
        """Use the same direct-acquisition route as the admin UI.

        This is deliberately separate from manual import: a multi-track
        provider result is staged by DirectAcquisitionService as one bundle,
        whereas the manual-import boundary accepts one file at a time.

        `confirm_low_confidence_match` sets the real `confirmLowConfidenceMatch`
        query parameter (AdminRequestEndpoints.AcquireDirectAsync) -- required
        for any TitleAuthor-basis candidate (no overlapping identifier), and
        also (confirmed against real code: DirectAcquisitionService.AcquireAsync
        checks both gates against the *same* flag) waives a release-policy
        concern (collection/sample/abridgement) at the same time. Pass it only
        when the match-confidence gate is the one under test.
        """
        flags = [name for name, on in (("confirmLowConfidenceMatch", confirm_low_confidence_match),
                                       ("supervisedSearch", supervised_search)) if on]
        query = "?" + "&".join(f"{name}=true" for name in flags) if flags else ""
        return self._request(
            "POST",
            f"/api/v1/admin/requests/{request_id}/formats/{format_id}/direct-acquisitions/"
            f"{quote(provider_id, safe='')}/{quote(provider_result_id, safe='')}{query}",
            data=b"",
            timeout=120,
        )

    def _upload_manual_file(self, request_id: str, format_id: str, content: bytes, filename: str) -> ApiResponse:
        boundary = f"----family-librarian-lab-{uuid.uuid4().hex}"
        payload = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode("ascii") + content + f"\r\n--{boundary}--\r\n".encode("ascii")
        return self._request(
            "POST",
            f"/api/v1/admin/requests/{request_id}/formats/{format_id}/manual-import",
            data=payload,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            # manual-import runs the real security pipeline synchronously
            # before responding (SecurityEvaluationService.EvaluateAsync is
            # awaited inline, confirmed against real code) -- a real ClamAV
            # INSTREAM scan of a large fixture on a slower/busier host can
            # exceed the default 30s. Found for real: CWA-L-04's 32MB
            # large_epub() fixture consistently hit a bare client-side
            # socket timeout ("Scenario failed unexpectedly: timed out",
            # the upload call missing entirely from api-trace.json) on a
            # shared host, never on a quieter one -- not a product bug, a
            # too-tight lab-side timeout for a deliberately large fixture.
            timeout=120,
        )

    def configure_cwa_local(
        self,
        *,
        local_ingest_path: str,
        opds_base_url: str,
        opds_username: str,
        opds_password: str,
        public_url: str | None = None,
        ereader_service_account_username: str | None = None,
        ereader_service_account_password: str | None = None,
    ) -> dict[str, Any]:
        settings = self._request(
            "PUT",
            "/api/v1/admin/publishing/cwa/",
            json_body={
                "transportMode": "Local",
                "localIngestPath": local_ingest_path,
                "sftpHost": None,
                "sftpPort": None,
                "sftpUsername": None,
                "sftpIngestPath": None,
                "sftpAuthenticationMode": "PrivateKey",
                "opdsBaseUrl": opds_base_url,
                "publicUrl": public_url,
                "opdsUsername": opds_username,
                "ereaderServiceAccountUsername": ereader_service_account_username,
            },
        )
        _require_status(settings, 200, "CWA settings")
        password = self._request(
            "PUT", "/api/v1/admin/publishing/cwa/opds-password", json_body={"value": opds_password}
        )
        _require_status(password, 200, "CWA OPDS password")

        if ereader_service_account_password is not None:
            # Credentials are independent of ingest. Newer product builds also
            # require an explicit Kindle switch and test the saved service login.
            ereader_password = self._request(
                "PUT",
                "/api/v1/admin/publishing/cwa/ereader-service-account-password",
                json_body={"value": ereader_service_account_password},
            )
            _require_status(ereader_password, 200, "CWA e-reader service account password")
            ereader_settings = _object(ereader_password.body, "CWA e-reader settings")
            if ereader_settings.get("isEreaderDeliveryEnabled") is False:
                kindle_enabled = self._request(
                    "PUT", "/api/v1/admin/publishing/cwa/kindle/enabled", json_body={"enabled": True}
                )
                _require_status(kindle_enabled, 200, "CWA Kindle enable and service sign-in test")

        # Enabling requires a passing test for this exact saved configuration
        # (docs/01 §12.1.1's enablement invariant) -- test_cwa_ingest()/
        # test_cwa_opds() above don't count, they only probe drafts. Enabling
        # would run this test itself; running it here reports a broken setup
        # clearly.
        probe = self.test_cwa()
        if not probe.get("succeeded"):
            raise AssertionError(f"CWA connection test did not succeed before enabling: {probe!r}")

        enabled = self._request(
            "PUT", "/api/v1/admin/publishing/cwa/enabled", json_body={"enabled": True}
        )
        _require_status(enabled, 200, "CWA enable")
        return _object(enabled.body, "CWA settings")

    def kindle_targets(self) -> list[dict[str, Any]]:
        """The signed-in user's saved Kindles. Builds with one Kindle per user answer an object or 404;
        builds with several answer an array."""
        response = self._request("GET", "/api/v1/me/delivery/kindle/")
        if response.status == 404:
            return []
        _require_status(response, 200, "kindle delivery targets")
        if isinstance(response.body, list):
            return [_object(item, "kindle delivery target") for item in response.body]
        return [_object(response.body, "kindle delivery target")]

    def set_kindle_address(self, address: str, *, send_by_default: bool = True) -> dict[str, Any]:
        """Self-service (`/api/v1/me/delivery/kindle/`) -- call on a reader's
        own authenticated FamilyLibrarianApi instance (e.g. the one
        create_reader()/ensure_reader() returns), never on the admin's.

        Leaves the user with exactly this one address, including across manual
        `up`/`down` cycles. That matters where several Kindles are supported: an
        extra default left over from lab.env would be mailed by a case that
        believes it is only sending to the lab catcher."""
        listing = self._request("GET", "/api/v1/me/delivery/kindle/")
        if not isinstance(listing.body, list):
            # One Kindle per user: PUT creates it, or replaces it given its current version.
            expected_version = _object(listing.body, "kindle delivery target").get("version")                 if listing.status == 200 else None
            return self._kindle_change("PUT", "", {
                "address": address, "expectedVersion": expected_version, "sendByDefault": send_by_default})

        _require_status(listing, 200, "kindle delivery targets")
        if not listing.body:
            return self._kindle_change("POST", "", {"name": None, "address": address, "sendByDefault": send_by_default})

        targets = [_object(item, "kindle delivery target") for item in listing.body]
        kept = next((item for item in targets if item.get("address") == address), targets[0])
        for extra in targets:
            if extra["id"] != kept["id"]:
                removed = self._request(
                    "DELETE", f"/api/v1/me/delivery/kindle/{extra['id']}?expectedVersion={extra['version']}")
                _require_status(removed, 204, "kindle delivery target removal")
        updated = self._kindle_change("PUT", f"{kept['id']}", {
            "name": kept.get("name"), "address": address, "expectedVersion": kept["version"]})
        if updated.get("sendByDefault") == send_by_default:
            return updated
        return self._kindle_change("PUT", f"{kept['id']}/default", {
            "sendByDefault": send_by_default, "expectedVersion": updated["version"]})

    def _kindle_change(self, method: str, suffix: str, body: dict[str, Any]) -> dict[str, Any]:
        response = self._request(method, f"/api/v1/me/delivery/kindle/{suffix}", json_body=body)
        _require_status(response, 200, "kindle delivery target")
        return _object(response.body, "kindle delivery target")

    def configure_cwa_sftp(
        self,
        *,
        sftp_host: str,
        sftp_port: int,
        sftp_username: str,
        sftp_ingest_path: str,
        auth_mode: str,
        credential: str,
        opds_base_url: str,
        opds_username: str,
        opds_password: str,
        public_url: str | None = None,
    ) -> dict[str, Any]:
        """Configures CWA's SFTP transport and drives the same trust-on-
        first-test flow an administrator would (design doc CWA-S-01): probe
        with no trusted fingerprint yet (expect a rejection carrying the
        server's observed fingerprint, no file transferred), trust it, then
        probe again (expect a real connect plus a temporary write-and-remove
        probe on the remote ingest path). Returns both probe responses plus
        the final enabled settings so a case can assert on the trust flow
        itself, not just the end-to-end publish it enables."""
        settings = self._request(
            "PUT",
            "/api/v1/admin/publishing/cwa/",
            json_body={
                "transportMode": "Sftp",
                "localIngestPath": None,
                "sftpHost": sftp_host,
                "sftpPort": sftp_port,
                "sftpUsername": sftp_username,
                "sftpIngestPath": sftp_ingest_path,
                "sftpAuthenticationMode": auth_mode,
                "opdsBaseUrl": opds_base_url,
                "publicUrl": public_url,
                "opdsUsername": opds_username,
            },
        )
        _require_status(settings, 200, "CWA SFTP settings")

        secret_path = "sftp-key" if auth_mode == "PrivateKey" else "sftp-password"
        secret = self._request(
            "PUT", f"/api/v1/admin/publishing/cwa/{secret_path}", json_body={"value": credential}
        )
        _require_status(secret, 200, "CWA SFTP credential")

        opds_password_response = self._request(
            "PUT", "/api/v1/admin/publishing/cwa/opds-password", json_body={"value": opds_password}
        )
        _require_status(opds_password_response, 200, "CWA OPDS password")

        def probe(trusted_fingerprint: str | None) -> dict[str, Any]:
            response = self._request(
                "POST",
                "/api/v1/admin/publishing/cwa/test-ingest",
                json_body={
                    "transportMode": "Sftp",
                    "localIngestPath": None,
                    "sftpHost": sftp_host,
                    "sftpPort": sftp_port,
                    "sftpUsername": sftp_username,
                    "sftpIngestPath": sftp_ingest_path,
                    "sftpAuthenticationMode": auth_mode,
                    "sftpPrivateKey": credential if auth_mode == "PrivateKey" else None,
                    "sftpPassphrase": None,
                    "sftpPassword": credential if auth_mode == "Password" else None,
                    "trustedSftpHostKeyFingerprint": trusted_fingerprint,
                },
            )
            _require_status(response, 200, "CWA SFTP ingest probe")
            return _object(response.body, "CWA SFTP ingest probe")

        untrusted_probe = probe(None)
        fingerprint = untrusted_probe.get("sftpHostKeyFingerprint")
        if not untrusted_probe.get("requiresSftpHostKeyTrust") or not isinstance(fingerprint, str):
            raise AssertionError(
                "Expected the first SFTP probe to reject an untrusted host key and report its "
                f"fingerprint; got {untrusted_probe!r}."
            )

        trust = self._request(
            "PUT", "/api/v1/admin/publishing/cwa/sftp-host-key", json_body={"fingerprint": fingerprint}
        )
        _require_status(trust, 200, "CWA SFTP host-key trust")

        trusted_probe = probe(fingerprint)
        if not trusted_probe.get("succeeded"):
            raise AssertionError(f"SFTP ingest probe failed after trusting its host key: {trusted_probe!r}")

        # Enabling requires a passing test for this exact saved configuration
        # (docs/01 §12.1.1's enablement invariant) -- the ingest probes above
        # test drafts and don't count, and the OPDS side has never been probed
        # against the saved settings yet either.
        connection_test = self.test_cwa()
        if not connection_test.get("succeeded"):
            raise AssertionError(f"CWA connection test did not succeed before enabling: {connection_test!r}")

        enabled = self._request("PUT", "/api/v1/admin/publishing/cwa/enabled", json_body={"enabled": True})
        _require_status(enabled, 200, "CWA enable")

        return {
            "settings": _object(enabled.body, "CWA settings"),
            "untrusted_probe": untrusted_probe,
            "trusted_probe": trusted_probe,
            "connection_test": connection_test,
        }

    def configure_audiobookshelf(
        self,
        *,
        base_url: str,
        library_id: str,
        folder_id: str,
        api_token: str,
        public_url: str | None = None,
    ) -> dict[str, Any]:
        settings = self._request(
            "PUT",
            "/api/v1/admin/publishing/audiobookshelf/",
            json_body={
                "baseUrl": base_url,
                "publicUrl": public_url,
                "libraryId": library_id,
                "folderId": folder_id,
            },
        )
        _require_status(settings, 200, "Audiobookshelf settings")
        token = self._request(
            "PUT", "/api/v1/admin/publishing/audiobookshelf/api-token", json_body={"value": api_token}
        )
        _require_status(token, 200, "Audiobookshelf API token")

        # Like CWA, enabling requires a passing test of the saved settings,
        # which FormatReadinessService's request-creation gate also checks, and
        # the enable request runs it if none is recorded. Testing the
        # just-saved config here reports a broken setup clearly. The empty
        # body means "test what is saved".
        tested =self._request("POST", "/api/v1/admin/publishing/audiobookshelf/test", json_body={})
        _require_status(tested, 200, "Audiobookshelf connection test")
        probe = _object(tested.body, "Audiobookshelf connection test")
        if not probe.get("succeeded"):
            raise AssertionError(f"Audiobookshelf connection test did not succeed before enabling: {probe!r}")

        enabled = self._request(
            "PUT", "/api/v1/admin/publishing/audiobookshelf/enabled", json_body={"enabled": True}
        )
        _require_status(enabled, 200, "Audiobookshelf enable")
        return _object(enabled.body, "Audiobookshelf settings")

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: object | None = None,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: int = 30,
    ) -> ApiResponse:
        if json_body is not None:
            if data is not None:
                raise ValueError("Specify either json_body or data, not both.")
            data = json.dumps(json_body, separators=(",", ":")).encode("utf-8")
            headers = {**(headers or {}), "Content-Type": "application/json"}
        request_headers = {"Accept": "application/json", **(headers or {})}
        if method not in {"GET", "HEAD", "OPTIONS", "TRACE"} and self._csrf_token is not None:
            request_headers["X-CSRF-TOKEN"] = self._csrf_token
        request = Request(self._base_url + path, data=data, headers=request_headers, method=method)
        try:
            with self._opener.open(request, timeout=timeout) as response:  # local Compose URL supplied by the lab
                status = response.status
                raw = response.read()
        except HTTPError as error:
            status = error.code
            raw = error.read()
        body = _decode_body(raw)
        self.trace.append({"method": method, "path": path, "status": status})
        return ApiResponse(status=status, body=body)


def _decode_body(raw: bytes) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {"non_json_bytes": len(raw)}


def _require_status(response: ApiResponse, expected: int | tuple[int, ...], action: str) -> None:
    statuses = (expected,) if isinstance(expected, int) else expected
    if response.status not in statuses:
        raise AssertionError(f"{action} returned HTTP {response.status}; expected {statuses}.")


def _object(body: Any, label: str) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise AssertionError(f"{label} response was not a JSON object.")
    return body


def _list_field(body: Any, field: str, label: str) -> list[dict[str, Any]]:
    value = _object(body, label).get(field)
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise AssertionError(f"{label} response did not contain a {field} array.")
    return value


def _required_string(body: dict[str, Any], key: str, label: str) -> str:
    value = body.get(key)
    if not isinstance(value, str):
        raise AssertionError(f"{label} did not contain a string {key}.")
    return value
