# External-provider plugins

## Purpose

This lab already has one external-provider integration built in for CI: `external-provider-fixture`, Family Librarian's own protocol-v2 conformance sample, wired via `--profile external-provider` (see `tests/test_external_provider.py`). That fixture is fake data and lives in the product repo itself.

This mechanism is for the opposite case: a real, private, third-party provider -- possibly more than one over time -- each with its own repo, its own real secrets, and sometimes a VPN sidecar for egress. Because `family-librarian-lab` is a public repo, **no tracked file may ever name a specific real provider, its upstream, or its secrets.** Every real provider's identity lives entirely in gitignored files you create locally; the tracked code (`family_librarian_lab/commands.py`) only knows how to read that data generically.

## What's tracked vs. what's yours to create

| Path | Tracked? | Contents |
| --- | --- | --- |
| `external-providers.local.yaml.example` | Yes (template) | Copy to `external-providers.local.yaml` |
| `external-providers.local.yaml` | No (gitignored) | One entry per real provider -- see fields below |
| `external-providers.overlay.local.yaml.example` | Yes (template) | Copy to `external-providers/<name>.local.yaml`, one per provider |
| `external-providers/<name>.local.yaml` | No (`external-providers/` is entirely gitignored) | That provider's own Compose services, real env var names, real secrets |
| `lab.env` | No (gitignored) | Generic `FAMILY_LIBRARIAN_<NAME>_*` values the registry/overlay files above read |

## Setup steps

1. `cp external-providers.local.yaml.example external-providers.local.yaml` and fill in one `providers:` entry for your real provider. Field reference:
   - `name` -- a short local id, your own choice. This is the value you pass to every `--ep NAME` flag below.
   - `repo_url` -- the private repo to check out. Landed at its own keyed checkout (`repos/keyed/<name>`, separate from Family Librarian's own `repos/family-librarian`) so multiple providers never collide.
   - `aliases` -- optional; former spellings of `name` that `--ep` still accepts after a rename. An alias resolves to the entry (and its keyed checkout under the canonical `name`) and prints one deprecation warning per run. Remove it once operators and scripts have moved.
   - `volume_migrations` -- optional list of `{from: <old volume key>, to: <new volume key>}` for volume keys renamed in the provider's overlay. See "Renaming a provider".
   - `branch` -- optional; the branch `up --ep <name>` switches the checkout to on every run. Omit it to keep refreshing whatever branch the checkout is already on. `--ep <name>@<branch>` overrides it for one run.
   - `compose_file` -- path to that provider's own overlay, normally `external-providers/<name>.local.yaml`.
   - `supporting_compose_files` -- optional list of shared overlays, loaded before the provider overlay and deduplicated when multiple providers use one VPN.
   - `internal_url` -- where Family Librarian reaches this provider over the Compose network. If the provider has a VPN sidecar, this **must** be the sidecar's own service name (`network_mode: "service:<vpn>"` means the app has no network identity of its own -- see the overlay example's comments).
   - `app_service` -- the provider's own app container, used for `compose exec` (metadata sync) and restarts.
   - `vpn_service` -- optional; omit entirely for a provider with no VPN requirement.
   - `companion_services` -- optional list of *other* services that share the VPN sidecar's network namespace (a provider that ships its own downloader or indexer manager inside the tunnel). Restarted after the sidecar by `restart-external-provider`, including when another provider sharing that sidecar is selected, and reported by `status` as `degraded` if one is down.
   - `source_dir_env` -- the env var name (pick anything under `FAMILY_LIBRARIAN_<NAME>_*`) that the overlay's `build: context:` reads.
   - `api_key_env` -- the env var name in `lab.env` holding the bearer token Family Librarian should send this provider.
   - `sync_command` / `rebuild_command` -- optional; omit either (or both) if the provider has no such step.
