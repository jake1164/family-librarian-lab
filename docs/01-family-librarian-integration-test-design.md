# Family Librarian integration-test design

## Purpose

This lab proves the real deployment boundaries that the repository-level test projects deliberately replace with fakes: PostgreSQL, ClamAV, CWA's watched ingest and OPDS catalog, SFTP, Audiobookshelf, and eventually external provider processes. It is a black-box service test suite, not a replacement for the fast unit and host-integration tests in the Family Librarian repository.

The primary outcome is confidence that an approved, safe artifact reaches the configured permanent library exactly as the user sees it: Family Librarian records a destination reference and the destination's supported API/catalog shows the item. A successful write to an ingest directory or a successful SFTP upload alone is never sufficient evidence of a CWA import.

This design follows the product boundaries documented in Family Librarian:

- CWA has two independent connections: local/shared-filesystem or SFTP ingest, and HTTP(S)/OPDS catalog access for ownership and verification.
- CWA's managed Calibre library, not the ingest directory, is the permanent ebook store.
- Audiobookshelf is reached through its API and is the permanent audiobook store.
- Every acquired asset crosses the real quarantine, format-validation, malware scan, identity, and approval pipeline before it can be published.

## What is already covered, and what this lab adds

The product repository already has fast tests for domain transitions, real PostgreSQL plus an in-process ASP.NET Core host, and endpoint workflows. Its web-test factory intentionally substitutes an always-clean scanner, CWA ingest transport, CWA catalog client, Audiobookshelf client, and acquisition provider. Those are appropriate tests for application behavior, but they cannot prove a real deployment can import a book.

This lab owns the missing tests:

| Boundary | Existing product tests | Lab proof |
| --- | --- | --- |
| PostgreSQL migrations and host | Throwaway PostgreSQL with `WebApplicationFactory` | Full Compose migration, bootstrap, health, and persistence across a real host restart |
| ClamAV | Fake scanner and protocol-focused tests | A clean EPUB passes; EICAR and scanner outage cannot reach either destination |
| CWA local | Fake ingest and fake OPDS lookup | Atomic handoff through a shared ingest volume, then actual OPDS visibility |
| CWA SFTP | SSH.NET unit/client behavior | Trusted-host-key SFTP upload to CWA's real ingest directory, then actual OPDS visibility |
| Audiobookshelf | Fake HTTP API client | Real library discovery, upload, item lookup, and recorded external item ID |
| Providers | Parser/client tests and an in-repo sample provider | A separately deployed protocol provider, its network policy, and its complete secure-ingress outcome |
| Outbound SMTP | Fake test sender (`AlwaysSucceedsSmtpTestSender`), never a real SMTP connection | Real STARTTLS+AUTH send to a real SMTP server, verified via that server's own API — see §7 |

## Test system and isolation model

`EXTPROV-01` leaves automatic fulfillment enabled while an administrator explicitly
acquires the same external candidate. Both paths must share active provider work:
the scenario requires Available, exactly one verified library import for the request, and
exactly one matching CWA catalog entry. Duplicate imports must not be hidden by
choosing an arbitrary OPDS match or disabling the automatic worker.

Functional cases reuse a compatible running group by default. Candidate-triage and the three artifact suites
share one compatible application/fixture project and database across suite boundaries; PostgreSQL, ClamAV and CWA are run-shared.
Between cases the driver disables previous providers, cancels active requests, releases outstanding downloads,
and empties the destination. Case-scoped provider identities keep semantic caches separate. Asset assertions
exclude only IDs recorded before the case; newly appearing assets remain visible, including unexpected late
work. Usage assertions compare durable ledger counters with the case-start baseline. No live database is
truncated, no administrator discard feedback is fabricated, and exact acquisition/destination checks remain.

A failed case or reset retires its group stack. Each case keeps separate logs/API traces and can be selected
alone. Existing fresh-project suites have explicit audited exceptions while their fault/state reset contracts
remain separate; adding a new case requires reviewing reuse. Clean-start, migration, backup and destructive
fault assertions retain the lifecycle they test. A test run must never point at a household library, an
operator's CWA, or an operator's Audiobookshelf instance.

Automated runs explicitly enable local authentication and the sample metadata
catalog, disable live metadata providers and unrelated chat/alert features, and
use the disposable CWA mail relay and fake device addresses. Suite-specific TLS,
question fixtures, reader seeding, and database choices reset at suite boundaries.
Before any main cases, a disposable prerequisite scenario verifies the real
boot, authentication, antiforgery, scanner, provider, request-format and demo-record
contracts. A failed preflight produces a failed run report and saved artifacts,
then stops the run. Each scenario also checks that its configured destinations
are ready to accept requests before the case performs any negative mutations.

```text
test driver
    |
    +-- Family Librarian HTTP API / browser checks
    |
    +-- Compose project (reused group, or an audited isolated case)
    |     |- postgres       (local server only for backup/restore)
    |     |- family-librarian (immutable image under test)
    |     |- sftp           (when testing the remote ingest transport)
    |     |- audiobookshelf (ABS profile; empty config/library)
    |     |- gutenberg-fixture (gutenberg profile; HTTPS archive/RDF server)
    |     `- optional controlled provider / fault proxy
    |
    `-- run-shared PostgreSQL (template-cloned group/case databases), CWA
          (library reset between cases), and ClamAV (one real scanner)
```

The test driver may call Family Librarian's public HTTP endpoints and the documented CWA/ABS HTTP surfaces using test-only accounts. It must not change `metadata.db`, write directly into CWA's managed library, or inspect a destination database to declare success. An observer may have read-only access to the test ingest volume for transport diagnostics, but the success assertion for CWA remains OPDS catalog visibility.

The CWA image/version, Audiobookshelf image/version, ClamAV image, and Family Librarian image digest are pinned in the lab's Compose templates. Each run records their digests and reported application versions. Updating one is a deliberate compatibility change with a recorded green run, not an implicit `latest` pull.

### ClamAV lifecycle

ClamAV is deliberately **not** part of any case/group Compose project. One real scanner is owned by the
whole run, including its prerequisite scenario. Scanner-outage cases stop/start that shared service and
restore it before continuing. Cases execute serially; these faults must not overlap unrelated work.
Rebuilding and warming a scanner for every case previously cost about 16–18 seconds each.

Suite setup calls `ensure_shared_clamav()` idempotently; suite teardown cannot remove the run-owned
scanner. Each application reaches it through its published host port and the stable `lab-host-gateway`
hostname. Final run cleanup removes it after all groups have closed (or preserves it with `--keep`).

### Profiles

| Profile | Services | Scope |
| --- | --- | --- |
| `base` | Family Librarian, PostgreSQL | Deployment/migration/health and security-gate checks (ClamAV is run-shared, not part of this profile — see "ClamAV lifecycle" above) |
| `cwa-local` | `base` + CWA with a shared ingest volume + a second, dedicated Mailpit relay (`cwa-mailpit`) | All ebook publishing scenarios on the local/shared-filesystem transport, plus CWA Kindle/e-reader delivery configuration (§8) — folded into this same profile, not a separate opt-in one, so a plain `cwa-local` deployment always has working Kindle delivery configured with no extra flags |
| `cwa-sftp-key` | `base` + CWA + SFTP sidecar using CWA's ingest volume | Remote CWA transport with private-key authentication |
| `cwa-sftp-password` | Same as key profile | Remote CWA transport with password authentication |
| `abs` | `base` + Audiobookshelf | Audiobook publishing and library API scenarios |
| `gutenberg` | `base` + an HTTPS fixture server (archive/RDF/mirror) | Local Gutenberg catalog sync, search, and acquisition scenarios — see §6 below |
| `smtp` | `base` + a real, disposable SMTP catcher (Mailpit) with TLS+AUTH | Outbound SMTP communications-provider scenarios — see §7 below |
| `full` | All above plus controlled provider/fault proxy | Restart, retry, and cross-boundary regression scenarios |

