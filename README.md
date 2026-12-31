# family-librarian-lab

Deterministic integration-test harness for [Family Librarian](https://github.com/jake1164/family-librarian),
built on top of [se-lab](https://github.com/Sydney-Elvis/se-lab).

## Status

This repo is a scaffold. It's the second consumer of se-lab, developed in parallel with the
m3undle-lab migration specifically so se-lab's abstractions get validated against two different
products before either is fully committed to — see se-lab's `.ai_docs/roadmap.md` (Phase 1b) for
the plan and current status.

The proposed Family Librarian test profiles, scenario matrix, and implementation
order are in [the integration-test design](docs/01-family-librarian-integration-test-design.md).

The read-only metadata comparison tool (how to start its local page, read a result and compare two runs)
is described in [the metadata comparison lab runbook](docs/03-metadata-comparison-lab.md).

## Base lifecycle (implementation-order step 1)

The initial `base` profile starts only Family Librarian, PostgreSQL, and ClamAV.
The lab is self-contained: `build`/`up`/`run` check Family Librarian's source out
to `repos/family-librarian` themselves (mirroring m3undle-lab-public), so there
is no separate, externally-managed checkout to point at. Its Compose file lives
in this repository so every run receives project-scoped networks and named
volumes rather than sharing the product checkout's development stack.

```bash
# First-time environment setup (venv + dependencies) is se-lab's job, not
# duplicated here. See se-lab/README.md's Quick Start for the manual venv
# steps, or run `se-lab/scripts/setup_vm.sh --product-name family-librarian
# --env-prefix FAMILY_LIBRARIAN` on a fresh host (also runs a preflight check).

cp se-lab/lab.env.example lab.env
# Add the FAMILY_LIBRARIAN_* values from lab.env.example to lab.env.

./lab up mybranch     # check out, build, deploy, and leave running for manual testing
./lab status
./lab base down        # stop just the standard `up` project
./lab clean-books      # start Family Librarian over (empty DB + storage); CWA/ABS/providers keep running
./lab clean-cwa        # remove every book from the lab's CWA
./lab clean-abs        # remove every audiobook from the lab's Audiobookshelf
./lab clean-library    # clean-abs + clean-cwa + clean-books (requeue-books then requests the saved books again)
./lab seed-questions    # one request per Phase 5 question kind (invented books), for trying the cards/Matrix by hand
./lab requeue-books   # after clean-books + provider registration: request the saved books again (--todo: only formats not Available)

# Run each base/security case in its own fresh, isolated Compose project.
./lab run --test-group base

./lab down             # or: stop everything -- `up`, any `--keep`-ed run projects, all of it
```

`up [target]`/`build [target]` resolve `target` as a tag first, then a branch
(same convention as m3undle-lab-public), and default to refreshing whatever
branch is already checked out in `repos/family-librarian` if no target is
given. Because the checkout is lab-managed and fetches from GitHub, a branch
under local, uncommitted development needs to be pushed before `./lab up
<branch>` can see it -- same workflow as m3undle-lab-public.

The lab checkout itself is a deployment target: change it in git and update it with `./lab sync` (a
snapshot-first `git pull --ff-only`; `--stash` sets uncommitted edits aside instead of discarding them). Any
uncommitted edit to a tracked file is announced by every `./lab` command and saved under `refs/lab-snapshots/`;
see `AGENTS.md` for the rules and `LOCAL_EDITS.md` for declaring a deliberate, temporary host edit.

By default the connection details printed by `up` use `127.0.0.1`. Set
se-lab's generic `LAB_EXTERNAL_HOST=toontown-int-srv2` in `lab.env` (or the
process environment) so every product lab uses hosted links such as
`http://toontown-int-srv2:18378`; it changes only displayed links, not the
lab's local readiness checks.

`./lab base down` tears down what `./lab up` started; it defaults to the same
standard project name `up` uses, so no `--project-name` is needed for the
common case. se-lab's generic top-level `./lab down` is the broader hammer:
it sweeps and stops *every* Compose project docker knows about for this
product -- the `up` project, any `--keep`-ed `./lab run` case project left
behind for investigation, a crashed/interrupted run's leftovers, all of it --
by name, without needing this lab's profile-gated, repo-root Compose file at
all. Named volumes (Postgres data, etc.) are kept by either command; pass
`./lab down --clean-volumes` to also wipe them. To wipe only Family Librarian's own data and keep everything else running, use
`./lab clean-books` (below). `./lab base down
--all-projects` still exists and does the same sweep as `./lab down`, kept
for backwards compatibility.

`./lab clean-books` starts Family Librarian over without tearing the stack down: it removes only FL's own
Postgres and storage volumes (`<project>_postgres-data`, `<project>_family-librarian-data`), recreates
`postgres`/`migrate`/`family-librarian` from the already-built image (no rebuild), and waits for readiness.
It asks for a typed `yes` first (`--yes` skips that; it is required without a terminal).

What survives, because it is slow to rebuild:

- **Project Gutenberg catalogue** (~20 min to import; ~2.2M rows in FL's own `gutenberg` schema). It is dumped
  to `runtime/clean-books/` before anything is deleted, restored after `migrate` recreates the empty tables,
  and the per-table row counts are checked. If the save fails nothing is deleted; if the restore fails the
  dump is kept and its path printed. Pass `--wipe-gutenberg` to discard it as well.
- **Anna's Archive** (its multi-hour SQLite build) lives in bind mounts under `/data/annas`, never in a
  volume this command touches.
- CWA, ABS, Matrix, the provider stacks, the shared ClamAV, and files already in the shared `cwa-ingest`
  volume keep running and keep their data.

What is lost: users, settings, and provider registrations (they live in FL's database). Re-run
`./lab base register-external-provider --ep <name>` as needed (AI settings are re-applied from lab.env's
`FAMILY_LIBRARIAN_LAB_AI_*` when set; see `lab.env.example`). For a wipe of
everything, use `./lab down --clean-volumes`.

`./lab run` discovers suites through se-lab and defaults to `--test-group all` — every
suite, matching se-lab's own `select_suites()` default and the legacy m3undle-lab
convention (`./lab run <branch>` runs everything; narrow down explicitly, not the other
way around). Candidate-triage, artifact-decision, artifact-release and artifact-excerpt
reuse one compatible application/fixture stack across their cases and suite boundaries. They retire previous
requests/downloads through the admin API, use case-scoped provider identities to isolate
semantic caches, empty the destination, and assert case-local asset and usage evidence.
A failed case/reset retires that stack before the next case. Other suites currently use
fresh projects under an explicit lifecycle audit; new cases cannot silently inherit that
exception. PostgreSQL, ClamAV and CWA are shared across the run. Every case retains its
own deployment evidence and redacted API trace; the final manifest records group starts,
reuse counts and case/suite durations. `--keep` preserves projects for investigation, and `--skip-build` uses an
image built by an earlier `./lab build`/`./lab up`. Use `--test-group base` to narrow to
one group, or `--case SEC-02` to run one registered scenario while investigating a
failure.

Family Librarian limits how many books can be requested per day, and cancelled requests still
count. Testing would run into that, so every app the lab sets up (suite scenarios, `./lab up`
and `clean-books`) has the household and per-user daily request quotas turned off through the
normal admin API. Outstanding limits, concurrency and the pause switches are left alone. To
test the quotas, save your own values under Settings > Acquisition limits: once anything has
been saved there, the lab leaves the limits as they are. Older product builds without these
limits are unaffected.

Automated scenarios enable the sample metadata catalog with
`FAMILY_LIBRARIAN_DEMO_PROVIDER_ENABLED=true` so their fixed book fixtures can be
resolved even when the product's Development settings disable it. This override
is scoped to `./lab run`; it does not edit `lab.env`. For manual `./lab up`, the
catalog stays off by default; set `FAMILY_LIBRARIAN_DEMO_PROVIDER_ENABLED=true`
in `lab.env` to enable it there too.

Every `./lab run`, including `--skip-build` and single-case runs, first starts a
disposable prerequisite scenario. It checks migrations, app/scanner readiness,
administrator login and antiforgery, installed provider states, the request-format
API, and all demo records used by the suites. A failed check stops before
the main cases and saves a failed run report plus
`results-run-prerequisites.json` pointing to its deployment logs and API trace.

Automated scenarios use one test configuration policy: local login and the demo
catalog are enabled; live metadata sources, general chat, interaction alerts,
and model debug capture are disabled. CWA uses the disposable mail catcher and
fake Kindle addresses even if manual `lab.env` settings specify real ones.
Each suite supplies its controlled TLS, question, provider, or model fixtures
and enables integrations through the real admin API when needed. Suite settings
are reset at the next suite boundary, and configured ebook/audiobook destinations
must pass request-readiness checks before the case starts. Manual `./lab up`
settings are preserved. The unit setup audit covers every registered suite and
requires new suites to declare their prerequisites.

One CWA is shared by the whole run, with its library emptied before each case. If it stops working (it will not
start, Docker marks it unhealthy, a catalog search gets no answer, or its library cannot be emptied), the lab
replaces it once so that one hang does not fail every later case. The case during which it stopped keeps its own
result. Its logs and Docker state, including recent health checks, are saved first in
`results/<time>-shared-cwa-diagnostics/`, and the run summary says how often CWA was replaced. A replacement is a
reason to look at those files, even when every later case passes.

The disposable CWA has artifact rewriting, duplicate detection and automatic duplicate scans disabled through
its settings forms, with readback verification. Automatic duplicate scanning has an upstream
SQLite deadlock that can stop OPDS/HTTP responses after import; the lab independently asserts
exact destination counts and retains duplicate-import detection in its tests.

`./lab report failed` is provided by se-lab. It links a case's log folder only if the reported run created it. A case that failed before its
containers started has none. The run summary lists the product commit and the lab commit separately.

## CWA and Audiobookshelf destinations

`cwa-local` and `abs` are Compose profiles on top of `base`, adding real
[Calibre-Web-Automated](https://github.com/crocodilestick/calibre-web-automated) and
[Audiobookshelf](https://github.com/advplyr/audiobookshelf) containers. The same wiring
code (`_wire_destinations` in `family_librarian_lab/commands.py`) configures Family
Librarian to point at whichever of them is up, whether you're clicking around manually
or running the automated suites — one code path, not two hand-maintained copies of it:

```bash
# Manual testing: bring up base + CWA (or + Audiobookshelf, or both), already
# wired into Family Librarian -- nothing left to configure by hand.
./lab up --profile cwa-local
./lab up --profile abs
./lab base down

# Automated testing: one real case per destination (CWA-L-02, ABS-02 from the
# design doc), each in its own fresh, isolated project exactly like the base
# suites -- CWA/ABS come up and tear down with it.
./lab run --test-group cwa-local
./lab run --test-group abs
```

CWA ships a working default admin account (`admin` / `admin123`) — no bootstrap needed.
Audiobookshelf needs a first-run root user and a library pointed at its `/audiobooks`
folder; `AbsClient.ensure_bootstrapped()` does that idempotently before Family Librarian
is configured. Both images are pinned in `compose.base.yaml`
(`FAMILY_LIBRARIAN_CWA_IMAGE`/`FAMILY_LIBRARIAN_ABS_IMAGE` override them), same
convention as this project's other pinned dependency images.

This intentionally covers only the happy path for each destination — the full CWA/ABS
scenario matrix (restarts, interruptions, negative cases, `AUTO-*`, `SEC-*`, the
`CWA-C-*` correctness tests) stays as documented, larger follow-on work in
[the design doc](docs/01-family-librarian-integration-test-design.md).

## CWA over SFTP

`cwa-sftp-key` and `cwa-sftp-password` are Compose profiles on top of `base`, adding an
[atmoz/sftp](https://github.com/atmoz/sftp) sidecar in front of the same `cwa` service
`cwa-local` uses, exercising CWA's remote-ingest transport instead of the local
bind-mounted one. Only one of the two profiles is active per run; `configure_cwa_sftp`
in `family_librarian_lab/api.py` drives Family Librarian's real trust-on-first-test SSH
host-key flow (probe untrusted, trust the observed fingerprint, probe again) the same
way an admin would through the UI:

```bash
./lab up --profile cwa-sftp-key
./lab up --profile cwa-sftp-password
./lab base down

./lab run --test-group cwa-sftp-key
./lab run --test-group cwa-sftp-password
```

`cwa-sftp-key` covers the full CWA-S-01..06 matrix (trust-on-first-test, remote happy
path, authentication rejection, host-key change, interruption, and independent-catalog-
outage); `cwa-sftp-password` re-runs CWA-S-02/03 under the alternative auth mode. Both
CWA-S-03 cases (authentication rejection) create their ebook request *before* breaking
the credential, not after — `BookRequestService`'s format-readiness gate (product commit
`acb1ff7`) resets a destination's "ready" state on any settings mutation, so breaking the
credential first blocks request creation before the transport-layer behavior these cases
actually test ever runs. Key-mode authentication uses a disposable host-local test
keypair generated automatically under `runtime/` (gitignored, not real deployment
material); password mode uses `FAMILY_LIBRARIAN_SFTP_PASSWORD` from `lab.env`.

## Gutenberg local catalog

`gutenberg` is a Compose profile on top of `base`, adding an HTTPS fixture server
(`gutenberg-fixture`) that serves a small, deterministic RDF archive/feed in place of the
real `gutenberg.org`. This isn't optional plumbing: `GutenbergCatalogOptions`/
`GutenbergMirrorOptions` require every configured archive/mirror URL to be absolute
HTTPS, enforced at startup with no bypass, so the fixture server needs a real certificate
family-librarian is made to trust, not a plain HTTP stand-in. `ensure_gutenberg_fixture_tls()`
in `family_librarian_lab/commands.py` generates a self-signed CA once, appends it to the
app image's own real trust bundle (never replaces it), and points it only at scenarios in
this suite via `SSL_CERT_FILE` — every other suite is unaffected either way:

```bash
./lab run --test-group gutenberg
```

There's no `./lab up --profile gutenberg` yet for manual poking — the fixture server and
certificate only exist for the duration of an automated suite run today.

Language and ownership regressions include `CWA-L-11`/`CWA-L-12`, `ABS-09`,
and `GUT-11`–`GUT-13`. They check real destination metadata, refusal to send
uncertain library matches, ordinary request creation, accepted Spanish bytes
reaching Available, and French bytes being held despite Spanish consent.
The catalog's language and the EPUB's language are checked separately.

Implemented: `GUT-01` (first sync from an empty catalog), `GUT-02` (search resolves from
the local Postgres catalog, never a live network call), `GUT-06` (a Sound-type record
never surfaces as an ebook option), `GUT-11`/`GUT-12` (ACCURACY-1/SELFSERV-1: a
same-title/author Gutenberg edition in a language other than English is never silently
auto-acquired by the real, unattended `AutomaticRequestFulfillmentHostedService`
background loop — it reaches a `PreferenceAmbiguity` review the requester can accept or
decline instead). Not yet implemented, with reasons — see
[the design doc](docs/01-family-librarian-integration-test-design.md#6-gutenberg-local-catalog-profile)
and `tests/test_gutenberg.py`'s own module docstring for the full detail: `GUT-05`
(the API response contract doesn't expose the field needed to verify format preference),
`GUT-03`/`GUT-04` (need a fixture mirror replicating Gutenberg's real per-mirror path
convention), `GUT-07..10` (need additional archive variants, and two of them hit the same
"not exposed via the API" problem as `GUT-05`).

## SMTP (outbound communications provider)

`smtp` is a Compose profile on top of `base`, adding a real, disposable
[Mailpit](https://github.com/axllent/mailpit) SMTP catcher. family-librarian's own test
suite never exercises `MailKitSmtpTestSender` for real — every in-repo test
force-registers a stub that always reports success — so this profile is the only place
that proves the actual connect/STARTTLS/authenticate/send path works, and the only place
that can independently verify a message actually arrived (Mailpit's own HTTP API,
`MailpitClient` in `family_librarian_lab/clients.py`), not just that Family Librarian says
it did.

`SmtpSettings` intentionally has no plaintext transport option, so STARTTLS is not
optional here either, not even for the happy path: `ensure_smtp_fixture_tls()` in
`family_librarian_lab/commands.py` generates a self-signed CA once (same "extend the app
image's own trust store, never replace it" approach as the Gutenberg fixture's own
`ensure_gutenberg_fixture_tls()`, kept as an independent CA/bundle so the two suites' own
`SSL_CERT_FILE` overrides never collide) and Mailpit is configured to require SMTP AUTH
against a fixed, committed credential (`docker/mailpit/smtp-auth-file`) — the only way to
get a real, deterministic authentication failure out of the app rather than faking one:

```bash
# Manual testing: brings up a real Mailpit, but does NOT pre-configure Family
# Librarian's SMTP settings -- unlike cwa-local/abs, SMTP configuration is the
# thing to manually exercise via the Communications admin page, not a
# prerequisite for something else.
./lab up --profile smtp
./lab base down

./lab run --test-group smtp
```

Implemented: `SMTP-01` (configure, real STARTTLS+AUTH test send, verified via Mailpit's
own API, then enable), `SMTP-02` (enabling requires a passing test of the *currently
saved* settings — any saved change discards an earlier pass, a test of unsaved values
does not count, and the enable request tests the saved settings itself, refusing a
broken password and otherwise delivering the test to the administrator),
`SMTP-03` (wrong credentials surface a real authentication failure),
`SMTP-04` (an unreachable host surfaces a real connection failure). Not covered, with
reasons — see `tests/test_smtp.py`'s own module docstring for the full detail:
`SmtpSecurityMode.SslOnConnect` (Mailpit's SMTP server only supports STARTTLS, not a
separate implicit-TLS listener), a server with no STARTTLS support at all (MailKit throws
`NotSupportedException` in that case, which `MailKitSmtpTestSender` doesn't catch — a real
product-robustness question, not scoped here), and the settings-backup HTTP API's
encrypted-JSON export/import (`SettingsBackupService`, distinct from `BASE-04`'s
pg_dump-based backup) — that has no lab coverage at all yet, for any setting, and is
tracked as its own item rather than built for SMTP alone.

### Outbound communications dispatcher (real notification trigger)

`SMTP-01..04` above only ever exercise the manual admin "send test email" probe. They
say nothing about the feature that actually motivated building the provider
abstraction: an administrator transitions a book request to Available or
NotAvailable, `BookRequestService.AdminTransitionAsync` enqueues an
`OutboundCommunication`, and a separate background hosted service
(`OutboundCommunicationDispatcherHostedService`, ~15s poll loop) later sends it
through `SmtpOutboundCommunicationProvider` — different code, different (asynchronous)
timing, and a distinct recipient-resolution path than the test-send probe. The
`communications` test group proves that real end-to-end path against the same `smtp`
profile/Mailpit fixture above, plus `cwa-local` (required for request *creation* itself
— `FormatReadinessService` gates a new ebook request on CWA being configured and
passing its own connection test, independent of SMTP entirely; `_wire_destinations()`
auto-configures it the same way `cwa-local`'s own suite relies on):

```bash
./lab run --test-group communications
```

Implemented: `COMM-01` (request becomes Available → a real email is delivered to the
requester), `COMM-02` (request becomes NotAvailable → same), `COMM-03` (SMTP left
unconfigured/disabled → the transition still succeeds and no message is ever sent — the
provider-failure-must-not-block-the-business-operation invariant, end to end). See
`tests/test_communications.py`'s own module docstring for the full detail, including why
`admin_transition_request()` driving `status="Available"` directly is a legitimate call
even though the admin UI never offers it as a button.

## Matrix (outbound + inbound communications provider)

`matrix` is a Compose profile on top of `base`, adding a real, disposable
[Continuwuity](https://continuwuity.org/) Matrix homeserver — the actively maintained
continuation of Conduwuit/Conduit, chosen after the original Conduit image was found, by
running it, to have a live `/sync` bug (a joined user's own sync kept reporting their room
under `invite` rather than `join`). family-librarian's own test suite never exercises
`HttpMatrixClient` for real — `IMatrixClient` is mocked in every in-repo test — so this
profile is the only place that proves the actual register/create-room/send/`sync` path
against a real homeserver, and the only place that drives a second, real Matrix client
acting as an ordinary household member to prove the inbound side too.

Unlike `smtp`, this profile **does** pre-configure and enable Family Librarian's Matrix
settings automatically, on both `./lab up --profile matrix` and every `matrix` suite case.
That's not a design inconsistency with SMTP's "leave it for manual exploration" choice — it's
forced by Continuwuity's own anti-abuse default: the very first account on a fresh instance
needs a one-time bootstrap token the homeserver prints to its own stdout, so there is no
"paste a homeserver URL into a blank admin page" state a human could usefully explore by hand
without lab automation reading that token first. `agent.simulators.matrix` (se-lab) supplies
both the fixture's env/image configuration and the `MatrixTestClient` used to register the
bot account, register a household-member test account, and drive the identity-link/reply
flow:

```bash
# Manual testing: brings up a real Continuwuity, registers a bot account, and
# configures+enables Family Librarian's Matrix settings automatically (see
# above for why, unlike smtp). A household test account and a paired,
# unlinked FL reader are also seeded -- link them via the Matrix settings
# page to explore the verification-code flow by hand.
./lab up --profile matrix
./lab base down

./lab run --test-group matrix
```

`./lab up --profile matrix` also starts **Element Web** (a browser Matrix client, pinned image,
default port 18009) locked to that homeserver, so the bot can be chatted with by hand: open the
printed Element link and sign in as `reader1` / `Admin123!`. Its `config.json` is generated under
`runtime/` for each host (the homeserver address must be the one a browser reaches, honoring
`LAB_EXTERNAL_HOST`). It is served over plain http, so Element may warn about encryption; chat in an
unencrypted direct message, which is all Family Librarian reads. To try Family Librarian's own chat
over Matrix, set the `FAMILY_LIBRARIAN_CONVERSATION_*` flags in `lab.env` (see `lab.env.example`),
run `./lab up --refresh`, and link `reader1@sydneyelvis.net` on the Matrix settings page.

The lab Compose service leaves Matrix interaction alerts disabled unless
`FAMILY_LIBRARIAN_PUBLIC_ORIGIN` is set in `lab.env`. Set it to the exact
Family Librarian origin opened in the browser (for example,
`http://toontown-int-srv2:18080` on that Development host). Compose passes the
same origin to both `Interaction:PublicOrigin` and
`RemoteView:AllowedOrigins`; after changing it, run `./lab up --refresh` so the
application container receives the settings. Without this value the app still
records waiting provider jobs and serves the in-app attention queue, but sends
no Matrix interaction alerts.

### First-time setup

`./lab up` also presets the **setup guidance** family members are shown: with `cwa-local`, the Kindle sender is
the address CWA's relay really sends from (set `FAMILY_LIBRARIAN_AMAZON_STORE` in `lab.env` to try another Amazon
store); with `matrix`, sign-in instructions and the Element Web address. The product's phone and computer app help
stays on, as on a real installation, so the QR code and download links can be looked over. They name this lab's
messaging server, which only the Element Web address can reach: no phone or desktop app can sign in to it. It also
creates one member with nothing set up
(`newmember@sydneyelvis.net`, plus a `newmember` Matrix account), printed as **First-time setup test member**.
Signing in as them opens the setup wizard, once; `./lab base down` and `up` again resets it. A product build
without the wizard still comes up: the presets are skipped with a message.

These presets and the cases that depend on them (`KIN-03`, `MTX-05` to `MTX-07`) need a product build with the
setup wizard. Phone apps and Amazon's own pages are not covered by the lab.

Implemented: `MTX-01` (configure/test/enable against a real homeserver), `MTX-02` (a wrong
bot access token surfaces a real connection failure, saved settings untouched), `MTX-03` (a
household member links their Matrix ID via the verification-code flow — a real bot DM, a
real reply, an exact-match check), `MTX-04` (the actual multi-provider claim: one
`RequestStatusChanged` transition independently reaches both a real Mailpit inbox and a real
Matrix DM for one requester with both providers enabled), `MTX-05` (a capitalized username alone links the
account on the bot's server), `MTX-06` (a new member is offered setup, is shown the real server and bot, links
using only that, and is then no longer asked) and `MTX-07` (an encrypted message before verification gets an
explanation, and the plain-text code still works) and `MTX-08` (a sixth connection code within
fifteen minutes is refused as a limit) and `MTX-09` (a cover photo with a question is answered, and a request
waits for the member's pick; needs a product build with photo questions). See `tests/test_matrix.py`'s own
module docstring for the full detail. Not covered, same blocker as `cwa-local`'s own
`KIN-01`/`KIN-02` gap (nothing in the app yet triggers a real Kindle send, so nothing produces
a real `DeliveryAttempt` to hang a confirmation ask off of): `KindleDeliveryConfirmationRequested`
actually reaching Matrix, the inbound yes/no reply driving `DeliveryAttemptService`, reply
idempotency, and the generic response to an unrecognized reply.

se-lab is included as a git submodule at `se-lab/`. After cloning:

```
git submodule update --init
```

## Before adding new lifecycle code here

Read se-lab's `docs/design.md` — specifically its "Guardrail: Where New Lifecycle Code Belongs"
section — before writing a new subprocess wrapper, env-file loader, `compose ps` parser, suite
selector, or status-report section in this repo. This lab was scaffolded ahead of that check and
ended up hand-rolling several things se-lab already provides (or now provides); an audit found a
real bug as a result (`_compose_service_health`'s JSON parsing only handled one of the two shapes
Compose emits). That's fixed, and the se-lab pin is now current (`da67e45`), so
`_compose_service_health` calls `agent.common.parse_compose_ps_json()` directly — no local
duplicate. `handle_run`'s suite/case selection already goes through `agent.suites.select_suites()`
too. Remaining known gaps:

- Route env/setting lookups through `agent.common.resolve_setting()` instead of this module's own
  `_load_lab_env()`, which silently ignores shell-environment overrides that `resolve_setting()`
  supports everywhere else.
- Consider an `agent.status.BaseStatus` subclass for `handle_status` once this lab's own compose
  lifecycle goes through `agent.common` rather than its own `_compose()`.

## Shared requests and specific versions

`ABS-08` uses two separately authenticated members submitting concurrently,
then the real automatic worker and HTTPS Gutenberg fixture to deliver one
three-track Audiobookshelf item. A shared narration exception must remain in
NeedsReview with no provider attempts or delivery through restart, bulk recheck,
and more than a complete worker polling interval. Both members retain their
shared request after restart. The ordinary request is the healthy-provider
positive control; the case does not invoke direct acquisition.

`COMM-04` checks real SMTP fanout to two active participants, excluding a withdrawn
participant and an unrelated member. It checks private notes and membership after
restart, then observes dispatcher restart for duplicate or unwanted messages.
These are integration cases registered with se-lab, not pytest test functions.

After committing the intended product and lab changes, run on `toontown-int-srv2`
from `/opt/family-librarian-lab`:

```bash
./lab run <product-branch> --test-group abs --case ABS-08
./lab run <product-branch> --test-group communications --case COMM-04
# Compatibility regressions affected by shared-request semantics:
./lab run <product-branch> --test-group abs --case ABS-03
./lab run <product-branch> --test-group base --case BASE-03
```

See the [coverage boundaries](docs/01-family-librarian-integration-test-design.md#shared-request-coverage-boundaries)
for what these cases do and do not establish. Adding a case is not evidence of a
passing live run; retain the resulting se-lab report for acceptance.

## Harness unit tests versus integration suites

Keep se-lab integration suite modules directly in `tests/`. Its runtime discovery
imports every `test_*.py` in that directory before selecting cases. Pytest-only
harness tests belong in `tests/unit/`, so running `./lab run` does not require
pytest on the deployment host.

For local development with pytest installed:

```bash
PYTHONPATH=se-lab:. .venv/bin/python -m pytest -q tests/unit
```

The discovery regression can also run without pytest:

```bash
PYTHONPATH=se-lab:. .venv/bin/python -m unittest discover -s tests/unit -p test_suite_discovery.py
```


## Phase 5 requester questions

Family Librarian asks the requester when the only copy found is a collection holding the book, an abridged copy, a copy
in another language, or part of a set (and, with saved preferences, skips the question). The lab runs every path against
FL's sample provider with its question fixtures switched on (`SAMPLE_PROVIDER_QUESTION_FIXTURES=1`, set by the suites and by
`seed-questions`; off everywhere else). The books are invented; `family_librarian_lab/question_cases.py` lists which
fixture reaches which path.

```
./lab run --test-group acquisition-questions     # Q-01..Q-13: web paths, shared requests, saved preferences
./lab run --test-group matrix                    # the Matrix suites, including Q-10 (answering by DM)
./lab seed-questions                             # leave one question of each kind open for manual testing
```

Both need the FL checkout the lab builds to be on a branch that has the fixtures (`samples/FamilyLibrarian.SampleProvider`
and the demo catalog), committed and pushed. Not covered: the 7-day reminder, `1`/`2` replies from Matrix (the shared
Matrix client cannot send a reply relation) and a non-participant's Matrix answer.


## Shared harness ownership

Compose execution/status, dependency stack recovery, run reporting, diagnostic redaction/capture, verified volume copies,
HTTP/polling, TLS/CRL/SSH fixtures, Element config and checkout/build identity mechanisms come from se-lab's
[shared consumer operations](se-lab/docs/design.md#shared-consumer-operations). This lab owns provider registry mappings,
book/reader workflows, destination configuration, database reset rules, readiness requirements and artifact metadata.

TLS fixtures retain a valid matching identity while services are reused. Expired or incomplete material is renewed by
the shared helper; consumer-specific `.pem` mount paths and trust-bundle locations stay the same.