2. `cp external-providers.overlay.local.yaml.example external-providers/<name>.local.yaml` and fill in the real Compose services: real image, real container-facing env var names, real volumes. Keep every literal secret and real env-var name in this file only -- read it from a generic `FAMILY_LIBRARIAN_<NAME>_*` variable in `lab.env`, never hardcode it here.
3. Add every variable the overlay references to `lab.env` (not `lab.env.example` -- that file is tracked and must stay generic; see its own comment block).
4. `./lab up --ep <name>` -- brings up the base profile plus this provider's overlay. Checks out the provider's source (if `repo_url` is set), refreshing it to the latest commit on every run -- on `<branch>` if you pass `--ep <name>@<branch>`, else on the registry's `branch:` if set, else on the checkout's current branch -- then builds its image and waits for the stack to be healthy.
5. `./lab base register-external-provider --ep <name>` -- registers the provider with Family Librarian (create, set API key, test connection, enable). Deliberately separate from `up`: this makes a real, live call against the provider's own upstream, which can be slow or hang (a VPN-gated provider refuses rather than silently bypassing a missing VPN).
6. `./lab base sync-external-provider-metadata --ep <name>` -- if the provider has `sync_command`/`rebuild_command` configured, runs them inside the running app container. This is a one-time, persistent-volume operation against potentially real, slow, live data -- re-running `up`/`run` reuses the already-populated data volume rather than re-syncing.

## Known limitation: VPN sidecar restarts

If a provider's VPN sidecar container restarts for any reason, the app container sharing its network namespace (and any `companion_services`) goes silently network-dead -- `network_mode: "service:<vpn>"` binds to a specific namespace instance that doesn't survive the sidecar being recreated, and there's no autoheal for this yet. Run `./lab base restart-external-provider --ep <name>` (restarts the sidecar, then all companions and apps using it, in that order) if a provider that was working suddenly can't reach anything.

## Tearing down

`./lab base down` removes provider containers too, via Compose's own `--remove-orphans` (they're "orphans" relative to a down invocation that doesn't pass the provider's overlay file) -- no separate teardown command needed. Providers deployed as `stacks` are stopped by the same command.

## Providers that bring their own stack

A provider's own repo may ship a `compose.*.yml` for *its* standalone development (its own Compose project name, published ports, helper scripts). Those files are not this lab: this lab never reads them and their project name is unrelated to the `family-librarian-lab` project. Whatever the provider needs at runtime -- extra services, volumes, secrets -- is re-declared in `external-providers/<name>.local.yaml`, so the whole stack joins the lab's project and network and is torn down with `./lab base down`.

A provider that needs more than its own container (e.g. an indexer manager and downloaders that must egress through the same VPN tunnel) lists the extras in `companion_services`. Two things to get right in its overlay:

- Every service that shares the tunnel uses `network_mode: "service:<vpn>"`, so ports are published on the sidecar (Compose refuses `ports:` combined with `network_mode: service:*`) and any two listeners in the namespace need distinct ports.
- Anything that has to exist before `up --wait` can succeed (a config file, a directory owned by the right uid) must be created by a run-once init service the dependent container waits on with `condition: service_completed_successfully`. A manual post-`up` setup script cannot work: `up` waits for healthchecks and fails first.

## Providers deployed as separate Compose projects

Use this when the lab should look like a deployment made of several projects, such as a VPN gateway project that other projects join, with some of their services inside it and some on an ordinary network. A registry entry lists them in `stacks`, each with a fixed Compose `project` name and its own complete `compose_file`:

- Order matters. The first stack is the one the others depend on and the last holds `app_service`. Providers that name the same project share it, and must give it the same file.
- Each file is run on its own, without `compose.base.yaml`, with `lab.env` for interpolation. Relative paths resolve from the file's own directory. `compose_file` on the entry is optional and, if given, is still an overlay of the lab project.
- Family Librarian is in a different project, so `internal_url` is a port the stack publishes on the lab host, reached by the host's LAN address. The host's own name can resolve to a loopback address inside a container.
- Cross-project joins use fixed names: `container_name` with `network_mode: "container:<name>"` for a service inside a gateway, and a named network declared `external: true` for a service beside it. A service beside the gateway must not use `depends_on` across projects, so it has to cope with the gateway being absent.
- Name each project `family-librarian-lab-<something>`, so it is recognisably the lab's.

`up --ep` brings the stacks up before the lab project. Compose does not notice across projects that a gateway container was replaced, so when a provider's first stack changes, the stacks after it are recreated, including the running stacks of providers you did not select that are built on it. `restart-external-provider` recreates the first stack and every running stack built on it; use it after restarting or recreating a gateway by hand. `status` lists each stack. `base down` stops them, dependents first, and keeps their volumes; `base down --all-projects` removes their volumes as it does the lab project's. `base down --project-name <other>` leaves them alone.

Moving an existing provider into stacks changes its volume names, because Compose prefixes them with the project name. To keep its data, either declare each old volume in the new file as `external: true` with the old `name:`, or copy it by hand before the first `up`.