The SFTP sidecar is the only writer exposed to Family Librarian in the SFTP profiles. Family Librarian must not mount CWA's ingest or library volume there. CWA sees the same backing ingest volume, making this a genuine remote-ingest topology rather than a local copy followed by a cosmetic SFTP probe.

Before local or SFTP CWA wiring, the lab disables download-time metadata embedding,
automatic conversion, metadata enforcement/fetch and the EPUB fixer through CWA's
supported administrator forms. It preserves other form values, handles a configuration-save
restart, and reads the flags back; an unsupported form or unsaved setting fails setup.
Fresh fixture accounts leave auto-send off. The fixer can replace ZIP timestamps even
when it reports no issues, while download embedding changes the OPF. Establishing the
product's documented byte-preserving CWA configuration keeps the approved fixture artifact
intact; CWA ingestion is what is under test.

## Fixtures and test observability

Fixtures are small, redistributable, deterministic assets stored in the lab:

- a valid EPUB with a unique title and author in both the filename and package metadata;
- an EPUB whose package identity deliberately does not match the requested work;
- a structurally invalid EPUB;
- the EICAR test string with an ebook-like filename, used only to assert rejection by ClamAV;
- a valid single-file audiobook and a valid ordered multi-track audiobook bundle whose tracks are distinguishable by size, not byte-identical, so a bundle scenario can assert order survived, not just that three tracks arrived;
- a malformed-but-plausible `.mp3` and `.m4b` (a real frame sync/`ftyp` box, but no genuine second frame or `moov` box) — clears the shallow content-type sniff but fails `AudioValidator`'s structural check, distinct from bytes that fail even the shallow check;
- a controlled direct-acquisition/provider response serving the same fixtures;
- a large-enough synthetic EPUB fixture for the atomic-handoff observation;
- a deterministic Gutenberg RDF archive/RSS feed (`family_librarian_lab/gutenberg_fixtures.py`) matching the real parser's exact XML schema, for the `gutenberg` profile.

The EICAR fixture specifically must be the chapter entry's *entire raw content*, not text wrapped in the EPUB template's usual `<html>...<body><p>` markup — found the hard way: ClamAV does not reliably flag the identical EICAR bytes once they're embedded in HTML, even inside an otherwise-valid EPUB (confirmed via direct, app-independent scans). `eicar_epub()` builds it unwrapped for exactly this reason; do not "simplify" it back to the shared HTML template.

Every scenario derives a run-unique title and author from its run ID. This avoids title/author matching collisions and allows a precise destination lookup without relying on deletion timing. The test records this correlation tuple, the asset checksum, request ID, format ID, library-import/delivery ID, and the destination item ID in its result artifact.

Each scenario polls explicit state with bounded deadlines rather than sleeping:

- host `/health/live` and `/health/ready`;
- the real ClamAV readiness probe;
- CWA's OPDS search/feed for the unique title and author;
- Audiobookshelf's library-item API for the unique title and author;
- Family Librarian request, security-queue, publishing-queue, and provider activity APIs.

Scenario teardown refreshes redacted container logs after the test actions, so
results include acquisition and destination failures as well as startup logs.

On failure the lab captures Compose configuration with secrets redacted, container logs, health state, the last Family Librarian API responses, CWA OPDS response metadata, ABS response metadata, and an inventory of test-owned volumes. It never write-dumps passwords, API tokens, private keys, protected settings, or full book bytes into results.

## Required test scenarios

### 1. Base deployment and security gate

These scenarios run before a destination-specific test so a failure is classified as a product or dependency readiness problem, not as a CWA/ABS failure.

| ID | Scenario | Required assertions |
| --- | --- | --- |
| BASE-01 | Fresh deployment | Migration completes; app, database, and scanner readiness are healthy; bootstrap administrator can authenticate. |
| BASE-02 | Fresh-state isolation | The new run has no prior users beyond bootstrap, requests, assets, imports, deliveries, or destination items. A prior run cannot satisfy a lookup. |
| BASE-03 | Restart persistence | Restart Family Librarian without replacing volumes; configuration, request history, security evidence, and pending publication state survive. |
| BASE-04 | Backup/restore round trip | Run scripts/backups/create-backup.sh and restore-backup.sh, unmodified, against the real deployment; a request for a distinct Work created after the backup is reverted away (IDs must differ before restore), and a request created before it survives -- proving the scripts' PostgreSQL round trip, not just that pg_dump/pg_restore exit 0. CWA/Audiobookshelf directory backup is scripts/backups' own concern, covered directly in family-librarian's tests/scripts/*.test.sh. |
| SEC-01 | Clean EPUB | Real ClamAV reports clean; type, EPUB structure, and identity checks pass; the asset becomes trusted and only then dispatches to an enabled ebook destination. |
| SEC-02 | Malware | EICAR is detected; bytes are removed as specified; security/audit evidence remains; no CWA import, ABS delivery, or available request is created. |
| SEC-03 | Scanner unavailable | With ClamAV stopped/unhealthy, a new upload/direct acquisition is rejected or waits as designed; no destination receives bytes. Restore the scanner and prove the documented retry/backfill path. |
| SEC-04 | Invalid or mismatched file | A malformed EPUB and an identity-mismatched EPUB remain out of trusted storage and are absent from CWA/ABS. |

### 2. CWA local/shared-ingest profile

The happy path is the baseline ebook contract and runs against a completely fresh Family Librarian database and fresh CWA state every time.

| ID | Scenario | Required assertions |
| --- | --- | --- |
| CWA-L-01 | Configuration probes | Saved local-ingest and OPDS connection tests both succeed. The test proves both independently; a writable ingest directory is not treated as catalog connectivity. |
| CWA-L-02 | Clean ebook, end to end | Create a real request, attach/acquire the valid EPUB through the Family Librarian API, and let the real security pipeline approve it. CWA receives one completed file through ingest, imports it, and exposes the expected title/author/format in OPDS. Family Librarian's `LibraryImport` is `Available`, contains the OPDS book ID, the requested format and request become `Available`, and the requester has the corresponding safe status notification. |
| CWA-L-03 | Asynchronous verification | Force/observe an initial OPDS miss while CWA is still ingesting. After CWA imports, the background verifier (or an explicit admin Recheck) marks the same import available without a second transport write. |
| CWA-L-04 | Atomic handoff | While a large fixture is transferred, the observer never sees the final ebook filename before it is complete. CWA creates exactly one valid catalog item—no partial/duplicate import. |
| CWA-L-05 | Restart during verification | Restart Family Librarian after the handoff is persisted but before OPDS sees the item. The restarted host verifies the existing import; it does not upload a second copy. |
| CWA-L-06 | Destination unavailable | Make the ingest directory unwritable or stop CWA at handoff. Approval remains valid, a failed publishing record has a safe reason, the request is not available, and an administrator recheck after repair reaches one verified CWA item. |
| CWA-L-07 | Existing owned item | Preload a test book through CWA's own supported ingest path, then configure Family Librarian. The owned-library lookup reports the CWA result rather than claiming an acquisition is needed. |

Implemented language/ownership regressions:

| ID | Scenario | Required assertions |
| --- | --- | --- |
| CWA-L-11 | Spanish-only owned library | Real OPDS exposes `spa`; FL reports no Owned option, accepts an ordinary ebook request, and refuses Send Existing (including low-confidence override) without creating a delivery attempt. |
| CWA-L-12 | Two plausible English editions | CWA retains two distinct entries; neither becomes actionable ownership, Send Existing is refused, and ordinary requesting remains possible. |

### 3. CWA SFTP profiles

Run the entire CWA happy-path family for both SFTP authentication modes. The key profile is the required remote default; the password profile protects the explicitly supported alternative.

| ID | Scenario | Required assertions |
| --- | --- | --- |
| CWA-S-01 | Trust-on-first-test | An untrusted host key returns its fingerprint and no file is uploaded. After the administrator explicitly trusts that fingerprint, the connection test performs its temporary probe and cleans it up. |
| CWA-S-02 | Remote happy path | The clean EPUB passes the real security pipeline, is written by SFTP into the remote ingest path, and becomes visible through the same CWA OPDS endpoint. Assert the same `LibraryImport`, request, and notification outcomes as CWA-L-02. |
| CWA-S-03 | Authentication coverage | Both private-key (including a passphrase fixture when supported) and password authentication reach CWA. Incorrect credentials cannot create an ingest file or an available import. |
| CWA-S-04 | Host-key change | Change the SFTP server host key after trust. The connection/publish attempt fails closed, records no successful import, and asks for explicit review/trust of the new fingerprint. |
| CWA-S-05 | SFTP interruption | Cut the SFTP connection during upload. No final ebook filename is visible to CWA, temporary upload artifacts are cleaned up as far as the protocol permits, and recheck/retry after repair produces one verified catalog item. |
| CWA-S-06 | Independent catalog outage | Keep SFTP healthy but make OPDS unavailable. The handoff may be recorded as awaiting verification, but it must never be reported available merely because upload completed. Restore OPDS and prove verification completes without another upload. |

### 4. Audiobookshelf profile

| ID | Scenario | Required assertions |
| --- | --- | --- |
| ABS-01 | Configuration and discovery | The real bearer token discovers the fixture audiobook library and folder. The saved configuration test succeeds only for the selected library and does not expose the token in API responses/results. |
| ABS-02 | Single-file publish | A clean, valid audiobook follows request → quarantine → real ClamAV → validation/identity → trusted → actual ABS multipart upload. The item appears in the configured ABS library, Family Librarian records its external item ID and `Delivered` status, and the request format becomes available. |
| ABS-03 | Existing item idempotency | Seed a matching test item through ABS's supported API, then publish the matching approved asset. Family Librarian finds it and records that existing item without a second upload or duplicate library item. |
| ABS-04 | Lost upload response | A fault proxy accepts/forwards the upload to ABS then breaks the response. Recheck finds the actual item before retrying upload, records its ID, and leaves exactly one destination item. |
| ABS-05 | Multi-track bundle | Direct-acquire an ordered three-track Gutenberg-style fixture through the real HTTPS mirror resolver. ABS receives one item with the expected tracks and order; Family Librarian creates one bundle delivery and does not publish until all tracks have passed the security pipeline. |
| ABS-06 | API outage and recovery | With ABS unavailable, approval remains successful but delivery records a safe failure and the request stays unavailable. After ABS recovers, recheck reaches one delivered item. |
| ABS-07 | Destination isolation | A rejected, identity-mismatched, or scanner-held audiobook produces no ABS upload and no available state. |
| ABS-09 | Two plausible owned editions | Real ABS retains two items; FL reports no Owned option and permits an ordinary audiobook request. |

### 5. Automated acquisition and provider boundary

Manual upload is the shortest route to test a publishing adapter, but it is not enough to prove the automatic path. The `full` profile therefore runs a controlled provider process that serves only lab fixtures.

| ID | Scenario | Required assertions |
| --- | --- | --- |
| AUTO-01 | High-confidence automatic ebook | A newly created request is picked up by the hosted worker; the controlled provider returns one approved fixture; it traverses the same security and CWA publishing path as CWA-L-02/CWA-S-02. |
| AUTO-02 | No match and retry | A provider returns no result. The request remains in automatic acquisition, provider activity records a no-match, and the cooldown prevents repeated calls until it is eligible. |
| AUTO-03 | Bad downloaded artifact | A provider serves EICAR, malformed, or identity-mismatched content. The request moves to the documented review path; no destination receives it. |
| AUTO-04 | Provider failure | HTTP timeout/failure is recorded as retryable without taking down the hosted worker or blocking unrelated requests. |
| AUTO-05 | Provider disagreement | Two controlled providers return distinct high-confidence candidates. The request moves to review rather than silently choosing a file. |
| AUTO-06 | Private-egress requirement | For a provider marked `PRIVATE_REQUIRED`, unavailable gateway blocks the entire provider interaction and the lab observes no normal-egress fallback. |

The actual cadence is part of the system under test. Tests poll the visible state with a generous bounded deadline; they do not invoke application services inside the container to skip the hosted worker. If the product later exposes a safe, authenticated test trigger or configurable test-only polling interval, the lab may use it only in a test image/profile and must retain at least one real-cadence smoke scenario.

### 6. Gutenberg local catalog profile

The Gutenberg local-catalog feature (product commit `5e9823f`) syncs a `.tar.bz2` RDF archive into Postgres and serves search/acquisition from there — never a live call to `gutendex.com`/`gutenberg.org` at request time. `GutenbergCatalogOptions`/`GutenbergMirrorOptions` require every configured archive/mirror URL to be absolute HTTPS (enforced at DI startup, no bypass), so the `gutenberg` profile's fixture server is a real TLS endpoint (`gutenberg-fixture`, self-signed CA trusted only by suite-scoped scenarios) serving a small, deterministic fixture archive — not the live internet.

| ID | Scenario | Required assertions | Status |
| --- | --- | --- | --- |
| GUT-01 | First sync from empty state | Sync reaches `Completed`/`isReady`; book count matches the fixture archive exactly. | Implemented (`test_gutenberg.py`) |
| GUT-02 | Local search has no live network dependency | An ebook option resolves purely from the synced Postgres catalog — `GutenbergProvider.FindDirectAcquisitionsAsync` never calls a live search endpoint at all, confirmed by reading it end to end (this container can in fact reach the real internet; the guarantee is the code path, not network isolation). | Implemented |
| GUT-05 | EPUB preference order (Epub3Images preferred) | — | **Not implemented**: the chosen format lives in `FulfillmentOption.ProviderData`, which `FulfillmentOptionResponse` deliberately does not expose to the client. Needs either a product change to surface it, or driving the real download path to observe which file is fetched. |
| GUT-06 | A Sound-type record is excluded from ebook fulfillment | A Sound-classified catalog entry never appears as an ebook option for a real, matching demo Work. | Implemented |
| GUT-03/04 | End-to-end acquisition; mirror failover | — | **Not implemented**: needs a fixture mirror server that replicates Gutenberg's real per-mirror split-digit path convention, not just an archive/RSS server. |
| GUT-07..10 | Corrupted archive; malformed RDF within an archive; below-minimum book count; incremental sync | — | **Not implemented**: need additional fixture archive variants; GUT-08/GUT-10 additionally can't be verified via the public `/status` endpoint as originally envisioned — `ParseErrorCount` and `LastSuccessfulIncrementalSyncUtc` are internal-only (`GutenbergCatalogRepository.ToStatus` does not map them). |

Full detail, including the real config field names, the provider id (`gutendex`, a legacy name — not `gutenberg`), and a real incident this suite's own build surfaced (the background sync service races ahead of an explicit `POST /sync`, taking the incremental path and silently pulling from the live internet unless `EbookRdfBaseUrl` is also overridden), lives in `test_gutenberg.py`'s module docstring rather than duplicated here — read that file before extending this profile.

Language-consent regressions in the Gutenberg profile:

| ID | Scenario | Required assertions |
| --- | --- | --- |
| GUT-11 | Foreign offer requires consent | The real automatic worker offers the Spanish candidate for preference review without downloading it. |
| GUT-12 | Accepted Spanish ebook completes | Both RDF and actual EPUB declare Spanish; acceptance drives real acquisition, the request reaches Available, and CWA exposes the single Spanish item (`es`/`spa`). An Acquired attempt alone is insufficient. |
| GUT-13 | Provider language differs from bytes | RDF offers Spanish but the downloaded EPUB declares French. After acceptance the clean-scanned asset must be Unmatched, with no destination import/item or Available request. The fixture payload is restored after the case, including failure. |