## Shared VPN and management links

When providers share a VPN, declare its Compose service in one local supporting overlay and list that file in each provider's `supporting_compose_files`. Give the VPN a neutral service name. Publish each provider's distinct listener port on the VPN service. A single provider's `up --ep` must include its supporting overlay. `up --ep` leaves other providers running rather than removing them as Compose orphans; use `base down` for full teardown.

`LAB_EXTERNAL_HOST` is the browser-facing host name. Provider overlays construct their absolute management URL from that host, their published admin port, and the provider's `/admin` path; the internal provider URL remains the Compose service address. Do not reuse Family Librarian's `FAMILY_LIBRARIAN_PUBLIC_ORIGIN` for a provider on another port. Keep indexer and downloader UIs bound to loopback even when the provider admin port is reachable remotely. Read every credential from `lab.env` with a required interpolation; do not put literal credential fallbacks in an overlay.

## Renaming a provider

Rename the registry `name` (the canonical `--ep` value) and list the old spelling under `aliases`. Compose derives a volume's name from its key, so renaming a key in the overlay would silently bind an empty new volume and the provider's persistent state would appear lost. To rename one safely, rename the key in the overlay and list it under `volume_migrations`. On the next `up --ep`, the lab stops the provider app, copies the old volume's content into the new one (created with the Compose labels), verifies file hashes, modes and owners match, and writes a `.lab-migrated-from-<old key>` marker in the new volume. The old volume is never modified or deleted; it is the rollback copy (remove it by hand once you are satisfied). The step is a no-op once the marker exists, and it refuses to run if the new volume already holds data the lab did not migrate or if another container uses the old volume. A renamed `name` also lands the source in a new keyed checkout (`repos/keyed/<new-name>`); the old one is left in place for rollback. Registration with Family Librarian is keyed by its own provider id and is not touched by a registry rename -- change the display label with the admin UI instead of re-running `register-external-provider`, which would create a second registration.

## Supervised approval group (`supervised-provider`)

`./lab run --test-group supervised-provider` proves the approval workflow end to end across the product boundary: FL's supervised search, an administrator's approval, the provider's eligibility checks and downloader (both simulated), the provider's independent staging, and FL's validation and delivery to CWA. It uses the provider's own supervised **test runtime**, never its production image, and never a real source. Eligibility is whatever each case sets through the runtime's authenticated `/test/*` controls (`reset`, `control`, `state`).

`./lab run` builds that test runtime itself, before any suite starts. Declare it once on the provider's registry entry (`external-providers.local.yaml`, untracked):

```yaml
    supervised_runtime:
      dockerfile: tests/Dockerfile.supervised-runtime   # the test layer, a path inside the provider's repo
      base_build_arg: PROVIDER_BASE                     # build argument that takes the provider's own production image
```

The lab checks out the provider at the entry's `branch` (so `lab run main` tests main with main), builds the provider's production image, then builds the test layer on exactly that image. Both are tagged with the provider commit, so a run at an unchanged commit builds nothing. To test a provider branch other than the registry's, for one run only, pass `--supervised-ref <branch>`. `--skip-build` reuses the existing provider checkout (and still builds the image if that commit has none). A build failure, a missing `supervised_runtime`, or two providers declaring one stops the run in its first seconds and says why. This applies whenever the selection includes `supervised-provider`: a full `./lab run` always does, and because the warm suites share one stack, candidate-triage and the artifact suites need the image too.

To supply an image yourself instead, build it from the provider's source and set, in `lab.env` (an image you name always wins and is only checked to exist):

- `FAMILY_LIBRARIAN_SUPERVISED_PROVIDER_IMAGE` -- the test runtime image you built. It is never pulled; if it does not exist locally the run stops before any suite starts.
- `FAMILY_LIBRARIAN_SUPERVISED_PROVIDER_API_KEY` -- optional; only if the image is started with a key other than its fixture default. It must match what the image's health check reads.
- `FAMILY_LIBRARIAN_SUPERVISED_PROVIDER_HOST_PORT` -- optional host port for the controls (default 18093).

The group is warm: one stack for all cases, the previous case's requests and jobs retired and CWA emptied before each, and a runtime `reset` that does not restart the container (it returns 409 while a submission is unresolved, which fails the case). The runtime exposes no eligibility reader of its own to production: the production image keeps its fail-closed reader.