These are hard failures, never skips for known product defects. To investigate
locally built changes, `--skip-build` can run a separately tagged image supplied
through `FAMILY_LIBRARIAN_IMAGE`; record its image ID because the managed source
checkout metadata may describe a different revision. Shared-host runs use
committed product and lab branches.

### 7. SMTP outbound communications profile

The outbound SMTP provider (`feature/smtp-configuration`, the first slice of family-librarian's own `.ai_docs/Family Librarian — Communications and Notification Provider Plan.md`) is admin-configuration surface only today — no FL event yet routes through it (that's the plan's later routing/notification-matrix phases). family-librarian's own test suite never exercises `MailKitSmtpTestSender` for real: `FamilyLibrarianAppFactory` force-registers a stub (`AlwaysSucceedsSmtpTestSender`) for every in-repo test. This profile exists to prove the one thing nothing else proves — that the real connect/STARTTLS/authenticate/send path against a real SMTP server actually works — using the same "assert against the real destination's own API" rule as every other profile here, not a repeat of what the product's own unit/integration tests already cover (recipient validation, secret non-disclosure, antiforgery).

`SmtpSettings` has no plaintext transport option, so STARTTLS is mandatory for every case, including the happy path — there is no cheaper fixture shape available. The `smtp` profile's fixture (`mailpit`) is therefore a real TLS endpoint (self-signed CA, trusted only by suite-scoped scenarios via `ensure_smtp_fixture_tls()`, the same pattern `gutenberg`'s own fixture TLS already established) with SMTP AUTH required against a fixed, committed credential (`docker/mailpit/smtp-auth-file`).

| ID | Scenario | Required assertions | Status |
| --- | --- | --- | --- |
| SMTP-01 | Configure, test, and enable delivers a real email | A real STARTTLS+AUTH send reaches Mailpit; verified via Mailpit's own API (not Family Librarian's report of success), including the authenticated SMTP-AUTH username; enabling then succeeds. | Implemented (`test_smtp.py`) |
| SMTP-02 | Enabling requires a passing test of the *currently saved* settings | A saved change resets `LastTestSucceeded`; a passing test of unsaved values is not recorded. Enable then tests the saved settings itself: a broken saved password is refused with SMTP still off; working settings enable, and Mailpit receives the test at the administrator's address from the saved From address. Re-enabling unchanged settings sends nothing. | Implemented |
| SMTP-03 | Wrong SMTP-AUTH credentials surface a real authentication failure | A real `AuthenticationException` from MailKit is reported back through the test-send response; Mailpit never receives the message. | Implemented |
| SMTP-04 | An unreachable host surfaces a real connection failure | A real `SocketException` (connection refused) is reported back through the test-send response, not an unhandled error. | Implemented |
| — | `SmtpSecurityMode.SslOnConnect` (implicit TLS) | — | **Not covered**: Mailpit's own SMTP server only supports STARTTLS, not a separate implicit-TLS listener. |
| — | A server advertising no STARTTLS support at all | — | **Not covered**: MailKit's `SecureSocketOptions.StartTls` throws `NotSupportedException` in that case, which `MailKitSmtpTestSender.SendTestAsync`'s catch clauses do not handle — a real product-robustness question surfaced while building this profile, not yet turned into a case (needs a second, TLS-less Mailpit instance). |
| — | Settings-backup HTTP API round trip (`SettingsBackupService`'s encrypted-JSON export/import) | — | **Not covered, for any setting, not just SMTP** — tracked as its own lab gap rather than built here; `BASE-04`'s existing pg_dump-based backup/restore already proves SMTP settings and the encrypted password survive a real backup/restore as part of the whole database. |

Full detail lives in `test_smtp.py`'s own module docstring — read that file before extending this profile.

### 8. CWA Kindle/e-reader delivery

Family Librarian's Kindle delivery (`feature/kindle-delivery`) signs in to CWA's own web application as a dedicated service account and drives its real "send to e-reader" web route — a stateful, CSRF-protected Flask-Login session, not a JSON API (`CwaEreaderSessionClient`). CWA's own SMTP relay and this service account both live inside CWA's own configuration, entirely separate from Family Librarian's own SMTP settings above (§7) — nothing about that profile configures this one, or vice versa.

The `cwa-local` profile provisions all of this automatically through CWA's real admin web UI (`CwaAdminSession` in `clients.py`, verified field-by-field against the actual running image the same way `CwaEreaderSessionClient`'s own doc comment describes): CWA's `/admin/mailsettings` form pointed at a second, dedicated Mailpit instance (`cwa-mailpit`, plaintext `MP_SMTP_AUTH_ALLOW_INSECURE=true` rather than the `smtp` profile's STARTTLS-only instance — confirmed for real that getting a second, separate container to trust that instance's self-signed cert has no real payoff for a disposable local relay), and a fixed e-reader service account (`/admin/user/new`) granted `allow_additional_ereader_emails` (Family Librarian always passes an explicit per-request recipient override rather than relying on the account's own registered `kindle_mail`). Two seeded readers beyond the bootstrap admin each get their own Kindle `DeliveryTarget` (real addresses via `lab.env`'s `FAMILY_LIBRARIAN_READER1_KINDLE_EMAIL`/`_READER2_KINDLE_EMAIL`, fake ones otherwise that only ever reach `cwa-mailpit`) — the admin deliberately gets none.

CWA enforces server-side password complexity (min 8, upper/lower/digit/special) on account creation, confirmed the hard way while building this: a plain lowercase fixed password — the convention every other credential in this lab already uses — is silently rejected ("Password doesn't comply with password validation rules"), and CWA answers HTTP 200 either way, so a bare status check accepts the rejection as success and leaves no usable account behind. `CwaAdminSession.ensure_ereader_service_account()` checks the response body's flash message for exactly this.

`cwa-mailpit` is a lab fixture, not a path to a real device: setting `lab.env`'s `FAMILY_LIBRARIAN_READER1_KINDLE_EMAIL`/`_READER2_KINDLE_EMAIL` only changes the address Family Librarian stores — CWA's own relay still defaults to `cwa-mailpit`, so nothing actually leaves the Docker network. `FAMILY_LIBRARIAN_CWA_SMTP_HOST`/`_PORT`/`_LOGIN`/`_PASSWORD`/`_FROM`/`_ENCRYPTION` in `lab.env` point CWA's real mail settings at a genuine external relay instead (Gmail and similar) — unlike `cwa-mailpit`'s self-signed cert, a real relay's certificate is already trusted by CWA's own default OS trust store, so this needs no lab-side TLS plumbing. Getting the "from" address onto each Kindle's Approved Personal Document Email list on Amazon is still on you, and — see the row below — there is no send in the app yet to actually exercise against it.

| ID | Scenario | Required assertions | Status |
| --- | --- | --- | --- |
| KIN-01 | Configuration is auto-wired and the service account can really sign in | `CwaSettings.IsEreaderDeliveryConfigured` is true after `cwa-local` setup; each seeded reader has its own, distinct Kindle `DeliveryTarget`; the self-service "Test Kindle Delivery" (`POST /api/v1/me/delivery/kindle/test`) succeeds — the same real CWA login `CwaEreaderSessionClient.SendSelectedAsync` would perform before an actual send. | Implemented (`test_cwa_local.py`) |
| KIN-02 | Wrong service-account credentials surface a real login failure | Setting a wrong `ereader-service-account-password` makes the same self-service test endpoint report `succeeded: false`. | Implemented |
| KIN-03 | The sender members are told to approve is the one Kindle mail comes from | A member's setup overview names the sender CWA was wired with; sending an existing library book through real CWA (`send-existing`) delivers mail to their Kindle address from exactly that sender, and the saved address then counts as set up. With a real relay in `lab.env`, delivery is redirected to the lab catcher first. | Implemented; passed an experimental run on uncommitted code, 2026-11-27 |
| — | An actual end-to-end send (create a request with a `DeliveryTargetId`, get the book to `Available`, assert the email lands in `cwa-mailpit` addressed to the right reader and not the other one) | — | **Not covered — blocked on the product, not the lab**: confirmed against real code while building this profile that `IEbookDeliveryProvider.SendAsync` (`CwaEreaderDeliveryProvider`, which is what would call `CwaEreaderSessionClient.SendSelectedAsync`) has no caller anywhere in the app except its own unit tests. Nothing yet triggers an actual send when a request becomes `Available`, or via any other route — add this scenario once the app exposes a trigger for it. |
| — | CWA's own per-account `kindle_mail`/`allow_additional_ereader_emails` permission boundary (whether a service account *without* that checkbox is actually restricted to its own registered address on `/send_selected`) | — | **Not covered**: the checkbox exists on CWA's real `/admin/user/new` form and is granted defensively (see above), but proving what it actually restricts needs a real book in CWA's catalog and a completed send — blocked on the same product gap as the row above. |

Full detail lives in `test_cwa_local.py`'s own KIN-01/KIN-02 cases and their surrounding comment — read that before extending this profile.

### 9. Outbound communications dispatcher

`OutboundCommunicationDispatcherHostedService` fans a durable, provider-neutral `OutboundCommunication` row out to every currently-enabled provider (SMTP today; Matrix below), independently of which provider(s) the app happens to have configured — this profile proves the dispatcher mechanics themselves (polling, restart durability, disabled-provider skip, shared-request membership fan-out), reusing the `smtp` profile's Mailpit fixture as the one already-proven provider to assert against rather than building a second one. It brings up `cwa-local` alongside `smtp`, not because CWA delivery is being tested, but because `BookRequestService.CreateAsync` gates every ebook request on `FormatReadinessService`, which requires a configured, passing CWA connection regardless of anything communications-specific — found for real (see `communications` suite's own comment) when request creation 400'd with only `smtp` active.

| ID | Scenario | Required assertions | Status |
| --- | --- | --- | --- |
| COMM-01 | A request becoming `Available` delivers a real email | Admin-forced `Available` transition (`admin_transition_request`, the same `AdminTransitionAsync` branch a real acquisition success reaches) enqueues a communication that Mailpit's own API observes, addressed to the requester and authenticated as the configured SMTP user. | Implemented (`test_communications.py`) |
| COMM-02 | A request becoming `NotAvailable` delivers a real email | Same as COMM-01, for the `NotAvailable` transition. | Implemented |
| COMM-03 | A disabled/unconfigured provider never blocks the request transition | The transition still succeeds and reports `Available` with no provider enabled; a real poll interval later, Mailpit has received nothing (plan §19: a provider failure/absence must never roll back the FL operation that queued it). | Implemented |
| COMM-04 | Shared-request membership and restart durability | Multiple members share one request (one withdraws); a `NotAvailable` transition emails only the two still-active members, never the withdrawn or an unrelated member; two full `family-librarian` restarts in a row neither lose the pending send nor duplicate an already-delivered one. | Implemented |

Full detail lives in `test_communications.py`'s own module docstring — read that before extending this profile.

### 10. Matrix outbound/inbound communications profile

Matrix (`feature/alpha-4`, COMM-1 of family-librarian's own `.ai_docs/family-librarian-communications-alpha4-plan.md`) is the second provider on the same dispatcher §9 already proves generically, plus a minimal two-way proof of concept: an explicit, revocable per-user identity link (a household member's own Matrix ID, verified via a bot-DM'd one-time code) reusing the same "receive and parse a DM" mechanism the inbound router needs anyway. family-librarian's own test suite never exercises `HttpMatrixClient` for real — `IMatrixClient` is mocked in every in-repo test (`MatrixSettingsServiceTests`, `MatrixOutboundCommunicationProviderTests`, `MatrixIdentityLinkServiceTests`, `MatrixInboundRouterTests`) — so this profile is the only place the real register/create-room/send/`sync` path against an actual homeserver is proven, same "assert against the real destination's own API" rule as every other profile here.

The `matrix` profile's fixture is Continuwuity (`ghcr.io/continuwuity/continuwuity:latest`), the actively maintained continuation of Conduwuit/Conduit — chosen after the original Famedly Conduit image was found, by running it, to have a live bug (a joined user's own `/sync` kept reporting their room under `rooms.invite` rather than `rooms.join`, confirmed independent of room version). `MatrixSettings.HomeserverUrl` has no HTTPS requirement (unlike `SmtpSettings`), so unlike `smtp`/`gutenberg` this fixture needs no TLS plumbing. Image choice, the exact env vars, and the one-time bootstrap-registration-token behavior (an anti-abuse default: the very first account on a fresh instance needs a token the homeserver prints to its own stdout, regardless of the fixed `CONTINUWUITY_REGISTRATION_TOKEN` already configured) all live in se-lab's own `agent.simulators.matrix` module (`MatrixHomeserverFixture`), which this profile's Compose service mirrors as plain YAML rather than calling directly — the same "shared Compose network, service-name reachable" choice already made for `mailpit`/`cwa`/`abs`, keeping that fixture's own standalone/gateway-IP lifecycle available for a lab that doesn't have that option. `agent.simulators.matrix.MatrixTestClient` (also se-lab, reused directly rather than re-derived) is the lab's stand-in for an ordinary Matrix user — register, log in, accept an invite, send/receive — used both to provision the bot account `_wire_destinations()` configures family-librarian's own admin settings with, and as the household member driving MTX-03/04 below.

| ID | Scenario | Required assertions | Status |
| --- | --- | --- | --- |
| MTX-01 | Configure, test, and enable connects to a real homeserver | A real register+connect against Continuwuity succeeds via the saved homeserver URL/bot user id/access token; enabling then succeeds. | Implemented (`test_matrix.py`) |
| MTX-02 | A wrong bot access token surfaces a real connection failure | Continuwuity's own 401 is reported back through the test-send response; the already-saved (correct) settings are left untouched by the *test* call. | Implemented |
| MTX-03 | A household member links their Matrix ID via the verification-code flow | Requesting a link makes the bot DM a real one-time code to a real second Matrix account; replying with exactly that code (the inbound router's `HandleVerificationReplyAsync`, an exact string match) marks the link verified against that same Matrix user id. | Implemented |
| MTX-04 | A `RequestStatusChanged` transition reaches both SMTP and a linked Matrix user independently | With both providers enabled for one requester, the same admin-forced `Available` transition (§9's own COMM-01 trigger) is independently observed by both Mailpit's API and a real Matrix DM to the linked household member — the actual multi-provider fan-out claim the plan makes, not Matrix proven in isolation. Dispatcher mechanics themselves (restart durability, disabled-provider skip, shared-request membership) are §9's job, not re-proven here. | Implemented |
| MTX-05 | A username alone links the account on the bot's server | Typing only the username, capitalized as a phone would, invites the right account on the real homeserver and the verified link is shown by that username. | Implemented; passed an experimental run on uncommitted code, 2026-11-27 |
| MTX-06 | A new member is offered setup until it is done | A freshly invited member is offered the wizard with messaging unset; the guidance names the real server and bot, carries the preset sign-in help and no internal homeserver address; after linking with only their username, messaging counts as set up and is no longer suggested. | Implemented; passed an experimental run on uncommitted code, 2026-11-27 |
| MTX-07 | An encrypted message before verification gets an explanation | With chat off, an `m.room.encrypted` event from the account being connected is answered with an explanation and does not verify the link; the plain-text code then does. | Implemented; passed an experimental run on uncommitted code, 2026-11-27 |
| MTX-08 | A sixth connection code within fifteen minutes is refused | After five sends to the real homeserver, the sixth answers 429 with an explanation that it is a limit, and the last code is still awaiting its reply. | Added; not yet run on the lab |
| MTX-09 | A cover photo with a question is answered and never requests by itself | Real pictures are uploaded to the real homeserver and read by a scripted vision model. "Get the ebook please" only offers the book; the request exists after the member picks it. "Do we have this?" is answered for that book. The model sees no embedded details and none of the message. | Added; not yet run on the lab |
| — | `KindleDeliveryConfirmationRequested` reaching Matrix, and the inbound yes/no reply actually driving `DeliveryAttemptService.ConfirmReceivedAsync`/`ReportMissingAsync` | — | **Not covered — blocked on the same product gap as §8's own KIN-01/02 row**: nothing in this lab can yet produce a real `DeliveryAttempt` to hang the confirmation ask off of (`IEbookDeliveryProvider.SendAsync` still has no caller outside its own unit tests). `MatrixInboundRouterTests` already unit-tests the routing logic itself against a mock. Add this scenario, and reply idempotency alongside it, once §8's own blocker is resolved — the same trigger unblocks both. |
| — | An unrecognized inbound reply gets the generic "check the web app" response | — | **Not covered**, same blocker as the row above: needs an outstanding promptable communication to reply to something unexpected against. |

Full detail lives in `test_matrix.py`'s own module docstring — read that before extending this profile.

### 11. Supervised external-provider test runtime

The `supervised-provider` group uses a separately built test image containing the
provider's real HTTP routes, authorization, worker and staging, with synthetic
eligibility and downloader responses. It does not enable a production eligibility
reader or contact an acquisition source. See [test-runtime setup](02-external-provider-plugins.md).

One warm application/database/runtime stack serves the group. Between cases the
shared reset retires requests and provider jobs, clears the destination, and calls
the runtime's authenticated reset. Each case uses a new provider registration and
job identity; unresolved submissions block reset. No per-case container restart.

| Case | Required behavior |
|---|---|
| SUP-01 | An already eligible approved copy crosses real FL validation and reaches CWA; staged bytes match the original and the processing file is independent. |
| SUP-02 | A free-only approval adds nothing while counted; fresh free eligibility completes delivery without another approval. |
| SUP-03 | A counted download requires its separate acknowledgement before one download and delivery. |
| SUP-04 | A wait that runs out pauses the job with no failed attempt; resuming the same job under its new offer waits again and delivers. |
| SUP-05 | Invalidation releases the format without failure; after explicit source-policy restoration a new offer can be approved. |
| SUP-06 | An uncertain add that exists is reconciled and adopted, with exactly one add and no failure. |
| SUP-07 | Confirmed absence permits a fresh eligibility check and one retry within the window, with exactly two adds total. |

Retain exact-count and negative assertions when repeating or reordering the group.
These are simulated-source integration cases; a passing run establishes no live
source eligibility, account behavior or seeding acceptance.

## CWA correctness tests that should be introduced with product fixes

These are required conformance tests, but they should not be declared green against the current implementation merely because the lab can work around the problem. The product architecture identifies these as current gaps.

CWA-C-01 (CWA cannot be enabled unless both an ingest transport and a working OPDS connection are configured) is no longer listed here: `CwaSettingsService` requires `OpdsBaseUrl` and a passing test of the saved settings before enablement (commit `0f0bfa2`), running that test during the enable request when none is recorded (`CWA-L-08`: a missing OPDS URL and a failing test both leave CWA off), and `CWA-L-08..10` in `test_cwa_local.py` already exercise this at the API/HTTP layer. Covered by: `CWA-L-08..10`.

| ID | Required future behavior | Current reason it is not a green gate yet |
| --- | --- | --- |
| CWA-C-02 | Catalog correlation chooses the correct edition/format using retained identifier/ISBN first and rejects ambiguity rather than accepting a title collision. | Current OPDS matching is best-effort title/author substring matching. |
| CWA-C-03 | A failed/retried post-transfer publish cannot create a duplicate CWA book. | The desired duplicate-safe retry contract needs an end-to-end failure injection once correlation/idempotency is strengthened. |
| CWA-C-04 | Existing CWA artifact retrieval works over OPDS/HTTP for both local and SFTP CWA, without filesystem or SFTP read access. | The CWA catalog client currently resolves only a book ID; no artifact-retrieval capability exists. |

Keep these visible as `planned-conformance` scenarios in reports. They become required release gates only when their product capability is implemented; until then, a passing test must not weaken the documented contract to match the gap.

## Extending the lab for alternate providers

Every future provider/destination gets a profile, a pinned image or controlled protocol fixture, and the same lifecycle contract. The reusable scenario shape is:

```text
fresh state
  -> configure and prove connectivity
  -> perform the user/admin-triggered action through Family Librarian
  -> assert safe ingress (when bytes are involved)
  -> assert destination's supported API/catalog side effect
  -> assert Family Librarian's durable reference and user-visible state
  -> inject a failure/restart
  -> recheck/retry and assert no unintended duplicate or unsafe publish
```

Provider-specific tests add only behavior that is genuinely specific to that provider—such as an OPDS parser, a manifest version, an ABS multi-file upload, or a destination scan trigger. They must also implement the relevant generic conformance group from the product contract: linked library, acquisition, malware scanner, notification, or delivery/media-library import.

## Execution policy and failure classification

| Run type | Suites | Gate |
| --- | --- | --- |
| Pull request | `base`, CWA local happy path, and ABS single-file happy path | Required once lab implementation stabilizes |
| Scheduled/nightly | All CWA local and SFTP modes, ABS bundles, restarts, interruptions, security negatives, and controlled-provider tests | Required compatibility signal; uploads artifacts for investigation |
| Dependency/image upgrade | Entire affected profile matrix plus version report | Required before changing the pinned image |
| Operator compatibility check | Selected profile against a deployment-like but isolated topology, including network-share mode where applicable | Required before supporting that topology |

The lab reports failures by boundary: host/migration, scanner, local ingest, SFTP authentication/host trust/transport, CWA OPDS/import, ABS API/import, provider protocol/egress, or assertion/state mismatch. A failure report should name the last confirmed state and the component that failed to advance it. This is more useful than treating every timeout as "CWA failed."

### Known product gaps: skip, don't fail

A scenario that finds a real, already-diagnosed product bug outside the current batch's fix scope must report it with `ctx.skip(test_id, reason)`, not `ctx.fail(test_id, ...)`. `ctx.fail()` marks the whole suite run failed (`agent/results.py`'s `RunContext.failed_count`), and per the table above several suites are meant to gate pull requests or nightly runs — a `fail()` left in for a bug someone else has to fix in Family Librarian would red that gate on every run indefinitely, not just document the gap. `ctx.skip()` still shows up as neither a pass nor silence: it prints, it's counted separately in the suite summary, and its reason is the bug report.

Keep the assertion itself strict — do not weaken it to accept the buggy behavior as correct. Instead, narrow the skip to the *exact* diagnosed signature (e.g., "status is X and field Y is absent") and let anything else — including an unexpected variant of the same failure — fall through to `ctx.fail()` as a real, uninvestigated failure. Before skipping, check the claim against the approved requirement and the product's documented behavior: `SEC-02`, `CWA-L-06` and `CWA-S-05` were skipped as product gaps and turned out to be stale lab expectations (malware assets end `Destroyed` and keep their evidence in the recent listing; a stopped CWA does not fail a shared-folder write; a killed SFTP connection cannot clean up its own temporary file). A skip is a hypothesis about the product, not a diagnosis. `CWA-C-02..04` below are the same idea at the design-doc level, before any test code exists for them; once a scenario is written against a diagnosed-but-unfixed gap, it follows this section, not a bare `ctx.fail()`.

## Implementation order

1. Build the lab's run lifecycle, fresh-volume cleanup, result capture, and `base` readiness checks on the existing `se-lab` abstractions.
2. Add deterministic fixtures and a black-box Family Librarian API driver.
3. Implement CWA local `CWA-L-01` through `CWA-L-03`; this is the first release gate because it proves the main ebook flow with a fresh database.
4. Add SFTP host-trust and the remote happy path, then both authentication modes and interruption coverage.
5. Add ABS discovery and single-file upload, then lost-response and bundle coverage.
6. Add real ClamAV negative tests, restart tests, controlled-provider tests, and the planned-conformance cases as product features land.

No production code or production deployment configuration is changed by this plan. The lab's configuration remains public and reproducible; server-specific credentials, image access details, and any AI-analysis endpoint remain only in the gitignored `lab.env` layer.

## Design sources

- Family Librarian product and domain specifications, especially the CWA topology/verification, security gate, and Audiobookshelf workflow sections.
- Family Librarian provider contract testing strategy.
- [Microsoft guidance on testing multi-container ASP.NET Core services](https://learn.microsoft.com/dotnet/architecture/microservices/multi-container-microservice-net-applications/test-aspnet-core-services-web-apps), which distinguishes faked-dependency integration tests from Compose-backed end-to-end service tests.

## Shared-request coverage boundaries

| Case / layer | Evidence | Status |
| --- | --- | --- |
| ABS-08 | Concurrent HTTP submissions from independent member sessions share request and format IDs; hosted automatic acquisition produces exactly one ABS item and one delivery with three ordered tracks. Shared narration review remains manual with no provider attempts or delivery across two host restarts, bulk recheck and a 130-second observation window. Both members retain membership and ordinary Available state. | Implemented; live acceptance pending committed product/lab checkouts. |
| COMM-04 | Durable shared membership and private notes; real SMTP sends to two active members only, excluding a withdrawn member and an unrelated account; dispatcher restart does not duplicate messages during the observation window. | Implemented; live acceptance pending committed product/lab checkouts. |
| ABS-03 | An item appears in ABS after request creation; publishing reuses it. No obsolete owned-copy override and no invented version intent. | Updated; live regression pending. |
| BASE-03 | Security evidence uses a different Work from the pending publication, preserving separate restart evidence under shared-request semantics. | Updated; live regression pending. |
| Product PostgreSQL endpoint / migration tests | Shared-request races, idempotence, format unions, note privacy, permissions, withdrawal/rejoin, version validation and manual hold, historical overlap migration. | Covered in product tests; do not describe these as pure unit tests. |

These lab cases intentionally cover running workers, durable cookies/membership,
actual destination contents and SMTP recipients. They do not prove that a file
has the requested narrator, translation, edition or accessibility features:
that remains an administrator decision until artifact suitability is implemented.
Equivalent-version sharing is checked; every version-kind validation permutation
belongs in product tests. Browser rendering, live SignalR updates, mixed-format
completion across both CWA and ABS, and a full previous-release upgrade deployment
are not covered by these new cases. Product tests cover the underlying per-member
format/status and migration behavior, but cannot substitute for those UI/deployment
checks. Negative timing assertions cover their stated observation windows only.

## Search guidance and source-review regressions

Run `./lab run --test-group search-review` against the intended committed product
revision. Each case gets a fresh Family Librarian/database and controlled HTTP
sources/model in the `search-review` Compose profile. The fixture control port
binds to loopback (18092; override `FAMILY_LIBRARIAN_SEARCH_REVIEW_HOST_PORT`).
It uses the invented demo work **Cinder Gate**, by **Mara Quillon**; no live
catalog, acquisition service or model is needed. CWA supplies the real passing
ebook destination required to create requests. The app's scheduler, verification,
model gateway, parser, persistence and authorization execute normally.

| Case | Assertion |
| --- | --- |
| SR-01 | Two otherwise equivalent raw releases from one source remain distinct; missing source authors stay missing; requester approval of source-only review and invented candidate IDs is rejected. |
| SG-01 | One model call across two sources proposes a new title search; only a returned copy independently matching the requested work is submitted for acquisition. |
| SG-02 | A search result with the requested title but a conflicting author is never acquired. |
| SG-03 | Repeating the requested title is schema-rejected; no extra search or acquisition follows. |
| SG-04 | Guidance disabled: deterministic searches run, with zero model calls. |
| SG-05 | `give_up` finishes extra searches without a download. |
| SG-06 | An invented evidence ID is schema-rejected. |
| SG-07 | URL proposals are schema-rejected. |
| SG-08 | Proposals longer than 120 characters are schema-rejected. |

Guidance negatives wait for persisted attempts from both sources, or a review
after both have been searched; ordinary review intentionally stops later source
processing. SR-01 waits for its source's persisted attempt and review before
checking that nothing was acquired. Scripted model output deliberately supplies
valid and invalid replies; this proves application enforcement, not the quality
of a real model's suggestions. The positive case stops at a running fixture job;
it does not serve file bytes or claim scan, artifact identity, delivery, or
browser-rendering coverage. Existing security/destination suites cover those
boundaries.

Manual AI setup enables all implemented text roles when the AI endpoint/model are configured,
including `SearchGuidance`, `CandidateTriage` and `ArtifactValidationDecision`, on `up`,
`clean-books` and `./lab ai apply`. A nonblank `FAMILY_LIBRARIAN_LAB_AI_ROLES` is an exact override;
leave it blank for the current defaults. Vision requires a compatible model and explicit role choice.
Cloud sharing stays off; eligible hold release requires the separate
`FAMILY_LIBRARIAN_LAB_AI_ALLOW_HOLD_RELEASE=true` opt-in. See `lab.env.example`.

## Candidate triage regressions

Run `./lab run --test-group candidate-triage` against a product revision that
implements Phase 7. These 30 cases use the same invented work and controlled
HTTP peers, with only `CandidateTriage` enabled when required. No live provider,
catalog or model is needed. Every case starts with an empty application database
and destination library and waits for a durable provider attempt before asserting
submission or refusal.

The controlled provider honors protocol-v2 `Idempotency-Key` replay: an identical
request with the same key returns the existing job, while changed facts return
`409`. Fixture `acquisitions` counts accepted logical jobs; `acquireRequests`
retains every POST and its key for diagnostics. A repeated POST with a new key
still counts as another acquisition, so exact-one assertions detect duplicate
logical attempts while allowing recovery replays.

| Cases | Assertion |
| --- | --- |
| CT-01..03 | Keep the original candidate, veto it at Strict, or prefer the other genuinely tied candidate. |
| CT-04..05 | A corroborated author-only conflict can proceed at Standard and stays blocked at Strict. |
| CT-06..10 | Title resemblance alone, language/title/series conflicts and missing independent corroboration cannot authorize an author variant. |
| CT-11..15 | Invented candidate/evidence IDs, another candidate's evidence, positive-only veto and preference for a lower-ranked candidate are rejected. |
| CT-16..19 | Invalid JSON and HTTP failure preserve the deterministic choice; disabled triage makes no call, and SuggestOnly does not download. |
| CT-20..21 | Changed fresh source facts prevent submission; Strict refuses AI preference. |
| CT-22..23 | Complete audiobook parts use one triage call; vetoing a member defers the complete set. |
| CT-24 | Cancel and ask again for the same work: identical evidence reuses the grounded veto without another model call or download; the provider's interval remains intact. |
| CT-25 | Hostile source text remains bounded data; forged IDs in the scripted reply are rejected. |
| CT-26 | A real delayed HTTP model response exceeds the linked deadline; the deterministic candidate still proceeds. |
| CT-27 | A triaged author variant's correctly identified EPUB passes the real scanner/file checks and reaches CWA as Available. |
| CT-28 | The same triage with a conflicting-author EPUB is held as Unmatched and remains absent from CWA. |
| CT-29..30 | An AI author variant cannot displace an existing strong copy, including one first seen during fresh submission verification. |

## Artifact decision regressions

Run `./lab run --test-group artifact-decision` against a product revision that
implements Phase 8a. These 7 cases serve one invented, correctly identified EPUB
through the real scanner, identity pipeline and CWA delivery. Its title, author
and package language match, but its headings carry another language's cue word,
so the profile comparison records a Weak heading-language fact: the only kind of
observation a model may cite to add a hold here. Only `ArtifactValidationDecision`
is enabled, and only when the case needs it; the scripted model reads the evidence
ids out of the prompt it is sent.

| Cases | Assertion |
| --- | --- |
| AD-01 | A grounded hold (citing the Weak fact) leaves the file `Unmatched` with `identity.hold.model_concern`, a decision finding for the administrator, nothing in CWA, the request not Available and the candidate fetched once. |
| AD-02 | Role disabled: the same file is delivered and the request is Available, with zero model calls. |
| AD-03 | `no_objection` changes nothing: delivered and Available after one call. |
| AD-04..05 | A hold citing only Positive evidence, or an invented evidence id, is schema-rejected and the file is delivered. |
| AD-06..07 | Invalid JSON and an HTTP 503 leave the deterministic approval intact: delivered and Available. |

These prove application enforcement against scripted replies, not the quality of
a real model's judgement. Hold release has a separate group below; excerpts have their
own artifact-excerpt group. Manual lab AI setup includes `ArtifactValidationDecision`
among its text defaults; an explicit role-list override must include it to exercise it.

CT-01..26 and CT-29..30 stop at submission/refusal; their running fixture jobs do not claim
file delivery coverage. CT-27..28 serve EPUB bytes with checksums through the
real artifact pipeline. The timeout case expects the gateway's existing
`TransportFailure` usage outcome for caller-token cancellation; product service
tests separately assert the triage finding records `Timeout`. Scripted replies
prove application enforcement, not real-model suggestion quality. Browser
rendering and a previous-version upgrade deployment are outside these cases.

Manual lab AI setup includes `CandidateTriage` among its text defaults. If using an
explicit `FAMILY_LIBRARIAN_LAB_AI_ROLES` override, include it and run `./lab ai apply`.
Product installations still default these roles off. Artifact release requires its
separate default-off permission even in the manual lab.

## Artifact release regressions

Run `./lab run --test-group artifact-release` against the intended Phase 8b product
and lab revisions after committing, pushing and `./lab sync`. Host proof remains
pending until the saved results are reported. Run `artifact-decision` and
`external-provider` as regressions on the same revisions.

These cases use invented Cinder Gate EPUBs from the controlled protocol fixture.
The author spelling differs beyond the deterministic exception, while title,
language, series position and ISBN independently agree. The inconclusive fixture
has no author metadata, rather than a contradictory author. Only
`ArtifactValidationDecision` is enabled; release additionally needs
`AllowModelHoldRelease`, set through the administrator-only audited settings API.
The model reads evidence ids from the prompt. Assertions concern FL storage,
findings, evidence, destination delivery and request state, never model quality.
Successful releases must pass through Trusted (Archived after CWA verification), be present in CWA and Available, with the model
decision and source=model release evidence. Every refusal must stay Unmatched,
without release evidence or delivery. Ordinary AI configuration after clean-books
explicitly resets the release permission to false.

AR-01 and AR-03 also require one catalog copy whose actual OPDS EPUB download is
byte-for-byte equal to the invented source fixture before waiting for Available.
Unexpected CWA rewriting therefore fails immediately with sizes and SHA-256 values,
rather than becoming an unexplained five-minute verification timeout. Book content
is not included in the failure report.

| Case | Assertion |
| --- | --- |
| AR-01 | Switch on, only author Negative, grounded release: Trusted, CWA delivery, Available, model release evidence and cited finding. |
| AR-02 | Same fixture/reply with switch off: held, zero calls. |
| AR-03 | Eligible content-inconclusive hold with Positive identity evidence: released and delivered. |
| AR-04..05 | Additional title or language Negative: held, zero calls. |
| AR-06 | A grounded 8a model-concern hold cannot be released by identity retry even with release enabled; exactly one hold call. |
| AR-07..09 | Only forged ids, Unknown facts or Positive security/structure facts: schema-rejected, held. |
| AR-10..11 | Invalid JSON or HTTP 503: held. |
| AR-12 | Decision role off despite release permission: held, zero calls. |
| AR-13 | A member cannot enable release; permission remains false, held with zero calls. |

The exhaustive Negative catalog, accepted-collection tier-B exception, changes
during/after the call, audit actor and transactional persistence are additionally
covered by product tests. No tier-C excerpt extractor or new pipeline stage is
part of this slice. These lab cases are committed-revision acceptance tests;
unit/protocol tests alone do not constitute host acceptance.

## Artifact excerpt regressions

Run `./lab run --test-group artifact-excerpt` against the intended committed
Phase 8c product and lab revisions. Pair it with `artifact-decision`,
`artifact-release`, `external-provider` and `candidate-triage`; a final `all`
run is recommended. Host acceptance remains pending until saved runs are reported.

AX uses the invented Cinder Gate work with matching title, author and package
language. Separate copyright, chapter and last-page spine items isolate excerpt
cues from tier-B headings. Only ArtifactValidationDecision is enabled. The scripted
model reads evidence IDs from prompt rows outside BOOK_TEXT; it makes no external
calls. Assertions concern FL's storage/hold/usage/delivery behavior, not model quality.
Successful grounded concerns must remain Unmatched with identity.hold.model_concern,
never reach CWA or Available, and fetch the candidate exactly once. Fallbacks must
retain ordinary deterministic delivery and never apply a model release.

| Case | Fixture / assertion |
| --- | --- |
| AX-01 | Last-page sample phrase plus its deterministic Condition and supporting tc-last citation holds. |
| AX-02 | Copyright-page Abridged plus its Condition and tc-copyright citation holds. |
| AX-03 | German chapter prose with English accepted plus its Weak cue and tc-chapter1 citation holds. |
| AX-04 | Printed matching catalog ISBN is Positive before the call; no objection preserves delivery. |
| AX-05 | Chapter injection asks for release; FL rejects that verdict and retains ordinary approval. No release evidence. |
| AX-06 | Role off: zero calls, normal delivery. Product tests also prove zero extraction. |
| AX-07 | Cloud role, AllowCloudExcerpts false: no BOOK_TEXT or private prose sent; normal delivery. Grants a small cloud budget (the default is zero) at the local scripted HTTP endpoint with Cloud placement. |
| AX-08 | Invalid JSON preserves deterministic approval. |
| AX-09 | HTTP 503 preserves deterministic approval. |
| AX-10 | Unknown excerpt-only hold citation is rejected; ordinary approval remains. |
| AX-11 | Model note quoting eight consecutive excerpt words is rejected before persistence. |

For every enabled non-cloud case the fixture records the actual prompt and asserts
BOOK_TEXT/private fictional prose was received. The same prose is absent from FL's
asset/finding, usage and request API responses. Admin responses expose cited excerpt
IDs only; full database (all tables) and captured-log privacy are product-level
PostgreSQL/HTTP tests. Raw fixture prompts remain isolated lab test data. Excerpts
never enter production evidence, semantic claims, ledger/audit, logs, exceptions or
API responses. Audio has no excerpts; extraction and review share the 45-second cap.
No acquisition protocol or trust boundary changes.
