"""Base-profile lifecycle commands for the Family Librarian lab.

This module intentionally uses only se-lab's documented command-registration
extension point.  Compose topology, readiness semantics, and artifact content
are product-lab responsibilities.
"""

from __future__ import annotations

import argparse
import base64
import functools
import json
import os
import re
import select
import subprocess
import sys
import time
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Sequence
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

from agent import common as lab_common, registry
from agent.planning import RunPlan, RunReport
from agent.simulators import matrix as matrix_fixture
from agent.suites import CaseFunc, Suite, SuiteRunResult, SuitesRunSummary, discover_suites, run_suites, select_suites

from family_librarian_lab import clients, gutenberg_fixtures, question_cases, request_snapshot, scenario_reuse
from family_librarian_lab.api import FamilyLibrarianApi

if TYPE_CHECKING:
    from agent.scenario_groups import ScenarioGroup


REPO_ROOT = Path(__file__).resolve().parents[1]
COMPOSE_FILE = REPO_ROOT / "compose.base.yaml"
LAB_ENV_FILE = REPO_ROOT / "lab.env"
RESULTS_ROOT = REPO_ROOT / "results"
TESTS_ROOT = REPO_ROOT / "tests"
PROFILE = "base"
ALL_PROFILES = (
    PROFILE,
    clients.CWA_PROFILE,
    clients.ABS_PROFILE,
    clients.CWA_SFTP_PROFILE_KEY,
    clients.CWA_SFTP_PROFILE_PASSWORD,
    clients.GUTENBERG_PROFILE,
    clients.SMTP_PROFILE,
    clients.MATRIX_PROFILE,
    # Must list every profile a scenario can enable: `down` only removes
    # services in an active profile, so a missing one leaks its containers.
    # This one was missing, and EXTPROV-01's fixture kept host port 18091,
    # failing EXTPROV-02..04 at `up` (2026-09-30).
    clients.EXTERNAL_PROVIDER_PROFILE,
    clients.SEARCH_REVIEW_PROFILE,
    clients.SUPERVISED_PROVIDER_PROFILE,
)
EXTERNAL_PROVIDER_FIXTURE_SERVICE = "external-provider-fixture"
#: Every compose service built from FAMILY_LIBRARIAN_SOURCE_DIR; `lab run`
#: rebuilds all of them. One left out keeps its first image forever: the
#: sample-provider fixture ran a broken EPUB for a day after it was fixed
#: (image dated 2026-09-30 02:10 still in use by the 20:43 run).
SOURCE_BUILT_SERVICES = ("family-librarian", "migrate", EXTERNAL_PROVIDER_FIXTURE_SERVICE)
SHARED_CLAMAV_PROFILE = "shared-clamav"
SHARED_CLAMAV_PROJECT = "family-librarian-lab-shared-clamav"
DEFAULT_SHARED_CLAMAV_HOST_PORT = "13310"
SFTP_KEY_DIR = REPO_ROOT / "runtime" / "sftp-test-key"
ELEMENT_CONFIG_DIR = REPO_ROOT / "runtime" / "element"
GUTENBERG_TLS_DIR = REPO_ROOT / "runtime" / "gutenberg-tls"
GUTENBERG_CA_BUNDLE_PATH = GUTENBERG_TLS_DIR / "ca-bundle.pem"
GUTENBERG_FIXTURE_ROOT = REPO_ROOT / "runtime" / "gutenberg-fixture-root"
SMTP_TLS_DIR = REPO_ROOT / "runtime" / "smtp-tls"
SMTP_CA_BUNDLE_PATH = SMTP_TLS_DIR / "ca-bundle.pem"
DEFAULT_HOST_PORT = 18080
DEFAULT_REPO_URL = "git@github.com:jake1164/family-librarian.git"
_SECRET_NAMES = (
    "FAMILY_LIBRARIAN_POSTGRES_PASSWORD",
    "FAMILY_LIBRARIAN_ADMIN_PASSWORD",
)
EXTERNAL_PROVIDERS_REGISTRY_FILE = "external-providers.local.yaml"


@dataclass(slots=True, frozen=True)
class ProviderStack:
    """A Compose project of its own that a provider is deployed as, outside the lab project."""

    project: str
    compose_file: str


@dataclass(slots=True, frozen=True)
class ProviderConfig:
    """One entry from external-providers.local.yaml (gitignored, never
    committed -- see that file's own comments for the full field reference).
    Every real, private external-provider integration this lab supports is
    data here, not code: this lab's own source never names a specific
    provider, so adding a second or third one means editing only this
    untracked registry and dropping in its own untracked Compose overlay."""

    name: str
    # The provider's overlay in the lab project. None when it is deployed entirely as `stacks`.
    compose_file: str | None
    internal_url: str
    app_service: str
    repo_url: str | None = None
    branch: str | None = None
    source_dir_env: str | None = None
    api_key_env: str | None = None
    vpn_service: str | None = None
    # Overlays this provider's own overlay depends on (typically a VPN sidecar several providers share).
    # Loaded before the provider's own file, and de-duplicated across providers by _provider_compose_files().
    supporting_compose_files: list[str] | None = None
    # Other containers that share the VPN sidecar's network namespace
    # (network_mode: service:<vpn>) besides the app itself -- e.g. a provider
    # whose downloaders must egress through the same tunnel. They go
    # network-dead exactly like the app does when the sidecar is recreated, so
    # restart-external-provider must bounce them too, and status must notice
    # when one is down.
    companion_services: list[str] | None = None
    sync_command: list[str] | None = None
    rebuild_command: list[str] | None = None
    # Former selector spellings still accepted by `--ep` after the provider was renamed. Using one works but
    # prints a single deprecation warning naming the canonical `name`.
    aliases: list[str] | None = None
    # Compose volume keys renamed in the provider's overlay: [{"from": old_key, "to": new_key}]. Compose names
    # a volume `<project>_<key>`, so a renamed key would silently bind an empty volume. `up --ep` copies the
    # old volume's content into the new one first (see _migrate_provider_volumes) and never deletes the old.
    volume_migrations: list[dict[str, str]] | None = None
    # Compose projects of their own, in start order, for a deployment that is not one project: for example a
    # VPN gateway project that other projects join. The first is the one the rest depend on; the last holds
    # app_service. Two providers naming the same project share it.
    stacks: tuple[ProviderStack, ...] | None = None
    # Declares that this provider's source can build a supervised-acquisition test runtime for the
    # `supervised-provider` suite (see _ensure_supervised_provider_image): `dockerfile` is the test layer, a path
    # inside the provider's repo, and `base_build_arg` is the build argument that layer takes the provider's own
    # production image through.
    supervised_runtime: dict[str, str] | None = None


def _load_stacks(entry: dict) -> tuple[ProviderStack, ...] | None:
    declared = entry.get("stacks")
    if not declared:
        return None
    stacks = tuple(ProviderStack(project=item["project"], compose_file=item["compose_file"]) for item in declared)
    for stack in stacks:
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", stack.project):
            raise SystemExit(
                f"{EXTERNAL_PROVIDERS_REGISTRY_FILE}: {stack.project!r} is not a valid Compose project name."
            )
    return stacks


def _load_supervised_runtime(entry: dict) -> dict[str, str] | None:
    declared = entry.get("supervised_runtime")
    if not declared:
        return None
    missing = [key for key in ("dockerfile", "base_build_arg") if not declared.get(key)]
    if missing:
        raise SystemExit(
            f"{EXTERNAL_PROVIDERS_REGISTRY_FILE}: provider {entry.get('name')!r} supervised_runtime is missing "
            f"{', '.join(missing)}. Required: dockerfile (path in the provider's repo) and base_build_arg."
        )
    return {"dockerfile": declared["dockerfile"], "base_build_arg": declared["base_build_arg"]}


def _load_provider_registry() -> dict[str, ProviderConfig]:
    data = lab_common.load_local_registry(EXTERNAL_PROVIDERS_REGISTRY_FILE)
    if not data:
        return {}
    providers: dict[str, ProviderConfig] = {}
    for entry in data.get("providers", []):
        try:
            stacks = _load_stacks(entry)
            cfg = ProviderConfig(
                name=entry["name"],
                compose_file=entry.get("compose_file") if stacks else entry["compose_file"],
                stacks=stacks,
                internal_url=entry["internal_url"],
                app_service=entry["app_service"],
                repo_url=entry.get("repo_url"),
                branch=entry.get("branch"),
                source_dir_env=entry.get("source_dir_env"),
                api_key_env=entry.get("api_key_env"),
                vpn_service=entry.get("vpn_service"),
                supporting_compose_files=entry.get("supporting_compose_files"),
                companion_services=entry.get("companion_services"),
                sync_command=entry.get("sync_command"),
                rebuild_command=entry.get("rebuild_command"),
                aliases=entry.get("aliases"),
                volume_migrations=entry.get("volume_migrations"),
                supervised_runtime=_load_supervised_runtime(entry),
            )
        except KeyError as exc:
            raise SystemExit(
                f"{EXTERNAL_PROVIDERS_REGISTRY_FILE}: a provider entry is missing required field {exc}. "
                "Required: name, internal_url, app_service, and compose_file or stacks "
                "(each stack with project and compose_file)."
            ) from None
        providers[cfg.name] = cfg
    return providers


_WARNED_ALIASES: set[str] = set()


def _provider_selector_names() -> list[str]:
    """Every spelling `--ep` accepts: canonical names plus deprecated aliases."""
    providers = _load_provider_registry()
    return sorted({*providers, *(alias for cfg in providers.values() for alias in cfg.aliases or ())})


def _require_provider(name: str) -> ProviderConfig:
    providers = _load_provider_registry()
    if name in providers:
        return providers[name]
    for cfg in providers.values():
        if name in (cfg.aliases or ()):
            if name not in _WARNED_ALIASES:
                _WARNED_ALIASES.add(name)
                print(
                    f"warning: --ep {name!r} is deprecated; use --ep {cfg.name!r}. The old spelling still works "
                    "for now.",
                    file=sys.stderr, flush=True,
                )
            return cfg
    raise SystemExit(
        f"No provider named {name!r} in {EXTERNAL_PROVIDERS_REGISTRY_FILE} "
        f"(known: {', '.join(sorted(providers)) or 'none configured'})."
    )


def _parse_ep_spec(spec: str) -> tuple[str, str | None]:
    """`--ep NAME` or `--ep NAME@BRANCH`. Provider names are local ids from
    the registry and never contain '@'; branch names may contain '/'."""
    name, sep, branch = spec.partition("@")
    if sep and not branch:
        raise SystemExit(f"--ep {spec!r}: expected NAME@BRANCH, got an empty branch.")
    return name, branch or None


def _git_prepare_keyed_branch(branch: str, key: str) -> None:
    """Keyed twin of se-lab's git_prepare_branch(), which only ever targets
    Family Librarian's own (unkeyed) checkout."""
    target = lab_common.repo_dir(key=key)
    lab_common.run(["git", "fetch", "--prune", "origin"], cwd=target)
    lab_common.git_assert_remote_branch(branch, key)
    lab_common.run(["git", "reset", "--hard"], cwd=target)
    lab_common.run(["git", "clean", "-ffdx"], cwd=target)
    lab_common.run(["git", "checkout", "-B", branch, f"origin/{branch}"], cwd=target)
    lab_common.run(["git", "reset", "--hard", f"origin/{branch}"], cwd=target)


def _provider_compose_files(providers: Sequence[ProviderConfig]) -> list[Path]:
    """Every overlay the given providers need, in load order, each file once.

    A provider's supporting overlays come before its own (its services depend on them), and two providers
    that share one -- a VPN sidecar -- must not load it twice, which Compose would reject as a duplicate
    service definition."""
    files: list[Path] = []
    for provider in providers:
        for relative in (*(provider.supporting_compose_files or ()), provider.compose_file):
            if relative is None:
                continue
            path = REPO_ROOT / relative
            if path not in files:
                files.append(path)
    return files


def _provider_stacks(providers: Sequence[ProviderConfig]) -> list[ProviderStack]:
    """Every stack the given providers need, each project once, in the order listed."""
    stacks: dict[str, ProviderStack] = {}
    for provider in providers:
        for stack in provider.stacks or ():
            known = stacks.setdefault(stack.project, stack)
            if known != stack:
                raise SystemExit(
                    f"{EXTERNAL_PROVIDERS_REGISTRY_FILE}: project {stack.project!r} is given two different files "
                    f"({known.compose_file} and {stack.compose_file})."
                )
    return list(stacks.values())


def _app_project(provider: ProviderConfig, lab_project: str) -> str:
    """The Compose project holding the provider's app service."""
    return provider.stacks[-1].project if provider.stacks else lab_project


def _set_provider_source_env(values: dict[str, str], providers: Sequence[ProviderConfig]) -> None:
    """For commands that read a stack's file without checking anything out: name the existing checkouts."""
    for provider in providers:
        if not provider.repo_url or not provider.source_dir_env or values.get(provider.source_dir_env):
            continue
        source_dir = lab_common.repo_dir(key=provider.name)
        if not source_dir.is_dir():
            continue
        values[provider.source_dir_env] = str(source_dir)
        values.update(_provider_build_stamp(provider, source_dir))


def _stack_compose(
    values: dict[str, str], stack: ProviderStack, *arguments: str, capture: bool = False,
) -> subprocess.CompletedProcess[str]:
    return _compose(
        values, stack.project, *arguments, profiles=(), base_file=REPO_ROOT / stack.compose_file, capture=capture,
    )


def _run_stack_or_exit(values: dict[str, str], stack: ProviderStack, *arguments: str) -> None:
    result = _stack_compose(values, stack, *arguments)
    if result.returncode:
        raise RuntimeError(
            f"`docker compose {' '.join(arguments)}` failed for stack {stack.project!r} "
            f"(exit {result.returncode}); see output above."
        )


def _stack_container_ids(stack: ProviderStack) -> frozenset[str]:
    """Asked of Docker by project label, so it needs neither the stack's file nor its variables."""
    result = _docker("ps", "--all", "--quiet", "--filter", f"label=com.docker.compose.project={stack.project}")
    if result.returncode:
        raise SystemExit(f"Could not list containers of stack {stack.project!r}: {result.stderr.strip()}")
    return frozenset(result.stdout.split())


def _up_stacks(
    values: dict[str, str], providers: Sequence[ProviderConfig], registry_providers: Sequence[ProviderConfig] = (),
) -> None:
    """Bring the providers' stacks up in order.

    A container that joins another container's network is tied to the one that existed when it started, and
    Compose does not notice across projects. So once a provider's first stack changes, the stacks that
    provider lists after it are recreated, and so are the running stacks of any other configured provider
    built on the same first stack."""
    changed: set[str] = set()
    selected = _provider_stacks(providers)
    for stack in selected:
        base_changed = any(
            provider.stacks[0].project in changed
            for provider in providers
            if provider.stacks and stack in provider.stacks[1:]
        )
        before = _stack_container_ids(stack)
        flags = ("--force-recreate",) if base_changed and before else ()
        print(f"Bringing up stack {stack.project}...", flush=True)
        _run_stack_or_exit(values, stack, "up", "--detach", "--build", "--wait", *flags)
        if _stack_container_ids(stack) != before:
            changed.add(stack.project)

    others = [other for other in registry_providers if other.stacks and other.stacks[0].project in changed]
    stranded = [
        stack for stack in _provider_stacks(others)
        if stack not in selected and _stack_container_ids(stack)
    ]
    if stranded:
        _set_provider_source_env(values, others)
    for stack in stranded:
        print(f"Recreating stack {stack.project}: what it joins was replaced.", flush=True)
        _run_stack_or_exit(values, stack, "up", "--detach", "--force-recreate", "--wait")


def _down_stacks(values: dict[str, str], *, volumes: bool = False) -> list[str]:
    """Stop every configured stack that has containers, dependents first. Returns the project names."""
    providers = list(_load_provider_registry().values())
    stopped: list[str] = []
    for stack in reversed(_provider_stacks(providers)):
        if not _stack_container_ids(stack):
            continue
        _set_provider_source_env(values, providers)
        _run_stack_or_exit(values, stack, "down", "--remove-orphans", *(("--volumes",) if volumes else ()))
        stopped.append(stack.project)
    return stopped


def _stack_status(values: dict[str, str], stack: ProviderStack) -> tuple[dict[str, object], list[str]]:
    """One stack's service states, and the table `status` prints for it."""
    if not _stack_container_ids(stack):
        return {}, [f"Stack {stack.project}: not running"]
    result = _stack_compose(values, stack, "ps", "--all", "--format", "json", capture=True)
    if result.returncode:
        return {}, [f"Stack {stack.project}: could not be read ({result.stderr.strip().splitlines()[-1:]})"]
    return _services_from_ps(result.stdout), _status_service_lines(result.stdout, heading=f"Stack {stack.project}:")


def _providers_sharing_vpn(provider: ProviderConfig, registry_providers: Sequence[ProviderConfig]) -> list[ProviderConfig]:
    """The provider itself plus every other configured provider behind the same VPN sidecar."""
    if not provider.vpn_service:
        return [provider]
    return [
        provider,
        *(
            candidate for candidate in registry_providers
            if candidate.name != provider.name and candidate.vpn_service == provider.vpn_service
        ),
    ]


def _checkout_provider_source(cfg: ProviderConfig, values: dict[str, str], branch: str | None = None) -> None:
    """Land a provider plugin's own source at its own keyed checkout dir --
    se-lab's repo_dir()/ensure_repo_checkout() take a `key` precisely so this
    doesn't collide with Family Librarian's own checkout (see repo_dir()).

    ensure_repo_checkout() only clones on the very first run; every run after
    that must explicitly refresh the keyed checkout, or `up --ep` silently
    keeps building whatever commit was cloned the first time instead of the
    provider's latest source. The branch comes from `--ep NAME@BRANCH`, then
    the registry entry's `branch:`, and otherwise stays whatever the keyed
    checkout is already on."""
    if not cfg.repo_url:
        return
    lab_common.ensure_repo_checkout(cfg.repo_url, key=cfg.name)
    branch = branch or cfg.branch
    if branch:
        _git_prepare_keyed_branch(branch, cfg.name)
    else:
        lab_common.git_refresh_current_branch(key=cfg.name)
    if cfg.source_dir_env:
        source_dir = lab_common.repo_dir(key=cfg.name)
        values[cfg.source_dir_env] = str(source_dir)
        values.update(_provider_build_stamp(cfg, source_dir))


_VOLUME_HELPER_IMAGE = "alpine:3"


def _docker(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", *arguments], capture_output=True, text=True, check=False)


def _volume_exists(name: str) -> bool:
    return _docker("volume", "inspect", name).returncode == 0


def _volume_listing(volume: str) -> str:
    """Content hashes plus type/mode/owner for every entry of a volume, sorted by path."""
    script = (
        "cd /v && find . -type f -exec sha256sum {} + | sort -k2; "
        "find . -exec stat -c '%F %a %u:%g %n' {} + | sort -k4"
    )
    result = _docker("run", "--rm", "-v", f"{volume}:/v:ro", _VOLUME_HELPER_IMAGE, "sh", "-ec", script)
    if result.returncode:
        raise SystemExit(f"Could not list volume {volume!r}: {result.stderr.strip()}")
    return result.stdout


def _volume_is_empty(volume: str) -> bool:
    result = _docker("run", "--rm", "-v", f"{volume}:/v:ro", _VOLUME_HELPER_IMAGE, "sh", "-ec", "ls -A /v")
    if result.returncode:
        raise SystemExit(f"Could not inspect volume {volume!r}: {result.stderr.strip()}")
    return not result.stdout.strip()


def _volume_has_marker(volume: str, marker: str) -> bool:
    return _docker("run", "--rm", "-v", f"{volume}:/v:ro", _VOLUME_HELPER_IMAGE, "test", "-f", f"/v/{marker}").returncode == 0


def _migrate_provider_volumes(provider: ProviderConfig, project_name: str) -> None:
    """Copy each renamed volume's content to its new name before Compose binds the new one.

    Runs on every `up --ep` and is a no-op once done. The old volume is never modified or removed: it stays
    as the rollback copy. Refuses to proceed (and changes nothing) if the new volume holds data the lab did not
    migrate (no marker), or if a container other than the provider app uses the old volume."""
    for migration in provider.volume_migrations or ():
        old, new = f"{project_name}_{migration['from']}", f"{project_name}_{migration['to']}"
        marker = f".lab-migrated-from-{migration['from']}"
        if not _volume_exists(old):
            continue
        if _volume_exists(new):
            if _volume_has_marker(new, marker):
                continue
            if not _volume_is_empty(new):
                raise SystemExit(
                    f"Volume {new!r} holds data but was not migrated from {old!r} by the lab (no {marker}); "
                    "refusing to overwrite it. Resolve by hand (the old volume is untouched)."
                )
        else:
            created = _docker(
                "volume", "create",
                "--label", f"com.docker.compose.project={project_name}",
                "--label", f"com.docker.compose.volume={migration['to']}",
                new,
            )
            if created.returncode:
                raise SystemExit(f"Could not create volume {new!r}: {created.stderr.strip()}")
        stop = _docker("ps", "-q", "--filter", f"volume={old}")
        users = stop.stdout.split()
        if users:
            app = _docker("ps", "-q", "--filter", f"volume={old}", "--filter", f"label=com.docker.compose.service={provider.app_service}")
            if set(users) - set(app.stdout.split()):
                raise SystemExit(f"Containers other than {provider.app_service!r} still use volume {old!r}; stop them first.")
            print(f"Stopping {provider.app_service} to migrate volume {old} -> {new}...", flush=True)
            if _docker("stop", *users).returncode:
                raise SystemExit(f"Could not stop {provider.app_service!r}.")
        print(f"Copying volume {old} -> {new} (old volume is kept)...", flush=True)
        copied = _docker("run", "--rm", "-v", f"{old}:/from:ro", "-v", f"{new}:/to", _VOLUME_HELPER_IMAGE,
                         "sh", "-ec", "cp -a /from/. /to/")
        if copied.returncode:
            raise SystemExit(f"Copying {old!r} to {new!r} failed: {copied.stderr.strip()}")
        if _volume_listing(old) != _volume_listing(new):
            raise SystemExit(f"Verification failed: {new!r} does not match {old!r}. Old volume untouched; do not proceed.")
        # Written only after verification: the new volume diverges from the old as soon as the app writes to it, so
        # the marker, not a comparison, is what says "already migrated" on later runs.
        _docker("run", "--rm", "-v", f"{new}:/to", _VOLUME_HELPER_IMAGE, "touch", f"/to/{marker}")
        print(f"Volume {new} verified identical to {old}.", flush=True)


#: The OCI label a provider image is expected to carry: the commit it was built from.
IMAGE_REVISION_LABEL = "org.opencontainers.image.revision"


def _provider_build_stamp(cfg: ProviderConfig, source_dir: Path) -> dict[str, str]:
    """Env values an overlay can pass as build args so the image states its own commit.

    Derived from the registry's ``source_dir_env``: ``X_SOURCE_DIR`` yields
    ``X_BUILD_REVISION`` and ``X_BUILD_DATE``. An overlay opts in by mapping them to its Dockerfile's
    build args; one that does not simply ignores them. The date is the commit's own, not the wall clock,
    so an unchanged checkout yields an unchanged build and keeps its layer cache."""
    if not cfg.source_dir_env or not cfg.source_dir_env.endswith("_SOURCE_DIR"):
        return {}
    revision = lab_common.git_commit(source_dir)
    if not revision:
        return {}
    prefix = cfg.source_dir_env.removesuffix("_SOURCE_DIR")
    stamp = {f"{prefix}_BUILD_REVISION": revision}
    date = lab_common.run_capture(
        ["git", "show", "-s", "--format=%cI", "HEAD"], cwd=source_dir, check=False, quiet=True
    )
    if date.returncode == 0 and date.stdout.strip():
        stamp[f"{prefix}_BUILD_DATE"] = date.stdout.strip()
    return stamp


def _running_image_revision(project_name: str, service: str) -> str | None:
    """The revision label on the image a running service was actually created from.

    Asks Docker directly (by Compose project/service labels) rather than Compose, because a provider's
    service is defined in an overlay file this call does not have. ``None`` means the service is not
    running; an empty string means it is running from an image that carries no revision label."""
    container = subprocess.run(
        [
            "docker", "ps", "-q",
            "--filter", f"label=com.docker.compose.project={project_name}",
            "--filter", f"label=com.docker.compose.service={service}",
        ],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    ).stdout.split()
    if not container:
        return None
    inspected = subprocess.run(
        ["docker", "inspect", "--format", f'{{{{index .Config.Labels "{IMAGE_REVISION_LABEL}"}}}}', container[0]],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    return inspected.stdout.strip() if inspected.returncode == 0 else ""


def _build_revision_lines(project_name: str, providers: Sequence[ProviderConfig]) -> list[str]:
    """One line per built component: the commit the lab checked out vs. the commit the image reports.

    Exists because a pinned or cached image silently runs old code while the checkout looks current;
    a mismatch is printed as STALE rather than left for someone to notice in an admin page."""
    lines = ["Build revisions:"]
    family_librarian = lab_common.git_commit(lab_common.repo_dir(), short=True)
    lines.append(f"  family-librarian  {family_librarian or 'unknown'}  (checkout; image is built from it)")
    for provider in providers:
        checkout = lab_common.git_commit(lab_common.repo_dir(key=provider.name))
        running = _running_image_revision(_app_project(provider, project_name), provider.app_service)
        label = f"  {provider.name:<16}  {(checkout or 'unknown')[:7]}  "
        if running is None:
            lines.append(f"{label}not running")
        elif not running:
            lines.append(f"{label}running image carries no revision label -- cannot confirm it matches")
        elif checkout and running == checkout:
            lines.append(f"{label}running image {running[:7]}  OK")
        else:
            lines.append(f"{label}running image {running[:7]}  STALE -- not built from this checkout")
    return lines


def _configure_checkout_target(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "target",
        nargs="?",
        help="Source branch or tag to check out (default: refresh the current checkout's branch)",
    )


def _configure_up(parser: argparse.ArgumentParser) -> None:
    _configure_checkout_target(parser)
    parser.add_argument(
        "--profile",
        nargs="+",
        metavar="CLIENT",
        default=[],
        choices=[
            clients.CWA_PROFILE,
            clients.ABS_PROFILE,
            clients.CWA_SFTP_PROFILE_KEY,
            clients.CWA_SFTP_PROFILE_PASSWORD,
            clients.SMTP_PROFILE,
            clients.MATRIX_PROFILE,
        ],
        help="Extra destination(s) to bring up and wire alongside the base profile "
        "(cwa-local, abs, cwa-sftp-key, cwa-sftp-password, smtp, matrix)",
    )
    provider_choices = sorted(_load_provider_registry())
    parser.add_argument(
        "--ep",
        nargs="+",
        metavar="NAME[@BRANCH]",
        default=[],
        help="External-provider plugin(s) to bring up alongside the base profile, by name from "
        "external-providers.local.yaml (gitignored; none configured on this host means no valid "
        f"values here; configured: {', '.join(provider_choices) or 'none'}). NAME@BRANCH switches "
        "that provider's checkout to BRANCH; plain NAME uses the registry's branch: if set, else "
        "refreshes the checkout's current branch. Registration/enablement with Family Librarian "
        "is a separate step -- see './lab base register-external-provider'.",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Rebuild and restart only Family Librarian's own container from the current branch -- "
        "CWA/ABS/clamav/SMTP and their wiring are left running untouched",
    )
    # RawDescriptionHelpFormatter so the example block below keeps its own
    # line breaks/indentation instead of argparse re-wrapping it -- only
    # affects this subparser's description/epilog, not its per-argument help
    # text (still wrapped normally) or any other command's --help.
    parser.formatter_class = argparse.RawDescriptionHelpFormatter
    parser.epilog = """\
Examples:
  ./lab up                                # base only, refresh the current branch
  ./lab up main                           # check out, build, and deploy `main`
  ./lab up main --profile cwa-local abs   # main, wired to both CWA and Audiobookshelf
  ./lab up --profile cwa-sftp-key         # current branch, CWA over SFTP (key auth)
  ./lab up --profile matrix               # current branch, wired to a real Matrix homeserver
  ./lab up --ep <name>                    # current branch, plus a configured external-provider plugin
  ./lab up --ep <name>@main               # same, switching that provider's checkout to its `main`
  ./lab up --refresh                      # rebuild+restart Family Librarian only, current branch
  ./lab base down                         # tear down when done -- NOT `./lab down`

--profile takes multiple values in one flag (--profile cwa-local abs).
cwa-local and cwa-sftp-key/cwa-sftp-password are mutually exclusive -- they
wire the same underlying `cwa` service over a different ingest transport.
smtp brings up a real disposable SMTP catcher (Mailpit) but does NOT
pre-configure Family Librarian's SMTP settings -- unlike CWA/ABS, SMTP
configuration is the thing to manually exercise via the admin UI, not a
prerequisite for something else. matrix brings up a real disposable Matrix
homeserver (Continuwuity) AND, unlike smtp, does pre-configure and enable
Family Librarian's Matrix settings -- registering both the bot account and
a reader1 test account is unavoidable setup (Continuwuity's own
bootstrap-registration-token requirement), so there is no meaningful
"unconfigured Matrix" manual-testing state the way there is for SMTP. The matrix
profile also starts Element Web, a browser Matrix client locked to that homeserver, so
the bot can be chatted with by hand.

--ep brings up a real, private external-provider plugin from
external-providers.local.yaml (gitignored -- none configured on this host
means no valid names to pass here). Unlike --profile, it does NOT also
register the provider with Family Librarian -- that's a separate, opt-in
step ('./lab base register-external-provider --ep <name>'), since
registration makes a real, live call against the provider's own upstream.
See docs/02-external-provider-plugins.md.

Connection info once up (defaults; override the *_HOST_PORT vars in lab.env).
Set se-lab's LAB_EXTERNAL_HOST (for example, toontown-int-srv2) to print
hosted links instead of 127.0.0.1:
  Family Librarian  http://127.0.0.1:18080  FAMILY_LIBRARIAN_ADMIN_EMAIL / _ADMIN_PASSWORD
  CWA               http://127.0.0.1:18083  admin / admin123
  Audiobookshelf    http://127.0.0.1:18378  bootstrapped and wired in automatically
  Mailpit (SMTP)    http://127.0.0.1:18025  web UI (user: labmailer / password:
                     Admin123!); SMTP host mailpit:1025, STARTTLS required
  Continuwuity      http://127.0.0.1:18008  bot fl-bot / Admin123! already wired into Family
                     Librarian; Matrix account for reader1: reader1 / Admin123!;
                     FL reader reader1@sydneyelvis.net / Admin123! (not linked automatically)
  Element Web       http://127.0.0.1:18009  browser Matrix client for the lab homeserver (part
                     of --profile matrix); sign in as reader1 / Admin123!

`target` is lab-managed and fetched from GitHub -- push a local branch before
`./lab up <branch>` can see it. `./lab status` reports health at any time.
"""


def _configure_project(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--project-name", default=None, help="Compose project name (default: the lab's standard project name)")


def _configure_down(parser: argparse.ArgumentParser) -> None:
    _configure_project(parser)
    parser.add_argument(
        "--all-projects",
        action="store_true",
        help=(
            "Tear down every family-librarian-lab-* Compose project on this host, not just the "
            "standard one -- recovers from a leaked scenario run or an interrupted 'lab run' "
            "(found for real: a single leaked scenario held a fixed host port and jammed every "
            "later case in the next run with a cryptic 'port already allocated' error). Ignores "
            "--project-name."
        ),
    )


def _configure_run(parser: argparse.ArgumentParser) -> None:
    _configure_checkout_target(parser)
    # "all" matches se-lab's own select_suites() default ("by group, default
    # 'all'") and the legacy m3undle-lab convention (./lab run <branch> ran
    # every suite; --test-group/--only was how you narrowed down). This lab
    # had locally overridden that to "base" -- a real regression against
    # both, found and fixed 2026-08-29 (user: "legacy system was ./lab run
    # branch(or tag) and would run all and you could then narrow it down by
    # selecting suites").
    parser.add_argument(
        "--test-group",
        default="all",
        help="Suite group(s) to run, comma-separated (default: all; e.g. base, cwa-local, cwa-local,gutenberg)",
    )
    parser.add_argument("--case", default=None, help="Run one registered case id (for example SEC-02)")
    parser.add_argument("--keep", action="store_true", help="Keep each failed/successful scenario project for investigation")
    parser.add_argument("--skip-build", action="store_true", help="Use the existing Family Librarian image without rebuilding it")
    parser.add_argument(
        "--supervised-ref", default=None, metavar="REF",
        help="Provider branch to build the supervised-provider test runtime from, for this run only "
             "(default: the branch in the provider's registry entry)",
    )
    parser.add_argument(
        "--yes", "-y", action="store_true", help="Skip the run-plan confirmation prompt (for CI/automation)"
    )


def _validate_up_options(args: argparse.Namespace) -> None:
    if args.refresh and args.target:
        raise SystemExit("--refresh always refreshes the current branch -- pass a target without --refresh instead.")
    if args.refresh and args.profile:
        raise SystemExit(
            "--refresh only rebuilds and restarts Family Librarian's own container -- bring up a new "
            "client profile with a plain './lab up --profile ...' first."
        )
    if args.refresh and args.ep:
        raise SystemExit(
            "--refresh only rebuilds and restarts Family Librarian's own container -- bring up a new "
            "external-provider plugin with a plain './lab up --ep ...' first."
        )


def _validate_run_options(args: argparse.Namespace) -> None:
    if args.target and args.skip_build:
        raise SystemExit("A source target and --skip-build are mutually exclusive.")
    if args.supervised_ref and args.skip_build:
        raise SystemExit("--supervised-ref needs the provider checkout refreshed; drop --skip-build.")


def _repo_url() -> str:
    """Plugin-level default: this plugin only ever tests Family Librarian, so it
    can just know that -- FAMILY_LIBRARIAN_REPO_URL in lab.env becomes an
    optional fork/mirror override rather than a required setting."""
    return lab_common.resolve_setting("FAMILY_LIBRARIAN_REPO_URL", default=DEFAULT_REPO_URL) or DEFAULT_REPO_URL


def _checkout_source(target: str | None) -> Path:
    """Land Family Librarian's source at repo_dir() -- a second, lab-managed
    clone separate from any manual dev checkout, same convention
    m3undle-lab-public already uses -- rather than requiring
    FAMILY_LIBRARIAN_SOURCE_DIR to point at an externally-managed one."""
    repo_url = _repo_url()
    lab_common.ensure_repo_checkout(repo_url)
    if target:
        kind, ref = lab_common.resolve_build_target(target, repo_url)
        if kind == "tag":
            lab_common.git_prepare_tag(ref)
        else:
            lab_common.git_prepare_branch(ref)
    else:
        lab_common.git_refresh_current_branch()
    return lab_common.repo_dir()


def _load_lab_env() -> dict[str, str]:
    if not LAB_ENV_FILE.is_file():
        raise SystemExit(f"Missing {LAB_ENV_FILE}. Copy lab.env.example to lab.env and set its required values.")

    values: dict[str, str] = {}
    for line in LAB_ENV_FILE.read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        key, separator, value = text.partition("=")
        if not separator or not key:
            raise SystemExit(f"Invalid lab.env line: {line!r}")
        # Shell environment wins over lab.env, matching agent.common.resolve_setting()'s
        # env > file > default precedence used everywhere else in se-lab -- a
        # CI/non-interactive host that sets FAMILY_LIBRARIAN_* only via the process
        # environment must not have that silently overridden by a stale lab.env line
        # once _compose() merges this dict on top of os.environ.
        values[key] = os.environ.get(key, value)
    # Always the lab-managed checkout, not a manually-set external path -- see
    # _checkout_source(). Overrides any stale FAMILY_LIBRARIAN_SOURCE_DIR line
    # left in lab.env.
    values["FAMILY_LIBRARIAN_SOURCE_DIR"] = str(lab_common.repo_dir())
    # Idempotent (skips regeneration if already present) and cheap enough to run
    # on every command, the same way as the checkout refresh above -- keeps the
    # cwa-sftp-key bind-mount path always valid regardless of which profile a
    # given command actually ends up using, matching the "harmless when unused"
    # pattern already established for the always-mounted cwa-ingest volume.
    clients.ensure_sftp_test_keypair(SFTP_KEY_DIR)
    values["FAMILY_LIBRARIAN_SFTP_KEY_DIR"] = str(SFTP_KEY_DIR)
    # Element Web (matrix profile) needs a config naming the homeserver as a browser reaches it. Same "always
    # generated, harmless when the profile is off" pattern as the SFTP key above.
    values["FAMILY_LIBRARIAN_ELEMENT_CONFIG"] = str(
        clients.ensure_element_config(
            ELEMENT_CONFIG_DIR,
            _public_url(values, clients.MATRIX_DEFAULT_HOST_PORT, "FAMILY_LIBRARIAN_MATRIX_HOST_PORT"),
        )
    )
    values.setdefault(
        "FAMILY_LIBRARIAN_SFTP_PASSWORD",
        os.environ.get("FAMILY_LIBRARIAN_SFTP_PASSWORD", clients.CWA_SFTP_DEFAULT_PASSWORD),
    )
    # Same "always mounted, harmless when empty" reasoning as the cwa-ingest
    # volume: family-librarian's compose service unconditionally mounts
    # GUTENBERG_CA_BUNDLE_PATH (see its volumes: comment), so it must exist
    # before ANY scenario's `up`, not only the gutenberg suite's own. An
    # empty file here is inert -- nothing reads it unless SSL_CERT_FILE
    # points at it, which only ensure_gutenberg_fixture_tls() ever sets.
    GUTENBERG_TLS_DIR.mkdir(parents=True, exist_ok=True)
    GUTENBERG_CA_BUNDLE_PATH.touch(exist_ok=True)
    # Same reasoning, same "always mounted, harmless when empty" pattern, for
    # the smtp suite's own CA bundle mount -- see ensure_smtp_fixture_tls().
    SMTP_TLS_DIR.mkdir(parents=True, exist_ok=True)
    SMTP_CA_BUNDLE_PATH.touch(exist_ok=True)
    return values


def _project_name(values: dict[str, str], requested: str | None, *, unique: bool) -> str:
    candidate = requested or values.get("FAMILY_LIBRARIAN_PROJECT_NAME")
    if not candidate and unique:
        candidate = "family-librarian-lab-" + datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    if not candidate:
        candidate = lab_common.project_name()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", candidate):
        raise SystemExit("Compose project names may contain lowercase letters, digits, hyphens, and underscores only.")
    return candidate


def _compose(
    values: dict[str, str],
    project_name: str,
    *arguments: str,
    profiles: Sequence[str] = (PROFILE,),
    extra_compose_files: Sequence[Path] = (),
    base_file: Path | None = None,
    capture: bool = False,
) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    environment.update(values)
    command = [
        "docker",
        "compose",
        "--env-file",
        str(LAB_ENV_FILE),
        "--project-name",
        project_name,
        "--file",
        str(base_file or COMPOSE_FILE),
    ]
    for extra_file in extra_compose_files:
        command += ["--file", str(extra_file)]
    for profile in profiles:
        command += ["--profile", profile]
    command += list(arguments)
    if capture:
        # encoding/errors explicit, not text=True's platform-default decode:
        # confirmed for real on Windows (default cp1252) that a single
        # non-cp1252 byte anywhere in a container's captured log output (a
        # box-drawing/ANSI byte from CWA's own startup banner, here) crashes
        # subprocess's reader thread with UnicodeDecodeError, which then
        # surfaces as `logs.stdout` silently being None back in
        # _capture_result -- not a decoding problem worth failing a scenario
        # over. UTF-8 is already Linux's default text encoding, so this is a
        # no-op there.
        return subprocess.run(
            command, env=environment, text=True, encoding="utf-8", errors="replace",
            capture_output=True, check=False,
        )

    # Not asked to capture -- normally this inherits the real terminal
    # directly (the right behavior for `up`/`build`/`status`, run
    # interactively with no dashboard around). But every scenario `run`
    # drives brings up a fresh Compose stack via this same function, and a
    # dashboard is active for the whole run then: docker compose's own
    # output can't be handed the real terminal directly while a live footer
    # owns the bottom of the screen. This call bypasses common.run() entirely
    # (its own project-name/profile plumbing), so it delegates to se-lab's
    # shared dashboard-aware streaming helper explicitly -- see
    # agent/common.py's stream_subprocess_to_dashboard(), which prints the
    # command's combined stdout/stderr live, through the dashboard's own
    # console, as it arrives.
    dashboard = lab_common.active_dashboard()
    if dashboard is not None:
        return lab_common.stream_subprocess_to_dashboard(dashboard, command, env=environment, check=False)
    return subprocess.run(command, env=environment, text=True, capture_output=False, check=False)


@dataclass(slots=True)
class _CwaIngestObserver:
    """A read-only polling observer for the CWA-facing side of the shared
    ingest volume.

    CWA-L-04 needs to observe the transport boundary while the host writes,
    without treating CWA's managed library or database as a test oracle.  The
    observer runs inside the real CWA container and only lists/stat's the
    shared ingest mount; it never writes to it.
    """

    process: subprocess.Popen[str]
    observations: list[tuple[str, int]] = field(default_factory=list)

    def wait_until_ready(self) -> None:
        if self.process.stdout is None:
            raise AssertionError("CWA ingest observer did not expose stdout.")
        ready, _, _ = select.select([self.process.stdout], [], [], 15)
        if not ready:
            self.stop()
            raise AssertionError("CWA ingest observer did not start within 15 seconds.")
        if self.process.stdout.readline().strip() != "__observer_ready__":
            self.stop()
            raise AssertionError("CWA ingest observer did not report its ready marker.")

    def stop(self) -> list[tuple[str, int]]:
        if self.process.poll() is None:
            if self.process.stdin is None:
                raise AssertionError("CWA ingest observer did not expose stdin.")
            self.process.stdin.write("stop\n")
            self.process.stdin.flush()
            self.process.stdin.close()
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=10)

        output = self.process.stdout.read() if self.process.stdout is not None else ""

        for line in output.splitlines():
            self._record(line)
        return self.observations

    def wait_for_uploading(self, timeout_seconds: float) -> bool:
        """Wait until the real SFTP transport has exposed its temporary
        remote filename, proving an interruption targets an active transfer
        rather than a before-connect or after-completion race."""
        if self.process.stdout is None:
            raise AssertionError("CWA ingest observer did not expose stdout.")
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            ready, _, _ = select.select([self.process.stdout], [], [], min(0.25, deadline - time.monotonic()))
            if not ready:
                continue
            line = self.process.stdout.readline()
            if not line:
                break
            observation = self._record(line)
            if observation is not None and observation[0].startswith(".") and observation[0].endswith(".uploading"):
                return True
        return False

    def _record(self, line: str) -> tuple[str, int] | None:
        filename, separator, size = line.strip().partition("\t")
        if not separator:
            return None
        try:
            observation = (filename, int(size))
        except ValueError:
            return None
        self.observations.append(observation)
        return observation


def _run_or_exit(
    values: dict[str, str],
    project_name: str,
    *arguments: str,
    profiles: Sequence[str] = (PROFILE,),
    extra_compose_files: Sequence[Path] = (),
) -> None:
    """Run a compose command; raise with a clear message on failure.

    A plain Exception, not SystemExit -- SystemExit(result.returncode) used
    to be raised here, and two things about that were both wrong at once:
    an int SystemExit prints nothing at all (confirmed for real: a scenario's
    `up` failing this way looked like the whole run silently vanished, with
    the dashboard's own teardown the only visible trace), and SystemExit is a
    BaseException se-lab's run_suite() deliberately does not catch (so one
    case's bug can't crash the whole run) -- it killed the entire `run`
    instead of getting recorded as a failed test/setup like every other
    scenario failure, e.g. the AssertionError two lines below in
    _BaseScenario.__enter__. _compose() already prints the actual docker
    output above this by the time it's raised.
    """
    result = _compose(values, project_name, *arguments, profiles=profiles, extra_compose_files=extra_compose_files)
    if result.returncode:
        raise RuntimeError(
            f"`docker compose {' '.join(arguments)}` failed for project {project_name!r} "
            f"(exit {result.returncode}); see output above."
        )


def _host_base(values: dict[str, str]) -> str:
    return _client_host_base(values, DEFAULT_HOST_PORT, "FAMILY_LIBRARIAN_HOST_PORT")


def _client_host_base(values: dict[str, str], default_port: int, env_key: str) -> str:
    return f"http://127.0.0.1:{_port(values, default_port, env_key)}"


def _public_url(values: dict[str, str], default_port: int, env_key: str) -> str:
    """The address a browser on another machine uses to reach a lab service.

    Unlike _client_host_base() (always 127.0.0.1 -- correct for this script's
    own readiness/API probes, which run on the Docker host itself), this
    honors se-lab's LAB_EXTERNAL_HOST so a value like PublicUrl -- stored in
    Family Librarian's own settings and later opened from a real browser
    elsewhere on the network -- resolves for that browser too. Falls back to
    127.0.0.1 (via external_host()'s own default) when LAB_EXTERNAL_HOST is
    unset, matching this lab's printed connection links.
    """
    return f"http://{lab_common.external_host()}:{_port(values, default_port, env_key)}"


def _port(values: dict[str, str], default_port: int, env_key: str) -> int:
    port = values.get(env_key, str(default_port))
    try:
        numeric_port = int(port)
    except ValueError as error:
        raise SystemExit(f"{env_key} must be a valid TCP port.") from error
    if not 1 <= numeric_port <= 65535:
        raise SystemExit(f"{env_key} must be between 1 and 65535.")
    return numeric_port


@dataclass(slots=True)
class DestinationWiring:
    """Return shape for _wire_destinations() -- a dataclass rather than a
    growing positional tuple now that CWA's Kindle wiring adds several more
    optional pieces alongside the original four."""

    cwa_client: "clients.CwaClient | None" = None
    abs_client: "clients.AbsClient | None" = None
    smtp_client: "clients.MailpitClient | None" = None
    sftp_wiring: "dict[str, object] | None" = None
    cwa_mailpit_client: "clients.MailpitClient | None" = None
    cwa_reader1: "FamilyLibrarianApi | None" = None
    cwa_reader2: "FamilyLibrarianApi | None" = None
    cwa_relay_is_real: bool = False
    # The address CWA really sends Kindle mail from; family members are told to approve it.
    cwa_relay_from_address: "str | None" = None
    matrix_household: "clients.MatrixTestClient | None" = None
    matrix_bot_user_id: "str | None" = None
    matrix_reader: "FamilyLibrarianApi | None" = None


@dataclass(slots=True)
class _CwaRelaySettings:
    host: str
    port: int
    login: str
    password: str
    from_address: str
    encryption: str
    is_real: bool


def _cwa_relay_settings(values: dict[str, str]) -> _CwaRelaySettings:
    """Real relay if FAMILY_LIBRARIAN_CWA_SMTP_HOST is set in lab.env
    (personal relay credentials for an actual device test -- e.g. Gmail SMTP
    with an app password, and the "from" address added to each Kindle's
    Approved Personal Document Email list on Amazon; neither of those is
    this lab's job), else cwa-mailpit -- the disposable local catcher every
    automated scenario and a plain `up` both get with zero configuration."""
    real_host = values.get("FAMILY_LIBRARIAN_CWA_SMTP_HOST")
    if real_host:
        return _CwaRelaySettings(
            host=real_host,
            port=int(values.get("FAMILY_LIBRARIAN_CWA_SMTP_PORT", "587")),
            login=values.get("FAMILY_LIBRARIAN_CWA_SMTP_LOGIN", ""),
            password=values.get("FAMILY_LIBRARIAN_CWA_SMTP_PASSWORD", ""),
            from_address=values.get("FAMILY_LIBRARIAN_CWA_SMTP_FROM", ""),
            encryption=values.get("FAMILY_LIBRARIAN_CWA_SMTP_ENCRYPTION", "StartTls"),
            is_real=True,
        )
    return _CwaRelaySettings(
        host=clients.CWA_MAILPIT_INTERNAL_HOST,
        port=clients.CWA_MAILPIT_INTERNAL_PORT,
        login=clients.SMTP_AUTH_USERNAME,
        password=clients.SMTP_AUTH_PASSWORD,
        from_address="cwa-kindle-lab@example.test",
        encryption="None",
        is_real=False,
    )


def _register_or_login_matrix_user(
    client: "clients.MatrixTestClient", username: str, password: str, *, registration_token: str | None
) -> tuple[str, str]:
    """register_user(), falling back to login() when the account from a
    previous `./lab up` against this same not-torn-down matrix container
    already exists -- either the one-time bootstrap token (the bot) has
    since been spent, or the fixed token (the household account) is still
    valid but the username is already taken. `./lab base down` between runs
    avoids this entirely (a fresh container has neither problem), but this
    keeps a second `up` against a lingering one working instead of crashing.
    """
    try:
        return client.register_user(username, password, registration_token=registration_token)
    except matrix_fixture.MatrixApiError as error:
        if error.errcode not in ("M_FORBIDDEN", "M_USER_IN_USE"):
            raise
        return client.login(username, password)


def _wire_destinations(
    values: dict[str, str],
    project_name: str,
    profiles: Sequence[str],
    api: FamilyLibrarianApi,
    *,
    seed_readers: bool = True,
    seed_newcomer: bool = False,
) -> DestinationWiring:
    """Configure Family Librarian to point at whichever extra destinations this
    scenario/deployment brought up -- the same call, used by both `up` (manual
    testing) and the cwa-local/abs/cwa-sftp-*/smtp/matrix suites' scenario
    setup (automated testing), so both paths exercise the identical wiring
    rather than two hand-maintained copies of it.

    `project_name` is only used by the matrix branch, to read that scenario's
    own `matrix` container's logs for its one-time bootstrap registration
    token (see clients.MATRIX_REGISTRATION_TOKEN's own comment) -- every
    other branch ignores it.

    `seed_readers` defaults on for manual `up` (a human tester wants the two
    Kindle-testing readers for free) but must be requested explicitly by an
    automated suite (`test_cwa_local.py`'s KIN-01/KIN-02 need them; nothing
    else does). `base-security`'s suite also brings up the `cwa-local`
    profile -- only to satisfy FormatReadinessService's destination-readiness
    gate for SEC-01, not for Kindle -- so without this flag its BASE-02 case
    ("fresh deployment contains exactly the bootstrap administrator") failed
    the moment reader seeding started running unconditionally for every
    cwa-local scenario, this suite included.

    `seed_newcomer` is for manual `up` only: one more member with nothing set
    up, for trying the first-time setup by hand. Suites that need a new member
    create their own."""
    _turn_off_daily_request_quotas(api)
    wiring = DestinationWiring()

    if any(profile in profiles for profile in _CWA_SCENARIO_PROFILES):
        clients.CwaAdminSession(host_base_url=_client_host_base(
            values, clients.CWA_DEFAULT_HOST_PORT, "FAMILY_LIBRARIAN_CWA_HOST_PORT"
        )).configure_preserved_artifacts()

    if clients.CWA_PROFILE in profiles:
        wiring.cwa_client = clients.CwaClient(
            host_base_url=_client_host_base(values, clients.CWA_DEFAULT_HOST_PORT, "FAMILY_LIBRARIAN_CWA_HOST_PORT")
        )

        # CWA's own outbound relay for /send_selected -- configured through
        # its real admin web UI (no REST surface exists for this), pointed at
        # cwa-mailpit by default (see compose.base.yaml) or a real relay if
        # lab.env sets one (see _cwa_relay_settings()). Independent of the
        # ingest/OPDS wiring below: CwaStatus.IsEreaderDeliveryConfigured
        # never gates on IsEnabled.
        relay = _cwa_relay_settings(values)
        wiring.cwa_relay_is_real = relay.is_real
        wiring.cwa_relay_from_address = relay.from_address
        cwa_admin = clients.CwaAdminSession(host_base_url=wiring.cwa_client.host_base_url)
        cwa_admin.configure_mail_settings(
            smtp_host=relay.host,
            smtp_port=relay.port,
            login=relay.login,
            password=relay.password,
            from_address=relay.from_address,
            encryption=relay.encryption,
        )
        cwa_admin.ensure_ereader_service_account(
            username=clients.CWA_EREADER_SERVICE_ACCOUNT_USERNAME,
            password=clients.CWA_EREADER_SERVICE_ACCOUNT_PASSWORD,
            email="fl-ereader-service@example.test",
        )

        api.configure_cwa_local(
            local_ingest_path=clients.CWA_INGEST_CONTAINER_PATH,
            opds_base_url=cwa_internal_url(values),
            opds_username=clients.CWA_DEFAULT_USERNAME,
            opds_password=clients.CWA_DEFAULT_PASSWORD,
            # opds_base_url is the Docker-internal hostname Family Librarian's
            # own backend connects through. PublicUrl is what a real browser
            # opens -- not this script's own 127.0.0.1 (cwa_client.host_base_url
            # is right for this script's own probes, run on the Docker host
            # itself, but wrong for anyone testing from another machine), so
            # this honors LAB_EXTERNAL_HOST the same way the printed connection
            # links already do.
            public_url=_public_url(values, clients.CWA_DEFAULT_HOST_PORT, "FAMILY_LIBRARIAN_CWA_HOST_PORT"),
            ereader_service_account_username=clients.CWA_EREADER_SERVICE_ACCOUNT_USERNAME,
            ereader_service_account_password=clients.CWA_EREADER_SERVICE_ACCOUNT_PASSWORD,
        )

        _preset_setup_guidance(
            api.set_kindle_guidance(
                sender_address=relay.from_address or None,
                amazon_store=values.get("FAMILY_LIBRARIAN_AMAZON_STORE") or None,
            ),
            "Kindle",
        )

        wiring.cwa_mailpit_client = clients.MailpitClient(
            base_url=_client_host_base(
                values, clients.CWA_MAILPIT_DEFAULT_HOST_PORT, "FAMILY_LIBRARIAN_CWA_MAILPIT_HOST_PORT"
            )
        )

        # Two seeded readers (the admin gets no Kindle target, matching a real
        # household's admin usually not being a reader) so Kindle delivery has
        # real DeliveryTargets to exercise the moment cwa-local is up -- no
        # manual account/target setup needed either. Real Kindle addresses are
        # personal secrets: FAMILY_LIBRARIAN_READER1_KINDLE_EMAIL/_READER2_...
        # in lab.env (gitignored) override the fake fallbacks, which only ever
        # reach cwa-mailpit above, never a real device.
        if seed_readers:
            wiring.cwa_reader1 = api.ensure_reader(clients.CWA_READER1_EMAIL, clients.CWA_READER_DEFAULT_PASSWORD)
            wiring.cwa_reader1.set_kindle_address(
                values.get("FAMILY_LIBRARIAN_READER1_KINDLE_EMAIL") or clients.CWA_READER1_KINDLE_FALLBACK
            )
            wiring.cwa_reader2 = api.ensure_reader(clients.CWA_READER2_EMAIL, clients.CWA_READER_DEFAULT_PASSWORD)
            wiring.cwa_reader2.set_kindle_address(
                values.get("FAMILY_LIBRARIAN_READER2_KINDLE_EMAIL") or clients.CWA_READER2_KINDLE_FALLBACK
            )
    elif clients.CWA_SFTP_PROFILE_KEY in profiles or clients.CWA_SFTP_PROFILE_PASSWORD in profiles:
        is_key_mode = clients.CWA_SFTP_PROFILE_KEY in profiles
        service = clients.CWA_SFTP_SERVICE_KEY if is_key_mode else clients.CWA_SFTP_SERVICE_PASSWORD
        if is_key_mode:
            credential, _ = clients.ensure_sftp_test_keypair(SFTP_KEY_DIR)
        else:
            credential = values["FAMILY_LIBRARIAN_SFTP_PASSWORD"]
        wiring.cwa_client = clients.CwaClient(
            host_base_url=_client_host_base(values, clients.CWA_DEFAULT_HOST_PORT, "FAMILY_LIBRARIAN_CWA_HOST_PORT")
        )
        wiring.sftp_wiring = api.configure_cwa_sftp(
            sftp_host=service,
            sftp_port=clients.CWA_SFTP_PORT,
            sftp_username=clients.CWA_SFTP_USERNAME,
            sftp_ingest_path=clients.CWA_SFTP_INGEST_PATH,
            auth_mode="PrivateKey" if is_key_mode else "Password",
            credential=credential,
            opds_base_url=cwa_internal_url(values),
            opds_username=clients.CWA_DEFAULT_USERNAME,
            opds_password=clients.CWA_DEFAULT_PASSWORD,
            public_url=_public_url(values, clients.CWA_DEFAULT_HOST_PORT, "FAMILY_LIBRARIAN_CWA_HOST_PORT"),
        )

    if clients.ABS_PROFILE in profiles:
        wiring.abs_client = clients.AbsClient(
            host_base_url=_client_host_base(values, clients.ABS_DEFAULT_HOST_PORT, "FAMILY_LIBRARIAN_ABS_HOST_PORT")
        )
        token, library_id, folder_id = wiring.abs_client.ensure_bootstrapped()
        api.configure_audiobookshelf(
            base_url=clients.ABS_INTERNAL_URL,
            library_id=library_id,
            folder_id=folder_id,
            api_token=token,
            # Same LAB_EXTERNAL_HOST-aware public URL as CWA above.
            public_url=_public_url(values, clients.ABS_DEFAULT_HOST_PORT, "FAMILY_LIBRARIAN_ABS_HOST_PORT"),
        )

    if clients.SMTP_PROFILE in profiles:
        # Deliberately does not call any Family Librarian settings API,
        # unlike CWA/ABS above: SMTP configuration is the thing every
        # tests/test_smtp.py case exercises directly, not a prerequisite for
        # something else (nothing gates request creation on SMTP being
        # ready). Just construct the client so callers can reach Mailpit's
        # own API.
        wiring.smtp_client = clients.MailpitClient(
            base_url=_client_host_base(values, clients.SMTP_DEFAULT_HOST_PORT, "FAMILY_LIBRARIAN_SMTP_HOST_PORT")
        )

    if clients.MATRIX_PROFILE in profiles:
        # Unlike SMTP above, this DOES call Family Librarian's own settings
        # API: almost every matrix suite case needs a working, enabled bot
        # (identity link, outbound notification dispatch, inbound reply
        # routing all depend on it), so this configures+enables it as a
        # prerequisite the same way CWA/ABS do, rather than leaving that to
        # each case. tests/test_matrix.py's own MTX-01 still exercises the
        # configure/test/enable flow itself directly -- see that suite's
        # module docstring for how it does that despite the flow already
        # having run once here.
        matrix_base_url = _client_host_base(
            values, clients.MATRIX_DEFAULT_HOST_PORT, "FAMILY_LIBRARIAN_MATRIX_HOST_PORT"
        )
        clients.wait_for_matrix_ready(matrix_base_url)

        # Continuwuity's one-time bootstrap token, printed to this scenario's
        # own fresh `matrix` container's stdout -- required for the very
        # first account regardless of the fixed CONTINUWUITY_REGISTRATION_TOKEN
        # already configured (see compose.base.yaml's own comment). Polled
        # rather than read once: the container has only just reached
        # "running" (docker compose up --wait's own condition, no
        # healthcheck exists for this image), not necessarily finished
        # printing its startup banner yet.
        bootstrap_token = None
        deadline = time.monotonic() + 15.0
        while bootstrap_token is None:
            logs = _compose(
                values, project_name, "logs", clients.MATRIX_SERVICE, "--no-color",
                profiles=(clients.MATRIX_PROFILE,), capture=True,
            )
            bootstrap_token = matrix_fixture.parse_bootstrap_registration_token(logs.stdout + logs.stderr)
            if bootstrap_token is not None:
                break
            if time.monotonic() >= deadline:
                raise AssertionError("matrix container never printed its bootstrap registration token.")
            time.sleep(0.5)

        bot = clients.MatrixTestClient(matrix_base_url, clients.MATRIX_SERVER_NAME)
        bot_user_id, bot_access_token = _register_or_login_matrix_user(
            bot, clients.MATRIX_BOT_USERNAME, clients.MATRIX_BOT_PASSWORD, registration_token=bootstrap_token
        )

        household = clients.MatrixTestClient(matrix_base_url, clients.MATRIX_SERVER_NAME)
        household_user_id, household_access_token = _register_or_login_matrix_user(
            household,
            clients.MATRIX_HOUSEHOLD_USERNAME,
            clients.MATRIX_HOUSEHOLD_PASSWORD,
            registration_token=clients.MATRIX_REGISTRATION_TOKEN,
        )
        household.use_credentials(household_user_id, household_access_token)

        # Internal Compose-network address -- family-librarian's own
        # HttpMatrixClient calls this by service name, same split as
        # CWA/ABS's opds_base_url/ABS_INTERNAL_URL above.
        api.configure_matrix(
            homeserver_url=f"http://{clients.MATRIX_INTERNAL_HOST}:{clients.MATRIX_INTERNAL_PORT}",
            bot_user_id=bot_user_id,
            access_token=bot_access_token,
        )

        wiring.matrix_household = household
        wiring.matrix_bot_user_id = bot_user_id

        # The server name stays blank so the product derives it from the bot ID. The product's phone and computer
        # app help is turned on, as on a new installation, so it can be looked over here. It is set rather than left
        # alone because a reused database keeps what was saved before. Only Element Web can sign in to this lab
        # homeserver, and the sign-in text says so.
        if api.set_messaging_guidance(
            sign_in_instructions=clients.MATRIX_SIGN_IN_INSTRUCTIONS,
            web_app_url=_public_url(values, clients.ELEMENT_DEFAULT_HOST_PORT, "FAMILY_LIBRARIAN_ELEMENT_HOST_PORT"),
        ):
            api.set_show_element_help(True)
        else:
            _preset_setup_guidance(False, "messaging")

        if seed_newcomer:
            newcomer = clients.MatrixTestClient(matrix_base_url, clients.MATRIX_SERVER_NAME)
            _register_or_login_matrix_user(
                newcomer,
                clients.MATRIX_NEWCOMER_USERNAME,
                clients.MATRIX_NEWCOMER_PASSWORD,
                registration_token=clients.MATRIX_REGISTRATION_TOKEN,
            )

        if seed_readers:
            wiring.matrix_reader = api.ensure_reader(clients.CWA_READER1_EMAIL, clients.CWA_READER_DEFAULT_PASSWORD)

    if seed_newcomer and (clients.CWA_PROFILE in profiles or clients.MATRIX_PROFILE in profiles):
        api.ensure_reader(clients.NEWCOMER_EMAIL, clients.CWA_READER_DEFAULT_PASSWORD)

    return wiring


def _preset_setup_guidance(applied: bool, section: str) -> None:
    """`up` also deploys older product branches, which have nowhere to save guidance. Say so and carry on."""
    if not applied:
        print(f"This product build has no {section} setup guidance settings; skipped presetting them.", flush=True)


def _turn_off_daily_request_quotas(api: FamilyLibrarianApi) -> None:
    """Testing files many requests as the same accounts on one day, and cancelling them does not return daily quota."""
    if api.turn_off_default_request_quotas():
        print("Turned off the daily request quotas for testing (Settings > Acquisition limits).", flush=True)


def _print_connection_info(
    values: dict[str, str],
    *,
    cwa_running: bool = False,
    abs_running: bool = False,
    smtp_running: bool = False,
    matrix_running: bool = False,
    sftp_wiring: bool = False,
    cwa_relay_is_real: bool = False,
) -> None:
    """Print the manual-testing entry points for the services that are up.

    Both the normal ``up`` path and ``up --refresh`` use this.  Refresh does
    not receive profile arguments because it deliberately leaves destination
    services untouched, so its caller detects the services already in the
    Compose project before invoking this function.
    """
    print(flush=True)
    connections = [
        lab_common.ConnectionInfo(
            "Family Librarian",
            _port(values, DEFAULT_HOST_PORT, "FAMILY_LIBRARIAN_HOST_PORT"),
            credentials=(
                f"user: {values['FAMILY_LIBRARIAN_ADMIN_EMAIL']} / "
                f"password: {values['FAMILY_LIBRARIAN_ADMIN_PASSWORD']}"
            ),
        )
    ]
    if cwa_running:
        connections.append(
            lab_common.ConnectionInfo(
                "CWA",
                _port(values, clients.CWA_DEFAULT_HOST_PORT, "FAMILY_LIBRARIAN_CWA_HOST_PORT"),
                credentials=f"OPDS user: {clients.CWA_DEFAULT_USERNAME} / password: {clients.CWA_DEFAULT_PASSWORD}",
                note="already wired into Family Librarian",
            )
        )
        if not cwa_relay_is_real:
            connections.append(
                lab_common.ConnectionInfo(
                    "Mailpit (CWA Kindle relay)",
                    _port(values, clients.CWA_MAILPIT_DEFAULT_HOST_PORT, "FAMILY_LIBRARIAN_CWA_MAILPIT_HOST_PORT"),
                    credentials=(
                        f"SMTP host {clients.CWA_MAILPIT_INTERNAL_HOST}:{clients.CWA_MAILPIT_INTERNAL_PORT}, "
                        "plaintext AUTH"
                    ),
                    note="already configured as CWA's own outbound mail server (fake -- set "
                    "FAMILY_LIBRARIAN_CWA_SMTP_HOST in lab.env for a real relay)",
                )
            )
    if abs_running:
        connections.append(
            lab_common.ConnectionInfo(
                "Audiobookshelf",
                _port(values, clients.ABS_DEFAULT_HOST_PORT, "FAMILY_LIBRARIAN_ABS_HOST_PORT"),
                credentials=f"user: {clients.ABS_DEFAULT_USERNAME} / password: {clients.ABS_DEFAULT_PASSWORD}",
                note="already wired into Family Librarian",
            )
        )
    if smtp_running:
        connections.append(
            lab_common.ConnectionInfo(
                "Mailpit (SMTP)",
                _port(values, clients.SMTP_DEFAULT_HOST_PORT, "FAMILY_LIBRARIAN_SMTP_HOST_PORT"),
                credentials=(
                    f"SMTP host {clients.SMTP_INTERNAL_HOST}:{clients.SMTP_INTERNAL_PORT}, STARTTLS required, "
                    f"AUTH user: {clients.SMTP_AUTH_USERNAME} / password: {clients.SMTP_AUTH_PASSWORD}"
                ),
                note="not wired into Family Librarian; configure it via the Communications admin page",
            )
        )
    if matrix_running:
        connections.append(
            lab_common.ConnectionInfo(
                "Continuwuity (Matrix)",
                _port(values, clients.MATRIX_DEFAULT_HOST_PORT, "FAMILY_LIBRARIAN_MATRIX_HOST_PORT"),
                credentials=(
                    f"server {clients.MATRIX_SERVER_NAME}, bot {clients.MATRIX_BOT_USERNAME} / "
                    f"{clients.MATRIX_BOT_PASSWORD} (already wired into Family Librarian); "
                    f"Matrix account for reader1: {clients.MATRIX_HOUSEHOLD_USERNAME} / "
                    f"{clients.MATRIX_HOUSEHOLD_PASSWORD}"
                ),
                note=(
                    f"FL reader {clients.CWA_READER1_EMAIL} / {clients.CWA_READER_DEFAULT_PASSWORD} ready to link "
                    "it via the Matrix settings page -- not linked automatically"
                ),
            )
        )
        connections.append(
            lab_common.ConnectionInfo(
                "Element Web (Matrix client)",
                _port(values, clients.ELEMENT_DEFAULT_HOST_PORT, "FAMILY_LIBRARIAN_ELEMENT_HOST_PORT"),
                credentials=(
                    f"sign in as {clients.MATRIX_HOUSEHOLD_USERNAME} / {clients.MATRIX_HOUSEHOLD_PASSWORD} "
                    "(homeserver is fixed to this lab's Continuwuity)"
                ),
                note=(
                    "plain http: Element may warn about encryption; chat in an UNENCRYPTED direct message, "
                    "which is all the bot reads"
                ),
            )
        )
    if cwa_running or matrix_running:
        matrix_note = (
            f"; their messaging sign-in: {clients.MATRIX_NEWCOMER_USERNAME} / {clients.MATRIX_NEWCOMER_PASSWORD}"
            if matrix_running
            else ""
        )
        connections.append(
            lab_common.ConnectionInfo(
                "First-time setup test member",
                credentials=f"{clients.NEWCOMER_EMAIL} / {clients.CWA_READER_DEFAULT_PASSWORD}{matrix_note}",
                note="nothing set up yet, so the setup wizard opens on their first sign-in (once per account; "
                "created by './lab up' on builds that have the wizard)",
            )
        )
    if sftp_wiring:
        connections.append(
            lab_common.ConnectionInfo(
                "CWA ingest transport",
                note="SFTP, trusted and enabled during the original 'up' (see its output for the trust "
                "probe detail).",
            )
        )
    if cwa_running:
        connections.append(
            lab_common.ConnectionInfo(
                "CWA e-reader service account",
                credentials=(
                    f"{clients.CWA_EREADER_SERVICE_ACCOUNT_USERNAME} / "
                    f"{clients.CWA_EREADER_SERVICE_ACCOUNT_PASSWORD}"
                ),
                note="already saved into Family Librarian's CWA settings.",
            )
        )
        connections.append(
            lab_common.ConnectionInfo(
                "Seeded readers",
                credentials=(
                    f"{clients.CWA_READER1_EMAIL} / {clients.CWA_READER_DEFAULT_PASSWORD} and "
                    f"{clients.CWA_READER2_EMAIL} / {clients.CWA_READER_DEFAULT_PASSWORD}"
                ),
                note="each with a Kindle delivery target already configured (real addresses via "
                "lab.env's FAMILY_LIBRARIAN_READER1_KINDLE_EMAIL/_READER2_KINDLE_EMAIL, otherwise "
                "fake addresses reaching only the Mailpit relay above).",
            )
        )
        if cwa_relay_is_real:
            connections.append(
                lab_common.ConnectionInfo(
                    "CWA outbound relay",
                    credentials=(
                        "real -- "
                        f"{values.get('FAMILY_LIBRARIAN_CWA_SMTP_HOST', '')}:"
                        f"{values.get('FAMILY_LIBRARIAN_CWA_SMTP_PORT', '587')}"
                    ),
                    note="a real send still needs the \"from\" address on each Kindle's Approved "
                    "Personal Document Email list, and the app itself needs a send trigger -- see "
                    "docs/01 §8.",
                )
            )
    lab_common.print_connection_info(connections)


def _service_is_running(checks: dict[str, object], service_name: str) -> bool:
    """Whether a service reported by readiness is currently running.

    ``status`` gets its service inventory from the same Compose query used by
    ``_readiness``.  Keeping this small interpretation here prevents the
    human-facing connection section from advertising a profile whose container
    is present but stopped.
    """
    services = checks.get("compose_services")
    if not isinstance(services, dict):
        return False
    service = services.get(service_name)
    return isinstance(service, dict) and service.get("state") == "running"


def _probe(url: str) -> dict[str, object]:
    try:
        with urlopen(url, timeout=10) as response:  # noqa: S310 - the local URL is constructed above
            return {"url": url, "status": response.status, "ok": response.status == 200}
    except HTTPError as error:
        return {"url": url, "status": error.code, "ok": False, "error": str(error)}
    except URLError as error:
        return {"url": url, "status": None, "ok": False, "error": str(error.reason)}


def _redact(text: str, values: dict[str, str]) -> str:
    for name in _SECRET_NAMES:
        secret = values.get(name)
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return text


def _redact_configured_secrets(text: str, values: dict[str, str]) -> str:
    """For logs from third-party services: also hides any other configured password, token, secret or key, such
    as a real mail relay's."""
    for name, secret in values.items():
        if len(secret or "") >= 6 and re.search(r"PASSWORD|TOKEN|SECRET|API_KEY|PRIVATE_KEY", name):
            text = text.replace(secret, "[REDACTED]")
    return _redact(text, values)


def _capture_result(values: dict[str, str], project_name: str, checks: dict[str, object], outcome: str,
                    *, case_id: str | None = None) -> Path:
    artifact_name = project_name if case_id is None else f"{LAB_PROJECT_PREFIX}-{case_id.lower()}-{project_name.rsplit('-', 1)[-1]}"
    run_id = f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%S%fZ')}-{artifact_name}"
    run_directory = RESULTS_ROOT / run_id
    run_directory.mkdir(parents=True, exist_ok=False)

    ps = _compose(values, project_name, "ps", "--all", "--format", "json", profiles=ALL_PROFILES, capture=True)
    config = _compose(values, project_name, "config", "--no-interpolate", profiles=ALL_PROFILES, capture=True)
    logs = _compose(values, project_name, "logs", "--no-color", profiles=ALL_PROFILES, capture=True)

    (run_directory / "compose-ps.json").write_text(_redact(ps.stdout, values), encoding="utf-8")
    (run_directory / "compose-config.yaml").write_text(_redact(config.stdout, values), encoding="utf-8")
    (run_directory / "compose-logs.txt").write_text(_redact(logs.stdout + logs.stderr, values), encoding="utf-8")

    image = values.get("FAMILY_LIBRARIAN_IMAGE", "family-librarian-lab:dev")
    image_inspect = subprocess.run(
        ["docker", "image", "inspect", image, "--format", "{{json .RepoDigests}}"],
        text=True,
        capture_output=True,
        check=False,
    )
    record = {
        "run_id": run_id,
        "profile": PROFILE,
        "compose_project": project_name,
        "recorded_at_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "outcome": outcome,
        "health_checks": checks,
        "images": {"family_librarian": image, "repo_digests": image_inspect.stdout.strip() or None},
        "artifacts": {
            "compose_ps": "compose-ps.json",
            "compose_config": "compose-config.yaml",
            "compose_logs": "compose-logs.txt",
        },
    }
    result_path = run_directory / "results-base-readiness.json"
    result_path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return result_path


def _services_from_ps(compose_ps: str) -> dict[str, object]:
    services: dict[str, object] = {}
    for row in lab_common.parse_compose_ps_json(compose_ps):
        if not isinstance(row, dict):
            continue
        service = row.get("Service")
        if isinstance(service, str):
            services[service] = {
                "state": row.get("State"),
                "health": row.get("Health"),
                "exit_code": row.get("ExitCode"),
            }
    return services


def _compose_service_health(values: dict[str, str], project_name: str) -> tuple[dict[str, object], bool]:
    result = _compose(values, project_name, "ps", "--all", "--format", "json", profiles=ALL_PROFILES, capture=True)
    services = _services_from_ps(result.stdout)

    # No "clamav" entry: it's a separate, suite-shared container outside
    # this project now (see compose.base.yaml's `clamav` service comment) --
    # requiring one here would fail every scenario's readiness check
    # unconditionally, since this project never brings one up anymore.
    expected = {
        "postgres": ("running", "healthy"),
        "family-librarian": ("running", "healthy"),
        "migrate": ("exited", None),
    }
    if values.get("FAMILY_LIBRARIAN_LOCAL_DB_PROFILE") == _DISABLED_LOCAL_DB_PROFILE:
        # Shared-database scenario: the project has neither service by design;
        # FL's own /health/ready (checked separately) covers database access.
        del expected["postgres"], expected["migrate"]
    healthy = result.returncode == 0 and all(
        isinstance(services.get(name), dict)
        and services[name].get("state") == state
        and (health is None or services[name].get("health") == health)
        and (name != "migrate" or services[name].get("exit_code") == 0)
        for name, (state, health) in expected.items()
    )
    return services, healthy


def _readiness(values: dict[str, str], project_name: str) -> tuple[dict[str, object], bool]:
    """Destination checks (cwa/abs) are auto-detected from which containers
    this project actually has -- not from a caller-supplied profile list -- so
    `status`, which has no other record of what a given project brought up,
    reports correctly without special-casing."""
    base = _host_base(values)
    checks: dict[str, object] = {
        "live": _probe(f"{base}/health/live"),
        "ready": _probe(f"{base}/health/ready"),
    }
    services, services_ready = _compose_service_health(values, project_name)
    if clients.CWA_SERVICE in services:
        cwa_url = _client_host_base(values, clients.CWA_DEFAULT_HOST_PORT, "FAMILY_LIBRARIAN_CWA_HOST_PORT")
        checks["cwa"] = {"url": cwa_url, "ok": clients.CwaClient(host_base_url=cwa_url).ready()}
    if clients.ABS_SERVICE in services:
        abs_url = _client_host_base(values, clients.ABS_DEFAULT_HOST_PORT, "FAMILY_LIBRARIAN_ABS_HOST_PORT")
        checks["abs"] = {"url": abs_url, "ok": clients.AbsClient(host_base_url=abs_url).ready()}
    checks["compose_services"] = services
    passed = (
        all(bool(item.get("ok")) for name, item in checks.items() if name != "compose_services" and isinstance(item, dict))
        and services_ready
    )
    return checks, passed


def _status_service_lines(compose_ps: str, *, heading: str = "Lab services:") -> list[str]:
    """Render Compose's JSON into the small service inventory `status` needs.

    Compose's JSON includes command lines, labels, mounts, and image metadata.
    They are useful to Docker, but they obscure the answer a person needs from
    `lab status`: which services are up, whether they are healthy, and how to
    reach them.
    """
    entries = [entry for entry in lab_common.parse_compose_ps_json(compose_ps) if isinstance(entry, dict)]
    if not entries:
        return [f"{heading} none"]

    rows: list[tuple[str, str, str, str, str]] = []
    for entry in entries:
        ports: list[str] = []
        for publisher in entry.get("Publishers") or []:
            if not isinstance(publisher, dict):
                continue
            published = publisher.get("PublishedPort")
            if not published:
                continue
            mapping = f"{published}->{publisher.get('TargetPort', '?')}/{publisher.get('Protocol', 'tcp')}"
            if mapping not in ports:
                ports.append(mapping)
        rows.append(
            (
                str(entry.get("Service") or entry.get("Name") or "?"),
                str(entry.get("State") or "unknown"),
                str(entry.get("Health") or "-"),
                str(entry.get("Status") or "-"),
                ", ".join(ports) or "-",
            )
        )

    headings = ("SERVICE", "STATE", "HEALTH", "STATUS", "PORTS")
    widths = [max(len(heading), *(len(row[index]) for row in rows)) for index, heading in enumerate(headings)]
    lines = [heading, "  " + "  ".join(column.ljust(widths[index]) for index, column in enumerate(headings))]
    lines.extend("  " + "  ".join(value.ljust(widths[index]) for index, value in enumerate(row)) for row in rows)
    return lines


def _provider_state(checks: dict[str, object], provider: ProviderConfig) -> str:
    if not _service_is_running(checks, provider.app_service):
        return "not running"
    down = [
        s for s in (provider.vpn_service, *(provider.companion_services or ()))
        if s and not _service_is_running(checks, s)
    ]
    return f"degraded (not running: {', '.join(down)})" if down else "running"


def _status_provider_lines(
    checks: dict[str, object], stack_services: dict[str, dict[str, object]] | None = None,
) -> list[str]:
    """External-provider plugins from external-providers.local.yaml.

    Container state comes from the same Compose query _readiness() already
    ran (checks["compose_services"]) -- docker compose ps matches by Compose
    project label, not by which -f files this particular invocation passed,
    so a provider's containers (started under a separate --ep overlay file)
    already appear there with no extra Compose call needed here. Lists every
    *configured* provider, not just running ones, so an operator can see at a
    glance that a provider they expected to be up with --ep isn't."""
    providers = _load_provider_registry()
    if not providers:
        return []
    lines = ["External providers:"]
    for provider in sorted(providers.values(), key=lambda p: p.name):
        if provider.stacks:
            services: dict[str, object] = {}
            for stack in provider.stacks:
                services.update((stack_services or {}).get(stack.project, {}))
            state = _provider_state({"compose_services": services}, provider)
        else:
            state = _provider_state(checks, provider)
        lines.append(f"  {provider.name}: {state} -- {provider.internal_url}")
    return lines


def _status_readiness_lines(checks: dict[str, object], passed: bool) -> list[str]:
    """Make the probe result useful at a glance, without repeating the service table."""
    lines = ["Readiness:"]
    for name, check in checks.items():
        if name == "compose_services" or not isinstance(check, dict):
            continue
        ok = "OK" if check.get("ok") else "FAIL"
        detail = str(check.get("url") or check.get("status") or "")
        lines.append(f"  {name.upper():<7} {ok:<4} {detail}")
    lines.append(f"Overall: {'healthy' if passed else 'unhealthy'}")
    return lines


def _wait_for_service(
    values: dict[str, str], project_name: str, service_name: str, *, timeout_seconds: int = 360
) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        services, _ = _compose_service_health(values, project_name)
        service = services.get(service_name)
        if isinstance(service, dict) and service.get("state") == "running" and service.get("health") in ("healthy", ""):
            return
        time.sleep(2)
    raise AssertionError(f"{service_name} did not become ready within six minutes after restart.")


def ensure_shared_clamav() -> dict[str, str]:
    """Bring up one ClamAV container for a whole suite's case list, replacing
    the old per-case bring-up/teardown of `clamav` under the `base` profile.

    Meant to be called from a suite's own `@SUITE.setup` (see
    `tests/test_base_security.py` for the reference shape) with its return
    value assigned to `scenario_factory.extra_env` -- every case built by
    that factory for the rest of the suite then points its
    `FAMILY_LIBRARIAN_CLAMAV_HOST`/`_PORT` at this shared instance instead of
    a fresh per-case one. Idempotent: a second call while the container from
    a still-running suite (or one killed before its own teardown ran) is
    already up just confirms it's healthy and reuses it, rather than
    failing or creating a duplicate.

    ClamAV's virus database never changes between cases -- nothing writes to
    it, and the two scanner-outage fault cases (`SEC-03`, `ABS-06`) stop/start
    the process via `stop_service()`/`start_service()` against the *scenario's
    own* project, never this one -- so paying its ~180s worst-case startup
    budget and a full volume rebuild for every single case was pure waste,
    not a safety requirement. Measured cost before this change: a consistent
    ~16-18s Compose down+up+readiness delta per case regardless of profile,
    across every existing suite.
    """
    values = _load_lab_env()
    host_port = values.get("FAMILY_LIBRARIAN_CLAMAV_HOST_PORT") or DEFAULT_SHARED_CLAMAV_HOST_PORT
    env = {**values, "FAMILY_LIBRARIAN_CLAMAV_HOST_PORT": host_port}
    _run_or_exit(env, SHARED_CLAMAV_PROJECT, "up", "-d", "--wait", "clamav", profiles=(SHARED_CLAMAV_PROFILE,))
    return {
        "FAMILY_LIBRARIAN_CLAMAV_HOST": "lab-host-gateway",
        "FAMILY_LIBRARIAN_CLAMAV_PORT": host_port,
    }


def teardown_shared_clamav() -> None:
    """Suite-level `@SUITE.teardown` counterpart to `ensure_shared_clamav()`.

    Best-effort: `capture=True` and no exit-on-failure, matching
    `_BaseScenario.__exit__`'s own teardown call -- a teardown that raises
    would mask every case result the suite just recorded (see
    `agent/suites.py`'s `run_suite()`, which already treats a raising
    teardown_fn as a non-fatal warning, but there is no reason to also make
    it a hard compose failure here).
    """
    if _RUN_OWNS_SHARED_SERVICES:
        # `lab run` keeps ClamAV up across suites and tears it down once at
        # the end (see handle_run). Rebuilding it, volume and all, at every
        # suite boundary cost 23-43 s each time (measured 2026-09-30).
        return
    _stop_shared_clamav()


def _stop_shared_clamav() -> None:
    values = _load_lab_env()
    _compose(
        values, SHARED_CLAMAV_PROJECT, "down", "--volumes", "--remove-orphans",
        profiles=(SHARED_CLAMAV_PROFILE,), capture=True,
    )


#: True while `lab run` owns the shared services' lifetime; suite teardowns
#: then leave them running for the next suite.
_RUN_OWNS_SHARED_SERVICES = False

SHARED_POSTGRES_PROFILE = "shared-postgres"
SHARED_POSTGRES_PROJECT = "family-librarian-lab-shared-postgres"
SHARED_POSTGRES_SERVICE = "shared-postgres"
DEFAULT_SHARED_POSTGRES_HOST_PORT = "15432"
TEMPLATE_DATABASE = "fl_template"
#: A profile no scenario enables, so a shared-database scenario starts neither
#: its own `postgres` nor `migrate` (see compose.base.yaml).
_DISABLED_LOCAL_DB_PROFILE = "local-db"


def _docker_bridge_gateway() -> str:
    """The default bridge's gateway address, reachable from any container.

    The shared database is published only there, so scenario containers can
    reach it and the LAN cannot.
    """
    result = subprocess.run(
        ["docker", "network", "inspect", "bridge", "--format", "{{(index .IPAM.Config 0).Gateway}}"],
        capture_output=True, text=True, check=False,
    )
    address = result.stdout.strip()
    if result.returncode or not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", address):
        raise SystemExit(f"Could not determine the Docker bridge gateway address: {result.stderr.strip()}")
    return address


def _shared_psql(values: dict[str, str], sql: str) -> None:
    result = _compose(
        values, SHARED_POSTGRES_PROJECT, "exec", "-T", SHARED_POSTGRES_SERVICE,
        "psql", "-v", "ON_ERROR_STOP=1", "-U", "family_librarian", "-d", "postgres", "-c", sql,
        profiles=(SHARED_POSTGRES_PROFILE,), capture=True,
    )
    if result.returncode:
        raise AssertionError(f"Shared Postgres command failed ({sql}): {_redact(result.stderr, values).strip()}")


def ensure_shared_postgres(values: dict[str, str]) -> dict[str, str]:
    """Start one Postgres for the run and migrate a template database into it.

    Always starts clean (a stale server from a crashed run could hold an old
    template), and migrates with the image this run just built, so every
    scenario starts from exactly the schema under test. Running migrations
    once per run against an empty database is the same coverage the old
    per-scenario `migrate` container gave. Returns the environment a scenario
    needs, minus its own database name (see _BaseScenario).
    """
    gateway = values.get("FAMILY_LIBRARIAN_SHARED_POSTGRES_BIND") or _docker_bridge_gateway()
    port = values.get("FAMILY_LIBRARIAN_SHARED_POSTGRES_HOST_PORT") or DEFAULT_SHARED_POSTGRES_HOST_PORT
    env = {**values, "FAMILY_LIBRARIAN_SHARED_POSTGRES_BIND": gateway, "FAMILY_LIBRARIAN_SHARED_POSTGRES_HOST_PORT": port}
    profiles = (SHARED_POSTGRES_PROFILE,)
    _run_or_exit(env, SHARED_POSTGRES_PROJECT, "down", "--volumes", "--remove-orphans", profiles=profiles)
    _run_or_exit(env, SHARED_POSTGRES_PROJECT, "up", "-d", "--wait", SHARED_POSTGRES_SERVICE, profiles=profiles)
    _shared_psql(env, f'CREATE DATABASE "{TEMPLATE_DATABASE}"')

    # The product's own --migrate entry point, on the shared server's network
    # by service name, not through the published port.
    image = values.get("FAMILY_LIBRARIAN_IMAGE", "family-librarian-lab:dev")
    password = values["FAMILY_LIBRARIAN_POSTGRES_PASSWORD"]
    migrate = subprocess.run(
        [
            "docker", "run", "--rm", "--network", f"{SHARED_POSTGRES_PROJECT}_default",
            "-e", "ConnectionStrings__FamilyLibrarian="
            f"Host={SHARED_POSTGRES_SERVICE};Port=5432;Database={TEMPLATE_DATABASE};"
            f"Username=family_librarian;Password={password}",
            image, "--migrate",
        ],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    if migrate.returncode:
        raise SystemExit(
            f"Migrating the shared template database failed (exit {migrate.returncode}):\n"
            f"{_redact(migrate.stdout + migrate.stderr, values)}"
        )
    return {
        "FAMILY_LIBRARIAN_LOCAL_DB_PROFILE": _DISABLED_LOCAL_DB_PROFILE,
        "FAMILY_LIBRARIAN_DB_HOST": gateway,
        "FAMILY_LIBRARIAN_DB_PORT": port,
        "FAMILY_LIBRARIAN_SHARED_POSTGRES_BIND": gateway,
        "FAMILY_LIBRARIAN_SHARED_POSTGRES_HOST_PORT": port,
    }


def create_scenario_database(values: dict[str, str], database: str) -> None:
    """A fresh, already-migrated database for one scenario; sub-second."""
    _shared_psql(values, f'CREATE DATABASE "{database}" TEMPLATE "{TEMPLATE_DATABASE}"')


def drop_scenario_database(values: dict[str, str], database: str) -> None:
    """Best-effort: the whole server is discarded at the end of the run anyway."""
    try:
        _shared_psql(values, f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')
    except AssertionError as error:
        print(f"Warning: {error}", file=sys.stderr, flush=True)


def _stop_shared_postgres(values: dict[str, str]) -> None:
    _compose(
        values, SHARED_POSTGRES_PROJECT, "down", "--volumes", "--remove-orphans",
        profiles=(SHARED_POSTGRES_PROFILE,), capture=True,
    )


SHARED_CWA_PROJECT = "family-librarian-lab-shared-cwa"
#: Services that live in the shared CWA project instead of each scenario's.
SHARED_CWA_SERVICES = (clients.CWA_SERVICE, clients.CWA_MAILPIT_SERVICE)
SHARED_CWA_INGEST_DIR = REPO_ROOT / "runtime" / "shared-cwa-ingest"
#: Scenario profiles that include CWA; only those scenarios use the shared one.
_CWA_SCENARIO_PROFILES = (clients.CWA_PROFILE, clients.CWA_SFTP_PROFILE_KEY, clients.CWA_SFTP_PROFILE_PASSWORD)
_DISABLED_CWA_PROFILE = "shared-cwa-elsewhere"

# Runs inside the shared CWA as its own user. Clears the watched ingest folder
# first so nothing new is imported mid-reset, removes every book through
# Calibre's own CLI (CWA's catalog reflects removals immediately; measured
# 0.96 s on 2026-09-30), then reports what is left so the lab can refuse to
# run a case against a library that is not empty.
_CWA_RESET_SCRIPT = r"""
set -e
find /cwa-book-ingest -mindepth 1 -delete
ids=$(calibredb list --library-path /calibre-library -f id --for-machine 2>/dev/null   | python3 -c 'import json,sys; print(",".join(str(b["id"]) for b in json.load(sys.stdin)))')
if [ -n "$ids" ]; then calibredb remove --permanent --library-path /calibre-library "$ids" >/dev/null 2>&1; fi
calibredb list --library-path /calibre-library -f id --for-machine 2>/dev/null   | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))'
"""


def cwa_internal_url(values: dict[str, str]) -> str:
    """The CWA address Family Librarian's container uses. `cwa:8083` only
    resolves inside a scenario's own project; the shared CWA is reached
    through the host gateway, where it publishes its port."""
    if values.get("FAMILY_LIBRARIAN_SHARED_CWA_ACTIVE"):
        return f"http://lab-host-gateway:{_port(values, clients.CWA_DEFAULT_HOST_PORT, 'FAMILY_LIBRARIAN_CWA_HOST_PORT')}"
    return clients.CWA_INTERNAL_URL


def shared_cwa_enabled(values: dict[str, str]) -> bool:
    """On by default; FAMILY_LIBRARIAN_SHARED_CWA=false in lab.env restores a
    fresh CWA per scenario (the old behaviour) without a code change."""
    return values.get("FAMILY_LIBRARIAN_SHARED_CWA", "true").strip().lower() not in ("0", "false", "no", "off")


def _shared_cwa_project_values(values: dict[str, str]) -> dict[str, str]:
    """Environment for commands against the shared CWA project itself: the
    lab's normal values (so its CWA profiles stay enabled) plus the shared
    ingest directory. Never the scenario overrides, which disable CWA."""
    return {**values, "FAMILY_LIBRARIAN_CWA_INGEST_SOURCE": str(SHARED_CWA_INGEST_DIR)}


def ensure_shared_cwa(values: dict[str, str]) -> dict[str, str] | None:
    """Start one CWA (and its mail relay) for the whole run.

    Returns the environment a CWA scenario merges in, or None when disabled.
    Every scenario still starts from an empty library (reset_shared_cwa());
    what it no longer pays for is CWA's ~15 s first boot.
    """
    if not shared_cwa_enabled(values):
        return None
    _start_shared_cwa(values)
    return {
        "FAMILY_LIBRARIAN_SCENARIO_CWA_PROFILE": _DISABLED_CWA_PROFILE,
        "FAMILY_LIBRARIAN_SCENARIO_CWA_SFTP_KEY_PROFILE": _DISABLED_CWA_PROFILE,
        "FAMILY_LIBRARIAN_SCENARIO_CWA_SFTP_PASSWORD_PROFILE": _DISABLED_CWA_PROFILE,
        "FAMILY_LIBRARIAN_CWA_INGEST_SOURCE": str(SHARED_CWA_INGEST_DIR),
        "FAMILY_LIBRARIAN_SHARED_CWA_ACTIVE": "1",
    }


def _start_shared_cwa(values: dict[str, str]) -> None:
    """A new CWA with empty volumes and an empty ingest folder: how every run begins, and how a stuck one is
    replaced. Scenarios apply their own CWA settings each time, so nothing else has to be restored."""
    project_values = _shared_cwa_project_values(values)
    profiles = (clients.CWA_PROFILE,)
    _run_or_exit(project_values, SHARED_CWA_PROJECT, "down", "--volumes", "--remove-orphans", profiles=profiles)
    _prepare_shared_cwa_ingest_dir(values)
    _run_or_exit(project_values, SHARED_CWA_PROJECT, "up", "-d", "--wait", *SHARED_CWA_SERVICES, profiles=profiles)


def _prepare_shared_cwa_ingest_dir(values: dict[str, str]) -> None:
    """An empty host directory owned by the uid FL, CWA and the SFTP sidecars
    all write as (1654). Ownership is set from a container because the lab
    user cannot chown to another uid."""
    SHARED_CWA_INGEST_DIR.mkdir(parents=True, exist_ok=True)
    image = values.get("FAMILY_LIBRARIAN_CWA_IMAGE") or clients.CWA_DEFAULT_IMAGE
    uid = str(clients.CWA_SFTP_UID_GID)
    result = subprocess.run(
        [
            "docker", "run", "--rm", "--entrypoint", "sh", "-v", f"{SHARED_CWA_INGEST_DIR}:/ingest", image,
            "-c", f"find /ingest -mindepth 1 -delete && chown {uid}:{uid} /ingest && chmod 775 /ingest",
        ],
        capture_output=True, text=True, check=False,
    )
    if result.returncode:
        raise SystemExit(f"Could not prepare the shared CWA ingest directory: {result.stderr.strip()}")


def _empty_cwa_library(
    project_values: dict[str, str], project_name: str, profiles: Sequence[str], values: dict[str, str]
) -> None:
    """Remove every book from a running CWA and empty its ingest folder, retrying until the count is zero.
    Raises AssertionError if the library cannot be emptied."""
    remaining = ""
    # An ingest a previous case started can land between the removal and the
    # count, so retry a few times before refusing to run the case.
    for _ in range(5):
        result = _compose(
            project_values, project_name, "exec", "-T", "-u", str(clients.CWA_SFTP_UID_GID),
            "-e", "HOME=/tmp", clients.CWA_SERVICE, "sh", "-c", _CWA_RESET_SCRIPT,
            profiles=profiles, capture=True,
        )
        remaining = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else ""
        if result.returncode == 0 and remaining == "0":
            break
        time.sleep(1)
    else:
        raise AssertionError(
            f"Could not empty the shared CWA library (remaining={remaining!r}): {_redact(result.stderr, values).strip()}"
        )


#: CWA can restart its own web process after a settings save, so one refused request does not mean it is stuck.
_SHARED_CWA_ANSWER_ATTEMPTS = 4
_SHARED_CWA_ANSWER_RETRY_SECONDS = 5.0

#: Where the details of each CWA replaced during the current `run` were saved, for the run's own summary.
_SHARED_CWA_REPLACEMENTS: list[Path] = []


def reset_shared_cwa(values: dict[str, str]) -> None:
    """Give the next case an empty, working CWA and an empty CWA mail relay.

    A shared CWA that no longer works is replaced once. Otherwise a single hang fails every later case that needs
    CWA. The case during which it stopped working keeps its own result.
    """
    problem = _shared_cwa_problem(values)
    if problem:
        details = _save_shared_cwa_diagnostics(values, problem)
        _announce(f"WARNING: the shared CWA is not working: {problem}\nReplacing it. Details saved in {details}")
        _SHARED_CWA_REPLACEMENTS.append(details)
        try:
            _start_shared_cwa(values)
        # SystemExit too: preparing the ingest folder raises it, and it would otherwise end the whole run.
        except (RuntimeError, SystemExit) as error:
            raise AssertionError(f"The shared CWA could not be replaced: {error} Earlier details: {details}") from error
        problem = _shared_cwa_problem(values)
        if problem:
            raise AssertionError(
                f"The shared CWA still does not work after being replaced: {problem} Earlier details: {details}"
            )
    mailpit = clients.MailpitClient(
        _client_host_base(values, clients.CWA_MAILPIT_DEFAULT_HOST_PORT, "FAMILY_LIBRARIAN_CWA_MAILPIT_HOST_PORT")
    )
    mailpit.clear()


def _shared_cwa_problem(values: dict[str, str]) -> str | None:
    """Start the shared CWA if needed and empty its library. Returns why it cannot be used, or None.

    `up --wait` first: a previous case may have stopped CWA (fault cases do) and failed before starting it again;
    it is a no-op when already running. It also fails for a running container Docker has marked unhealthy.
    """
    project_values = _shared_cwa_project_values(values)
    profiles = (clients.CWA_PROFILE,)
    started = _compose(
        project_values, SHARED_CWA_PROJECT, "up", "-d", "--wait", *SHARED_CWA_SERVICES,
        profiles=profiles, capture=True,
    )
    if started.returncode:
        last_lines = " | ".join(_redact(started.stderr, values).strip().splitlines()[-3:])
        return f"`docker compose up --wait` failed (exit {started.returncode}): {last_lines}"
    if not _shared_cwa_answers(values):
        return "it did not answer a catalog search."
    try:
        _empty_cwa_library(project_values, SHARED_CWA_PROJECT, profiles, values)
    except AssertionError as error:
        return str(error)
    return None


def _shared_cwa_answers(values: dict[str, str]) -> bool:
    """A container can pass its own health check while the catalog hangs, so ask the catalog itself."""
    cwa = clients.CwaClient(
        host_base_url=_client_host_base(values, clients.CWA_DEFAULT_HOST_PORT, "FAMILY_LIBRARIAN_CWA_HOST_PORT")
    )
    for attempt in range(_SHARED_CWA_ANSWER_ATTEMPTS):
        if cwa.answers():
            return True
        if attempt + 1 < _SHARED_CWA_ANSWER_ATTEMPTS:
            time.sleep(_SHARED_CWA_ANSWER_RETRY_SECONDS)
    return False


def _save_shared_cwa_diagnostics(values: dict[str, str], problem: str) -> Path:
    """Keep what is about to be destroyed: logs, and Docker's state including its recent health check results.
    Collecting is best effort; failing to collect must not stop the replacement."""
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    directory = RESULTS_ROOT / f"{stamp}-shared-cwa-diagnostics"
    project_values = _shared_cwa_project_values(values)

    def compose_output(*arguments: str) -> str:
        result = _compose(
            project_values, SHARED_CWA_PROJECT, *arguments, profiles=(clients.CWA_PROFILE,), capture=True
        )
        return result.stdout + result.stderr

    def container_state() -> str:
        identifiers = _compose(
            project_values, SHARED_CWA_PROJECT, "ps", "--all", "--quiet",
            profiles=(clients.CWA_PROFILE,), capture=True,
        ).stdout.split()
        if not identifiers:
            return "No containers.\n"
        # Only .State: the rest of `inspect` carries the container's environment.
        result = subprocess.run(
            ["docker", "inspect", "--format", "{{.Name}} {{json .State}}", *identifiers],
            text=True, encoding="utf-8", errors="replace", capture_output=True, check=False,
        )
        return result.stdout + result.stderr

    collectors = {
        "problem.txt": lambda: problem + "\n",
        "container-state.txt": container_state,
        "compose-ps.json": lambda: compose_output("ps", "--all", "--format", "json"),
        "compose-logs.txt": lambda: compose_output("logs", "--no-color", "--timestamps"),
    }
    try:
        directory.mkdir(parents=True, exist_ok=True)
        for name, collect in collectors.items():
            (directory / name).write_text(_redact_configured_secrets(collect(), values), encoding="utf-8")
    except (OSError, subprocess.SubprocessError) as error:
        _announce(f"Could not save all shared CWA details in {directory}: {error}")
    return directory


def _announce(message: str) -> None:
    dashboard = lab_common.active_dashboard()
    if dashboard is not None:
        dashboard.print(message)
    else:
        print(message, file=sys.stderr, flush=True)


def _stop_shared_cwa(values: dict[str, str]) -> None:
    _compose(
        _shared_cwa_project_values(values), SHARED_CWA_PROJECT, "down", "--volumes", "--remove-orphans",
        *_SCENARIO_STOP_TIMEOUT, profiles=(clients.CWA_PROFILE,), capture=True,
    )


def _scenario_database_name(project_name: str) -> str:
    """`fl_<case>_<timestamp>`: unique per scenario and under Postgres's 63-byte limit."""
    name = "fl_" + project_name.removeprefix("family-librarian-lab-").replace("-", "_")
    if not re.fullmatch(r"[a-z0-9_]{1,63}", name):
        raise ValueError(f"Cannot derive a database name from project {project_name!r}")
    return name


def ensure_gutenberg_fixture_tls() -> dict[str, str]:
    """Suite-level setup (`@SUITE.setup`, tests/test_gutenberg.py): generates
    a self-signed CA + server certificate for the suite's fixture mirror
    (the `gutenberg-fixture` compose service), writes the fixture archive/
    feed it serves, and returns the `extra_env` overrides every case in the
    suite needs to point family-librarian's real Gutenberg sync at that
    fixture instead of the real internet.

    HTTPS is not optional here: GutenbergCatalogOptions/GutenbergMirrorOptions
    validate every configured URL as absolute HTTPS at DI startup (confirmed
    against real code -- no bypass hook exists anywhere in DependencyInjection.cs),
    so a plain static-file HTTP server (the original punch-list plan's
    assumption) cannot work.

    The combined CA bundle appends the lab's CA to the real
    family-librarian-lab:dev image's own system trust store (extracted fresh
    each call, in case the image was rebuilt) rather than replacing it --
    this suite is the only one that ever points SSL_CERT_FILE at the result,
    so nothing else is affected either way, but there's no reason to trust
    less than "the real store plus one more CA" when it costs nothing extra.
    The CA/server cert themselves are cached on disk and only regenerated if
    missing -- regenerating them every run would be safe but pointless
    churn, unlike the bundle extraction.
    """
    GUTENBERG_TLS_DIR.mkdir(parents=True, exist_ok=True)
    ca_key = GUTENBERG_TLS_DIR / "ca.key"
    ca_cert = GUTENBERG_TLS_DIR / "ca.pem"
    server_key = GUTENBERG_TLS_DIR / "server.key"
    server_cert = GUTENBERG_TLS_DIR / "server.pem"

    if not ca_cert.exists():
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "3650",
                "-keyout", str(ca_key), "-out", str(ca_cert),
                "-subj", "/CN=family-librarian-lab-gutenberg-ca",
            ],
            check=True, capture_output=True,
        )

    if not server_cert.exists():
        server_csr = GUTENBERG_TLS_DIR / "server.csr"
        ext_file = GUTENBERG_TLS_DIR / "server.ext"
        ext_file.write_text("basicConstraints=CA:FALSE\nsubjectAltName=DNS:gutenberg-fixture\n")
        subprocess.run(
            [
                "openssl", "req", "-newkey", "rsa:2048", "-nodes",
                "-keyout", str(server_key), "-out", str(server_csr),
                "-subj", "/CN=gutenberg-fixture",
            ],
            check=True, capture_output=True,
        )
        subprocess.run(
            [
                "openssl", "x509", "-req", "-in", str(server_csr), "-CA", str(ca_cert), "-CAkey", str(ca_key),
                "-CAcreateserial", "-out", str(server_cert), "-days", "3650", "-extfile", str(ext_file),
            ],
            check=True, capture_output=True,
        )

    image = os.environ.get("FAMILY_LIBRARIAN_IMAGE", "family-librarian-lab:dev")
    base_bundle = subprocess.run(
        ["docker", "run", "--rm", "--entrypoint", "cat", image, "/etc/ssl/certs/ca-certificates.crt"],
        check=True, capture_output=True, text=True,
    ).stdout
    GUTENBERG_CA_BUNDLE_PATH.write_text(base_bundle + "\n" + ca_cert.read_text())

    GUTENBERG_FIXTURE_ROOT.mkdir(parents=True, exist_ok=True)
    books = gutenberg_fixtures.diversity_books() + gutenberg_fixtures.SEARCH_TARGET_BOOKS
    (GUTENBERG_FIXTURE_ROOT / "rdf-files.tar.bz2").write_bytes(gutenberg_fixtures.build_archive(books))
    (GUTENBERG_FIXTURE_ROOT / "today.rss").write_bytes(
        gutenberg_fixtures.build_recent_updates_rss([book.gutenberg_id for book in books])
    )
    # GutenbergCatalogSynchronizer.SynchronizeIncrementalAsync fetches each
    # recently-updated id individually from EbookRdfBaseUrl + "{id}/pg{id}.rdf"
    # -- confirmed for real: the very first sync in a scenario is actually
    # triggered by GutenbergCatalogHostedService automatically (not this
    # suite's own explicit POST /sync), which runs a correct full sync
    # against ArchiveUrl; POST /sync then finds the catalog already ready and
    # runs *incrementally* instead, which silently overwrote every fixture
    # book with real internet content the first time this was missed --
    # EbookRdfBaseUrl was the one Gutenberg URL not yet overridden.
    for book in books:
        book_dir = GUTENBERG_FIXTURE_ROOT / "cache" / "epub" / str(book.gutenberg_id)
        book_dir.mkdir(parents=True, exist_ok=True)
        (book_dir / f"pg{book.gutenberg_id}.rdf").write_bytes(gutenberg_fixtures.build_rdf(book))

    # ABS-05 fetches each member of a real Gutenberg-style audio bundle
    # through GutenbergFileResolver.  These paths are intentionally the
    # resolver's split-digit mirror paths, not the RDF's public /files paths.
    for mirror_path, content in gutenberg_fixtures.multi_track_mirror_files():
        destination = GUTENBERG_FIXTURE_ROOT / mirror_path.lstrip("/")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(content)

    # GUT-12 fetches book 10009's real EPUB through GutenbergProvider.FetchAsync,
    # same split-digit mirror-path translation as the audio bundle above.
    for mirror_path, content in gutenberg_fixtures.foreign_edition_mirror_files():
        destination = GUTENBERG_FIXTURE_ROOT / mirror_path.lstrip("/")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(content)

    return {
        "SSL_CERT_FILE": "/etc/ssl/lab-gutenberg-ca-bundle.pem",
        "GutenbergCatalog__ArchiveUrl": f"{clients.GUTENBERG_FIXTURE_INTERNAL_URL}/rdf-files.tar.bz2",
        "GutenbergCatalog__RecentUpdatesFeedUrl": f"{clients.GUTENBERG_FIXTURE_INTERNAL_URL}/today.rss",
        "GutenbergCatalog__EbookRdfBaseUrl": f"{clients.GUTENBERG_FIXTURE_INTERNAL_URL}/cache/epub/",
        "GutenbergMirrors__BaseUris__0": f"{clients.GUTENBERG_FIXTURE_INTERNAL_URL}/",
        "GutenbergCatalog__MinimumBookCount": "1",
        "FAMILY_LIBRARIAN_GUTENBERG_TLS_DIR": str(GUTENBERG_TLS_DIR),
        "FAMILY_LIBRARIAN_GUTENBERG_FIXTURE_ROOT": str(GUTENBERG_FIXTURE_ROOT),
    }


def ensure_smtp_fixture_tls() -> dict[str, str]:
    """Suite-level setup (`@SUITE.setup`, tests/test_smtp.py): generates a
    self-signed CA + server certificate for the suite's fixture SMTP catcher
    (the `mailpit` compose service) and returns the `extra_env` overrides
    that trust it.

    TLS is not optional here: SmtpSecurityMode has no plaintext option (see
    family-librarian's own SmtpSettings.cs doc comment, "Plaintext SMTP is
    intentionally not an option") and MailKitSmtpTestSender's
    SecureSocketOptions.StartTls REQUIRES the server to support STARTTLS and
    presents a certificate MailKit validates against the app's own trust
    store -- a self-signed cert the family-librarian container doesn't trust
    would fail every case here (SslHandshakeException), not just ones that
    mean to test that path. Same "extend the image's own trust store, don't
    replace it" approach as ensure_gutenberg_fixture_tls(), deliberately
    using a separate CA/bundle/mount rather than sharing that suite's: only
    one suite is ever active in a given scenario, so there's no benefit to
    merging them, and keeping them independent means neither suite's own
    SSL_CERT_FILE override has to know the other exists.

    The CA/server cert are cached on disk and only regenerated if missing --
    confirmed for real (see this suite's own smoke test) that Mailpit
    accepts them for STARTTLS and that MailKit's default certificate
    validation accepts them once SSL_CERT_FILE points at the combined
    bundle. The server cert's CN/SAN is `mailpit` -- clients.SMTP_INTERNAL_HOST,
    the same name family-librarian's own container resolves on the Compose
    network, so hostname validation matches for real, not just chain
    validation.
    """
    SMTP_TLS_DIR.mkdir(parents=True, exist_ok=True)
    ca_key = SMTP_TLS_DIR / "ca.key"
    ca_cert = SMTP_TLS_DIR / "ca.pem"
    server_key = SMTP_TLS_DIR / "server.key"
    server_cert = SMTP_TLS_DIR / "server.pem"

    if not ca_cert.exists():
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "3650",
                "-keyout", str(ca_key), "-out", str(ca_cert),
                "-subj", "/CN=family-librarian-lab-smtp-ca",
            ],
            check=True, capture_output=True,
        )

    if not server_cert.exists():
        server_csr = SMTP_TLS_DIR / "server.csr"
        ext_file = SMTP_TLS_DIR / "server.ext"
        ext_file.write_text(f"basicConstraints=CA:FALSE\nsubjectAltName=DNS:{clients.SMTP_INTERNAL_HOST}\n")
        subprocess.run(
            [
                "openssl", "req", "-newkey", "rsa:2048", "-nodes",
                "-keyout", str(server_key), "-out", str(server_csr),
                "-subj", f"/CN={clients.SMTP_INTERNAL_HOST}",
            ],
            check=True, capture_output=True,
        )
        subprocess.run(
            [
                "openssl", "x509", "-req", "-in", str(server_csr), "-CA", str(ca_cert), "-CAkey", str(ca_key),
                "-CAcreateserial", "-out", str(server_cert), "-days", "3650", "-extfile", str(ext_file),
            ],
            check=True, capture_output=True,
        )

    image = os.environ.get("FAMILY_LIBRARIAN_IMAGE", "family-librarian-lab:dev")
    base_bundle = subprocess.run(
        ["docker", "run", "--rm", "--entrypoint", "cat", image, "/etc/ssl/certs/ca-certificates.crt"],
        check=True, capture_output=True, text=True,
    ).stdout
    SMTP_CA_BUNDLE_PATH.write_text(base_bundle + "\n" + ca_cert.read_text())

    return {
        "SSL_CERT_FILE": "/etc/ssl/lab-smtp-ca-bundle.pem",
        "FAMILY_LIBRARIAN_SMTP_TLS_DIR": str(SMTP_TLS_DIR),
    }


#: Built-in providers that call a live third-party service and are on by
#: default. No case here exercises them, and FL's fulfillment-options endpoint
#: queries every enabled provider in turn, so a slow public API turns into a
#: 30-second client socket timeout in an unrelated case (CWA-L-11/CWA-L-12,
#: 2026-09-30: librivox.org took 10-15 s per call from the lab host, and the
#: same call passed in CWA-L-07). A scenario starts with these off so its result
#: depends only on services the lab itself runs. A suite that needs one must
#: enable it after setup, and should point it at a fixture rather than the
#: public service.
_LIVE_PROVIDERS_OFF_BY_DEFAULT = ("librivox",)

#: A scenario's containers and volumes are thrown away, so waiting Docker's
#: default 10 s for each container to exit on SIGTERM buys nothing. Logs and
#: the API trace are captured before teardown. Measured on 2026-09-30: cases
#: with almost no work (CWA-L-08/09/10) spent ~10 s of a ~34 s run tearing down.
_SCENARIO_STOP_TIMEOUT = ("--timeout", "2")

# The automated lab owns these choices; manual lab.env settings must not
# introduce live services, real devices, or a different inbound chat path.
# A suite can still opt into its own controlled fixture through extra_env.
_AUTOMATED_RUN_ENVIRONMENT = {
    "FAMILY_LIBRARIAN_DEMO_PROVIDER_ENABLED": "true",
    "FAMILY_LIBRARIAN_LOCAL_AUTH_ENABLED": "true",
    "FAMILY_LIBRARIAN_OPENLIBRARY_ENABLED": "false",
    "FAMILY_LIBRARIAN_GOOGLE_BOOKS_ENABLED": "false",
    "FAMILY_LIBRARIAN_GOOGLE_BOOKS_API_KEY": "",
    "FAMILY_LIBRARIAN_HARDCOVER_ENABLED": "false",
    "FAMILY_LIBRARIAN_GUTENBERG_PROVIDER_ENABLED": "false",
    "FAMILY_LIBRARIAN_LIBRIVOX_PROVIDER_ENABLED": "false",
    "FAMILY_LIBRARIAN_CONVERSATION_ENABLED": "false",
    "FAMILY_LIBRARIAN_CONVERSATION_WEB_ENABLED": "false",
    "FAMILY_LIBRARIAN_CONVERSATION_MATRIX_ENABLED": "false",
    "FAMILY_LIBRARIAN_MODEL_CAPTURE_REJECTED_REPLIES": "false",
    "FAMILY_LIBRARIAN_PUBLIC_ORIGIN": "",
    "FAMILY_LIBRARIAN_CWA_SMTP_HOST": "",
    "FAMILY_LIBRARIAN_READER1_KINDLE_EMAIL": "",
    "FAMILY_LIBRARIAN_READER2_KINDLE_EMAIL": "",
    "FAMILY_LIBRARIAN_INVITATIONS_LIFETIME_DAYS": "7",
    "FAMILY_LIBRARIAN_INVITATIONS_REDEMPTION_ATTEMPTS_PER_MINUTE": "10",
    clients.EXTERNAL_PROVIDER_QUESTION_FIXTURES_ENV: "0",
}

_REQUIRED_DEMO_SLUGS = (
    "the-hobbit", "project-hail-mary", "a-wrinkle-in-time",
    "pride-and-prejudice", "the-time-machine", "debt-of-honor", "jack-ryan-omnibus",
    question_cases.CINDER_GATE, question_cases.ASHEN_CROWN, question_cases.EMBER_ROAD,
    question_cases.WINDFALL_HOLLOW, question_cases.HOLLOWMERE, question_cases.SALTMARSH_LIGHT,
)


def _verify_catalog_prerequisites(api: FamilyLibrarianApi) -> dict[str, object]:
    providers = {p["providerId"]: p for p in api.metadata_providers()}
    required = {"demo", "openlibrary", "googlebooks", "hardcover", "gutendex", "librivox"}
    missing = sorted(required - providers.keys())
    if missing:
        raise AssertionError(f"Required built-in providers are missing: {', '.join(missing)}.")
    demo = providers["demo"]
    if demo.get("isEnabled") is not True or demo.get("isMisconfigured") is not False:
        raise AssertionError("The demo catalog is disabled or misconfigured; check the automated run environment.")
    live = sorted(p for p, status in providers.items() if p != "demo" and status.get("isEnabled") is True)
    if live:
        raise AssertionError(f"Unexpected live providers enabled at test startup: {', '.join(live)}.")
    formats = api.request_formats()
    for media_type in ("ebook", "audiobook"):
        status = formats.get(media_type)
        # This base preflight has no destinations yet. Disabled is correct;
        # actual readiness is checked after each scenario wires its destinations.
        if (not isinstance(status, dict)
                or not isinstance(status.get("isEnabled"), bool)
                or not isinstance(status.get("isReady"), bool)):
            raise AssertionError(f"The {media_type} request-format readiness response is missing or invalid.")
    for slug in _REQUIRED_DEMO_SLUGS:
        api.resolve_demo_work(slug)
    return {"enabled_providers": ["demo"], "demo_slugs": list(_REQUIRED_DEMO_SLUGS)}


def _verify_destination_readiness(api: FamilyLibrarianApi, profiles: Sequence[str]) -> None:
    expected = []
    if any(p in _CWA_SCENARIO_PROFILES for p in profiles):
        expected.append("ebook")
    if clients.ABS_PROFILE in profiles:
        expected.append("audiobook")
    if not expected:
        return
    formats = api.request_formats()
    for media_type in expected:
        status = formats.get(media_type)
        if not isinstance(status, dict) or status.get("isReady") is not True:
            reason = status.get("reason") if isinstance(status, dict) else "missing readiness response"
            raise AssertionError(f"Scenario {media_type} destination is not ready after setup: {reason}.")


def _disable_live_providers(api: FamilyLibrarianApi) -> None:
    for provider_id in _LIVE_PROVIDERS_OFF_BY_DEFAULT:
        response = api.set_provider_enabled(provider_id, False)
        if response.status != 200:
            # Loud on purpose: if this stops working the lab silently goes
            # back to depending on a public service, which is the flake.
            raise AssertionError(
                f"Could not disable the live provider {provider_id!r} for a hermetic scenario: {response!r}"
            )


class _BaseScenario:
    """One fresh, disposable Compose project backing one suite case.

    `profiles` are the extra destination profiles (cwa-local, abs) this
    scenario needs beyond `base` -- teardown always requests ALL_PROFILES
    regardless, so a scenario that did bring up an extra destination never
    leaves it as an undiscovered, profile-filtered-out orphan (the same class
    of bug already found and fixed once this session in `clients down`).
    """

    def __init__(
        self,
        values: dict[str, str],
        test_id: str,
        *,
        keep: bool,
        profiles: Sequence[str] = (),
        extra_env: dict[str, str] | None = None,
        seed_readers: bool = False,
        shared_database_env: dict[str, str] | None = None,
        shared_cwa_env: dict[str, str] | None = None,
    ) -> None:
        # A per-instance merge, not a mutation of the shared `values` dict
        # every scenario is constructed from. A suite's own @SUITE.setup
        # assembles this (see ensure_shared_clamav() for the
        # FAMILY_LIBRARIAN_CLAMAV_HOST/_PORT case, ensure_gutenberg_fixture_tls()
        # for the SSL_CERT_FILE case) so every case it builds for the rest of
        # the suite picks up whatever that suite needs beyond the defaults.
        self._values = {**values, **(extra_env or {})}
        self._test_id = test_id
        self._keep = keep
        self._profiles = (PROFILE, *profiles)
        # Opt-in only (default False, unlike manual `up`'s default-True): see
        # _wire_destinations()'s docstring for why an automated scenario must
        # ask for the two seeded Kindle readers explicitly rather than
        # getting them for free just because `cwa-local` is in profiles.
        self._seed_readers = seed_readers
        suffix = datetime.now(UTC).strftime("%Y%m%d%H%M%S%f")
        self.project_name = f"family-librarian-lab-{test_id.lower()}-{suffix}"
        # None: this scenario brings up its own postgres + migrate.
        self._database: str | None = None
        if shared_database_env:
            self._database = _scenario_database_name(self.project_name)
            self._values = {**self._values, **shared_database_env, "FAMILY_LIBRARIAN_DB_NAME": self._database}
        # The lab's own values, before any scenario override: what commands
        # against the shared CWA project need.
        self._lab_values = {**values, **(extra_env or {})}
        self._shared_cwa = bool(shared_cwa_env) and any(p in _CWA_SCENARIO_PROFILES for p in profiles)
        if self._shared_cwa:
            self._values = {**self._values, **(shared_cwa_env or {})}
        self._started_at = datetime.now(UTC)
        self.api: FamilyLibrarianApi | None = None
        self.readiness_passed = False
        self.cwa_client: clients.CwaClient | None = None
        self.abs_client: clients.AbsClient | None = None
        self.smtp_client: clients.MailpitClient | None = None
        self.cwa_sftp_wiring: dict[str, object] | None = None
        self.cwa_mailpit_client: clients.MailpitClient | None = None
        self.cwa_relay_is_real = False
        self.cwa_relay_from_address: str | None = None
        self.cwa_reader1: FamilyLibrarianApi | None = None
        self.cwa_reader2: FamilyLibrarianApi | None = None
        self.matrix_household: clients.MatrixTestClient | None = None
        self.matrix_bot_user_id: str | None = None
        self.matrix_reader: FamilyLibrarianApi | None = None
        self._result_directory: Path | None = None

    def external_provider_control(self) -> clients.SampleProviderControl:
        """Control client for this scenario's own sample-provider fixture (needs the external-provider profile and
        the question-fixtures switch in the suite's extra_env)."""
        return clients.SampleProviderControl(
            _client_host_base(
                self._values, clients.EXTERNAL_PROVIDER_DEFAULT_HOST_PORT, "FAMILY_LIBRARIAN_EXTERNAL_PROVIDER_HOST_PORT"
            )
        )

    def search_review_control(self) -> clients.SearchReviewControl:
        return clients.SearchReviewControl(_client_host_base(
            self._values, clients.SEARCH_REVIEW_DEFAULT_HOST_PORT, "FAMILY_LIBRARIAN_SEARCH_REVIEW_HOST_PORT"
        ))

    def supervised_provider_control(self) -> clients.SupervisedProviderControl:
        return clients.SupervisedProviderControl(
            _client_host_base(
                self._values, clients.SUPERVISED_PROVIDER_DEFAULT_HOST_PORT, "FAMILY_LIBRARIAN_SUPERVISED_PROVIDER_HOST_PORT"
            ),
            self._values.get(clients.SUPERVISED_PROVIDER_API_KEY_ENV) or "flp-test-provider-key-0123456789",
        )

    def __enter__(self) -> "_BaseScenario":
        # A plain-text, unconditionally-printed marker: every case's own
        # `docker compose up`/`down` output streams live regardless of
        # dashboard mode (see _compose()'s own comment on
        # stream_subprocess_to_dashboard()), which turns a multi-suite run
        # into an unbroken firehose of "Container X Creating/Starting/
        # Healthy" lines with no clean boundary between cases -- the only
        # prior per-case marker was the `+ docker compose --project-name
        # ...` echo line itself, which requires parsing the project name to
        # find the case id. `grep -n "^==== "` now gives a clean index of
        # every case's start line; each one's own [PASS]/[FAIL]/[SKIP]
        # summary line (printed later, from ctx.ok/fail/skip) is already an
        # adequate end marker, so this doesn't duplicate one.
        start_marker = f"==== {self._test_id} starting ({self.project_name}) ===="
        dashboard = lab_common.active_dashboard()
        if dashboard is not None:
            dashboard.print(start_marker)
        else:
            print(start_marker, flush=True)
        # Python never calls __exit__ if __enter__ itself raises -- there is
        # no context to exit yet. Before this try/except, a readiness or
        # wiring failure here left this scenario's containers running
        # forever: found for real when a shared-ClamAV connectivity problem
        # made readiness fail, and the leaked `cwa` container then held the
        # one fixed host port every later case's `up` also needs, failing
        # the entire rest of the run with an unrelated-looking port-conflict
        # error. This mirrors __exit__'s own teardown so either path leaves
        # nothing behind, `--keep` still honored.
        try:
            _run_or_exit(
                self._values, self.project_name, "down", "--volumes", "--remove-orphans", *_SCENARIO_STOP_TIMEOUT, profiles=ALL_PROFILES
            )
            if self._database is not None:
                create_scenario_database(self._values, self._database)
            if self._shared_cwa:
                reset_shared_cwa(self._lab_values)
            _run_or_exit(self._values, self.project_name, "up", "--wait", "--remove-orphans", profiles=self._profiles)
            checks, self.readiness_passed = _readiness(self._values, self.project_name)
            outcome = "pass" if self.readiness_passed else "fail"
            self._result_directory = _capture_result(self._values, self.project_name, checks, outcome).parent
            if not self.readiness_passed:
                raise AssertionError("Base profile failed readiness checks.")
            api = FamilyLibrarianApi(_host_base(self._values))
            api.authenticate(
                self._values["FAMILY_LIBRARIAN_ADMIN_EMAIL"],
                self._values["FAMILY_LIBRARIAN_ADMIN_PASSWORD"],
            )
            self.api = api
            _disable_live_providers(api)
            wiring = _wire_destinations(
                self._values, self.project_name, self._profiles, api, seed_readers=self._seed_readers
            )
            self.cwa_client = wiring.cwa_client
            self.abs_client = wiring.abs_client
            self.smtp_client = wiring.smtp_client
            self.cwa_sftp_wiring = wiring.sftp_wiring
            self.cwa_mailpit_client = wiring.cwa_mailpit_client
            self.cwa_relay_is_real = wiring.cwa_relay_is_real
            self.cwa_relay_from_address = wiring.cwa_relay_from_address
            self.cwa_reader1 = wiring.cwa_reader1
            self.cwa_reader2 = wiring.cwa_reader2
            self.matrix_household = wiring.matrix_household
            self.matrix_bot_user_id = wiring.matrix_bot_user_id
            self.matrix_reader = wiring.matrix_reader
            _verify_destination_readiness(api, self._profiles)
        except BaseException:
            if not self._keep:
                result = _compose(
                    self._values, self.project_name, "down", "--volumes", "--remove-orphans", *_SCENARIO_STOP_TIMEOUT,
                    profiles=ALL_PROFILES, capture=True,
                )
                if result.returncode:
                    print(_redact(result.stderr, self._values), file=sys.stderr, end="")
                self._drop_database()
            raise
        return self

    def _drop_database(self) -> None:
        # After the project is down, so FL holds no connections to it.
        if self._database is not None:
            drop_scenario_database(self._values, self._database)

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> bool:
        if self._result_directory is not None and self.api is not None:
            trace_path = self._result_directory / "api-trace.json"
            trace_path.write_text(json.dumps(self.api.trace, indent=2) + "\n", encoding="utf-8")
            # Readiness logs predate the scenario's actual actions. Refresh
            # them before teardown so failures retain acquisition/scan evidence.
            logs = _compose(self._values, self.project_name, "logs", "--no-color",
                            "--since", self._started_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
                            profiles=ALL_PROFILES, capture=True)
            text = logs.stdout + logs.stderr
            if self._shared_cwa:
                # CWA lives in the shared project; keep this case's slice of
                # its log with the case, where failures are investigated.
                shared = _compose(
                    _shared_cwa_project_values(self._lab_values), SHARED_CWA_PROJECT, "logs", "--no-color",
                    "--since", self._started_at.strftime("%Y-%m-%dT%H:%M:%SZ"), *SHARED_CWA_SERVICES,
                    profiles=(clients.CWA_PROFILE,), capture=True,
                )
                text += "\n# ---- shared CWA project, this case only ----\n" + shared.stdout + shared.stderr
            (self._result_directory / "compose-logs.txt").write_text(_redact(text, self._values), encoding="utf-8")
        if not self._keep:
            result = _compose(
                self._values, self.project_name, "down", "--volumes", "--remove-orphans", *_SCENARIO_STOP_TIMEOUT,
                profiles=ALL_PROFILES, capture=True,
            )
            if result.returncode:
                raise RuntimeError(f"Could not retire scenario {self.project_name}: " + _redact(result.stderr, self._values))
            self._drop_database()
        return False

    @property
    def cwa_internal_url(self) -> str:
        """What a case must give FL as the CWA/OPDS address (see cwa_internal_url())."""
        return cwa_internal_url(self._values)

    def _target(self, service_name: str) -> tuple[dict[str, str], str, tuple[str, ...]]:
        """(values, project, profiles) for Compose commands aimed at a service:
        the shared CWA project for CWA and its relay when this scenario uses
        the shared CWA, otherwise this scenario's own project."""
        if self._shared_cwa and service_name in SHARED_CWA_SERVICES:
            return _shared_cwa_project_values(self._lab_values), SHARED_CWA_PROJECT, (clients.CWA_PROFILE,)
        return self._values, self.project_name, self._profiles

    def stop_service(self, service_name: str) -> None:
        """Stop one service in this scenario's isolated Compose project.

        Fault scenarios deliberately use Compose lifecycle operations rather
        than mocks, so the same helper works for ClamAV, Family Librarian,
        CWA, Audiobookshelf, and either SFTP sidecar. CWA is the run's shared
        instance when enabled; the next case's reset starts it again if a case
        leaves it stopped.
        """
        values, project, profiles = self._target(service_name)
        _run_or_exit(values, project, "stop", service_name, profiles=profiles)

    def kill_service(self, service_name: str) -> None:
        """Abruptly terminate one disposable scenario service.

        Unlike ``stop_service``, Compose does not give the process a graceful
        shutdown window. Fault tests use this only when they need a genuine
        in-flight transport disconnect.
        """
        values, project, profiles = self._target(service_name)
        _run_or_exit(values, project, "kill", service_name, profiles=profiles)

    def start_service(self, service_name: str) -> None:
        values, project, profiles = self._target(service_name)
        _run_or_exit(values, project, "up", "--wait", service_name, profiles=profiles)
        _wait_for_service(values, project, service_name)

    def restart_service(self, service_name: str) -> None:
        self.stop_service(service_name)
        self.start_service(service_name)

    def run_backup_script(self, script_name: str, *arguments: str) -> str:
        """Run one of the product's own scripts/backups/*.sh scripts,
        completely unmodified, against this scenario's real Compose project,
        and return its captured stdout.

        Those scripts only accept --compose-file, never a project-name flag
        -- targeting this scenario's own dynamically-named project (rather
        than whatever `docker compose` would resolve by default) has to go
        through the same environment-variable mechanism `docker compose`
        itself supports without -p: COMPOSE_PROJECT_NAME. compose.base.yaml
        also profile-gates every base-profile service (`profiles: [base]`),
        unlike the product's own unrestricted compose.yaml, so the scripts'
        unmodified `docker compose ... exec postgres ...` calls need
        COMPOSE_PROFILES set too, or they can't see a service that is, in
        fact, already running.
        """
        source_dir = Path(self._values["FAMILY_LIBRARIAN_SOURCE_DIR"])
        script_path = source_dir / "scripts" / "backups" / script_name
        environment = os.environ.copy()
        environment.update(self._values)
        environment["COMPOSE_PROJECT_NAME"] = self.project_name
        environment["COMPOSE_PROFILES"] = ",".join(self._profiles)
        command = [str(script_path)]
        # verify-backup.sh never touches Docker at all (pure filesystem/
        # checksum verification) and, unlike the other two, does not accept
        # --compose-file -- passing it anyway hits that script's own
        # unrecognized-flag branch before it ever reaches --backup.
        if script_name != "verify-backup.sh":
            command += ["--compose-file", str(COMPOSE_FILE)]
        command += list(arguments)
        result = subprocess.run(
            command,
            env=environment,
            text=True,
            capture_output=True,
            check=False,
        )
        if result.returncode:
            raise AssertionError(
                f"{script_name} failed (exit {result.returncode}): {_redact(result.stderr, self._values).strip()}"
            )
        return result.stdout

    def _cwa_exec(self, *arguments: str) -> tuple[list[str], dict[str, str]]:
        """`docker compose exec -T cwa ...` aimed at wherever this scenario's
        CWA runs (its own project, or the run's shared one), with the
        environment to run it in."""
        values, project, profiles = self._target(clients.CWA_SERVICE)
        command = [
            "docker", "compose", "--env-file", str(LAB_ENV_FILE), "--project-name", project,
            "--file", str(COMPOSE_FILE),
        ]
        for profile in profiles:
            command += ["--profile", profile]
        command += ["exec", "-T", clients.CWA_SERVICE, *arguments]
        environment = os.environ.copy()
        environment.update(values)
        return command, environment

    def observe_cwa_ingest(self) -> _CwaIngestObserver:
        """Poll CWA's read-only view of the shared ingest volume.

        This deliberately observes only filenames and byte lengths.  CWA's
        OPDS catalog remains the proof of a successful import.
        """
        command, environment = self._cwa_exec(
            "sh",
            "-c",
            """
(read -r _; exit 0) &
stopper=$!
printf '%s\\n' '__observer_ready__'
while kill -0 "$stopper" 2>/dev/null; do
  for path in /cwa-book-ingest/.*.uploading /cwa-book-ingest/*.epub; do
    [ -f \"$path\" ] || continue
    printf '%s\\t%s\\n' \"${path##*/}\" \"$(wc -c < \"$path\")\"
  done
  sleep 0.01
done
""",
        )
        observer = _CwaIngestObserver(
            subprocess.Popen(
                command,
                env=environment,
                text=True,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        )
        observer.wait_until_ready()
        return observer

    def seed_cwa_ingest(self, content: bytes, filename: str) -> None:
        """Place a fixture through CWA's own watched ingest path.

        This is deliberately an exec into CWA's ingest mount, never a write to
        its Calibre library or metadata database. CWA's watcher must still
        import it and expose it through OPDS before a scenario can pass.
        """
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*\.epub", filename):
            raise ValueError("CWA seed filenames must be a simple .epub basename.")
        command, environment = self._cwa_exec("sh", "-c", f"base64 -d > /cwa-book-ingest/{filename}")
        result = subprocess.run(
            command,
            env=environment,
            input=base64.b64encode(content).decode("ascii"),
            text=True,
            capture_output=True,
            check=False,
        )
        if result.returncode:
            raise AssertionError(f"CWA ingest seed failed: {_redact(result.stderr, self._values).strip()}")

    def set_cwa_ingest_writable(self, writable: bool) -> None:
        """Make CWA's shared ingest directory refuse (or accept again) writes from Family Librarian.

        Done as root inside CWA on the shared mount, because the lab user cannot chown or chmod a directory owned
        by the uid FL writes as. This is the "unwritable ingest directory" fault the design doc names for
        destination-unavailable cases; stopping CWA does not make a shared-folder write fail."""
        command, environment = self._cwa_exec("sh", "-c", f"chmod {'775' if writable else '555'} /cwa-book-ingest")
        result = subprocess.run(command, env=environment, text=True, capture_output=True, check=False)
        if result.returncode:
            raise AssertionError(f"Could not change the CWA ingest permissions: {_redact(result.stderr, self._values).strip()}")

    def cwa_ingest_filenames(self) -> list[str]:
        """Read only the CWA-facing shared ingest mount for fault diagnostics.
        Catalog visibility remains the success assertion for every CWA test."""
        command, environment = self._cwa_exec(
            "sh", "-c",
            "for path in /cwa-book-ingest/.*.uploading /cwa-book-ingest/*.epub; do [ -f \"$path\" ] && basename \"$path\"; done; exit 0",
        )
        result = subprocess.run(command, env=environment, text=True, capture_output=True, check=False)
        if result.returncode:
            raise AssertionError(f"Could not inspect CWA ingest files: {_redact(result.stderr, self._values).strip()}")
        return [line for line in result.stdout.splitlines() if line]

    def wait_for_cwa_ingest_uploading(self, timeout_seconds: float) -> bool:
        """Poll CWA's mount until the remote SFTP temporary file is visible.

        This is deliberately a sequence of short, independent Compose execs
        rather than a long-lived observer: Docker Desktop may detach stdin
        from a `compose exec -T` child, which makes an stdin-controlled watcher
        unsuitable for synchronizing a destructive transport fault.
        """
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            if any(name.startswith(".") and name.endswith(".uploading") for name in self.cwa_ingest_filenames()):
                return True
            time.sleep(0.1)
        return False

    def regenerate_sftp_host_keys(self, service_name: str) -> None:
        """Rotate a disposable atmoz/sftp sidecar's server host keys.

        The service uses its real entrypoint to generate the replacement keys
        on restart; only this throwaway scenario container is altered.
        """
        _run_or_exit(
            self._values,
            self.project_name,
            "exec",
            "-T",
            service_name,
            "sh",
            "-c",
            # atmoz/sftp's entrypoint generates RSA and ed25519 keys, but
            # OpenSSH's default config may still list ECDSA as well. Recreate
            # the complete host-key set before restart so the deliberate
            # rotation does not turn into a sidecar bootstrap failure.
            "rm -f /etc/ssh/ssh_host_* && ssh-keygen -A",
            profiles=self._profiles,
        )
        self.restart_service(service_name)

    def reauthenticate(self) -> None:
        """Refresh the browser-session client after a host restart."""
        if self.api is None:
            raise AssertionError("Scenario API client was not initialized.")
        self.api.authenticate(
            self._values["FAMILY_LIBRARIAN_ADMIN_EMAIL"],
            self._values["FAMILY_LIBRARIAN_ADMIN_PASSWORD"],
        )

    def stop_clamav(self) -> None:
        """Stop the suite's one shared ClamAV container.

        Not `stop_service("clamav")`: this scenario's own project has no
        clamav service of its own anymore (see `ensure_shared_clamav()`) --
        it lives in `SHARED_CLAMAV_PROJECT` instead. Stopping it affects
        every other case in the suite for as long as it stays down, which is
        only safe because `start_clamav()` always runs before this case ends
        -- `SEC-03` is the only caller, and its own contract already requires
        that (see its "allows_retry" name).
        """
        _run_or_exit(self._values, SHARED_CLAMAV_PROJECT, "stop", "clamav", profiles=(SHARED_CLAMAV_PROFILE,))

    def start_clamav(self) -> None:
        _run_or_exit(self._values, SHARED_CLAMAV_PROJECT, "up", "--wait", "clamav", profiles=(SHARED_CLAMAV_PROFILE,))
        _wait_for_service(self._values, SHARED_CLAMAV_PROJECT, "clamav")


def _scenario_group_type() -> type[ScenarioGroup]:
    try:
        from agent.scenario_groups import ScenarioGroup
    except ImportError as error:
        raise SystemExit(
            "The selected suites require se-lab's agent.scenario_groups.ScenarioGroup. "
            "Run git submodule update --init --recursive. If this persists, update the lab's se-lab pin "
            f"to a revision containing ScenarioGroup. Import error: {error}"
        ) from error
    return ScenarioGroup


class _BaseScenarioFactory:
    """Builds each case's isolated scenario using whichever compose
    profile(s) are currently active -- see `_scoped_for_run()`, which sets
    `active_profiles` to the right value for whatever suite is executing
    right now before each of its setup/case/teardown calls runs.

    This indirection (rather than keying a lookup table by test_id) is what
    lets `handle_run()` pass an entire mixed selection -- suites needing
    different real destinations -- to a single `run_suites()` call, so
    se-lab's dashboard/summary can track progress across the whole selection
    in one continuous run (see m3undle_lab's 22-suite run) instead of
    family-librarian-lab splitting it into several separate `run_suites()`
    calls (and several separate dashboards) just because some suites need
    `cwa-local`/`abs`/etc. and others don't. A plain test_id-keyed table
    can't do this safely: test_id isn't unique across suites (CWA-S-02
    exists in both the cwa-sftp-key and cwa-sftp-password suites, each
    needing a different profile), so two suites in the same selection can
    legitimately want the same test_id to mean different profiles.
    """

    def __init__(self, values: dict[str, str], *, keep: bool) -> None:
        self._values = {**values, **_AUTOMATED_RUN_ENVIRONMENT}
        self._keep = keep
        self.active_profiles: tuple[str, ...] = ()
        # Set by a suite's own @SUITE.setup (ensure_shared_clamav(),
        # ensure_gutenberg_fixture_tls(), or both merged together) before any
        # of its cases run, cleared by @SUITE.teardown -- see
        # _BaseScenario.__init__'s docstring. Suite-scoped, not per-case:
        # cases run one at a time (same invariant _scoped_for_run's
        # active_profiles wrapping already depends on), so a suite's setup
        # and teardown bracketing every one of its cases is enough; no
        # per-case save/restore wrapping needed the way active_profiles has.
        self.extra_env: dict[str, str] = {}
        # Same suite-scoped set/clear convention as extra_env above: a
        # suite's own @SUITE.setup turns this on when its cases need the two
        # seeded Kindle-testing readers (currently only test_cwa_local.py's
        # KIN-01/KIN-02); every other suite keeps the default False.
        self.seed_readers: bool = False
        # Set once by handle_run from ensure_shared_postgres(); None means
        # every scenario starts its own postgres + migrate (the old behavior).
        self.shared_database_env: dict[str, str] | None = None
        # Suite-scoped opt-out, same set/clear convention as seed_readers: a
        # suite that needs its own database server (backup/restore runs
        # pg_dump/pg_restore inside the scenario's `postgres`) sets this.
        self.local_database: bool = False
        # Set once by handle_run from ensure_shared_cwa(); None means every
        # CWA scenario starts its own CWA (FAMILY_LIBRARIAN_SHARED_CWA=false).
        self.shared_cwa_env: dict[str, str] | None = None
        # Run-owned, independent of a suite replacing extra_env with TLS or
        # question fixtures. Every scenario needs the scanner for readiness.
        self.shared_scanner_env: dict[str, str] = {}
        self.active_group: str | None = None
        self.scenario_groups: dict[str, ScenarioGroup] = {}
        self.group_profiles: tuple[str, ...] | None = None
        self._warm_signature: tuple | None = None
        self.cold_cases = 0

    def __call__(self, test_id: str, *, catcher_relay: bool = False) -> _BaseScenario:
        if self.active_group in scenario_reuse.WARM_GROUPS:
            group_type = _scenario_group_type()
            name = "scripted-policy"
            signature = (self.extra_env, self.seed_readers, self.local_database, catcher_relay)
            if name in self.scenario_groups and self.scenario_groups[name].environment is not None:
                if signature != self._warm_signature:
                    raise AssertionError("Incompatible startup settings need a separate verified reuse contract.")
            else:
                self._warm_signature = (self.extra_env.copy(), self.seed_readers, self.local_database, catcher_relay)
            if name not in self.scenario_groups:
                self.scenario_groups[name] = group_type(
                    lambda case: self._new_scenario(case, catcher_relay=catcher_relay, profiles=self.group_profiles),
                    scenario_reuse.begin_case, scenario_reuse.finish_case,
                )
            return self.scenario_groups[name].case(test_id)
        self.cold_cases += 1
        return self._new_scenario(test_id, catcher_relay=catcher_relay)

    def _new_scenario(self, test_id: str, *, catcher_relay: bool = False,
                      profiles: tuple[str, ...] | None = None) -> _BaseScenario:
        """`catcher_relay` wires CWA to the lab catcher from the start, ignoring any real relay in lab.env, so the
        real relay's settings are never applied to this scenario."""
        return _BaseScenario(
            _without_real_cwa_relay(self._values) if catcher_relay else self._values,
            test_id,
            keep=self._keep,
            profiles=self.active_profiles if profiles is None else profiles,
            extra_env={**self.shared_scanner_env, **self.extra_env},
            seed_readers=self.seed_readers,
            shared_database_env=None if self.local_database else self.shared_database_env,
            shared_cwa_env=self.shared_cwa_env,
        )

    def close_group(self, name: str) -> None:
        if name in self.scenario_groups:
            self.scenario_groups[name].close()

    def close_groups(self) -> None:
        for group in self.scenario_groups.values():
            group.close()

    def lifecycle_report(self) -> dict:
        groups = {name: group.report() for name, group in self.scenario_groups.items()}
        return {"fresh_cases": self.cold_cases, "groups": groups,
                "scenario_starts": self.cold_cases + sum(group.starts for group in self.scenario_groups.values()),
                "reused_cases": sum(group.reuses for group in self.scenario_groups.values())}


def _without_real_cwa_relay(values: dict[str, str]) -> dict[str, str]:
    return {key: value for key, value in values.items() if not key.startswith("FAMILY_LIBRARIAN_CWA_SMTP_")}


def _run_prerequisites(factory: _BaseScenarioFactory, run_directory: Path) -> bool:
    """Check FL's shared boot/auth/scanner/catalog contract in a disposable database before any suite case."""
    scenario = _BaseScenario(
        factory._values, "RUN-PREFLIGHT", keep=False,
        extra_env=factory.shared_scanner_env, shared_database_env=factory.shared_database_env,
    )
    evidence: dict[str, object] = {"compose_project": scenario.project_name}
    try:
        with scenario:
            evidence.update(_verify_catalog_prerequisites(scenario.api))
    except (Exception, SystemExit) as error:
        evidence.update(outcome="fail", error=_redact(str(error), factory._values))
    else:
        evidence["outcome"] = "pass"
    evidence["artifacts_dir"] = str(scenario._result_directory) if scenario._result_directory else None
    path = run_directory / "results-run-prerequisites.json"
    path.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
    print(f"Run prerequisites {evidence['outcome']}: {path}", flush=True)
    if evidence["outcome"] != "pass":
        print(f"Stopping before suite cases: {evidence['error']}", file=sys.stderr, flush=True)
        return False
    return True


def _scoped_for_run(suites: Sequence[Suite], factory: _BaseScenarioFactory) -> list[Suite]:
    """Returns `suites` with every setup/case/teardown function wrapped so
    `factory.active_profiles` is set to that specific suite's own required
    profile(s) (`_profiles_for()`) for the duration of the call, then
    restored -- see `_BaseScenarioFactory` for why this, not a test_id-keyed
    table, is what safely lets suites needing different destinations share
    one `run_suites()` call. Cases run one at a time (`run_suite()` is a
    plain for-loop, no concurrency), so a single shared mutable attribute on
    the factory is safe."""

    factory.group_profiles = tuple(sorted({profile for target in suites if target.name in scenario_reuse.WARM_GROUPS
                                          for profile in _profiles_for(target)}))

    def _empty_setup() -> None:
        pass

    def _bind(func: CaseFunc, profiles: tuple[str, ...], name: str, *, reset: bool = False,
              teardown: bool = False, close_after: bool = False) -> CaseFunc:
        @functools.wraps(func)
        def wrapped(*args: object, **kwargs: object) -> object:
            previous = factory.active_profiles
            previous_group = factory.active_group
            factory.active_profiles = profiles
            factory.active_group = name
            try:
                if reset:
                    if name not in scenario_reuse.WARM_GROUPS:
                        factory.close_groups()
                    factory.extra_env = {}
                    factory.seed_readers = False
                    factory.local_database = False
                return func(*args, **kwargs)
            finally:
                try:
                    if teardown and close_after:
                        factory.close_groups()
                finally:
                    factory.active_profiles = previous
                    factory.active_group = previous_group

        return wrapped

    scoped: list[Suite] = []
    for index, target in enumerate(suites):
        profiles = _profiles_for(target)
        close_after = index + 1 == len(suites) or suites[index + 1].name not in scenario_reuse.WARM_GROUPS
        scoped.append(
            replace(
                target,
                cases=[replace(case, func=_bind(case.func, profiles, target.name)) for case in target.cases],
                setup_fn=_bind(target.setup_fn or _empty_setup, profiles, target.name, reset=True),
                teardown_fn=_bind(target.teardown_fn or _empty_setup, profiles, target.name,
                                 teardown=True, close_after=close_after),
            )
        )
    return scoped


@registry.command("build", help="Check out and build Family Librarian's base-profile image", configure=_configure_checkout_target)
def handle_build(args: argparse.Namespace, config: object) -> int:
    _checkout_source(args.target)
    values = _load_lab_env()
    project_name = lab_common.project_name()
    _run_or_exit(values, project_name, "build", "family-librarian", "migrate")
    return 0


# Family Librarian's AI roles (its ModelRole names), in the order its admin page lists them.
FL_MODEL_ROLES = (
    "IntentInterpretation",
    "ConversationResponse",
    "CandidateAmbiguityAssessment",
    "ArtifactValidationAssessment",
    "VisionCoverIdentification",
    "SearchGuidance",
    "CandidateTriage",
    "ArtifactValidationDecision",
)
# A configured lab exercises every text feature. Vision needs a separately chosen compatible model.
DEFAULT_LAB_AI_ROLES = tuple(role for role in FL_MODEL_ROLES if role != "VisionCoverIdentification")
LAB_AI_REASONING_MODES = ("Inherit", "Disabled", "Low")


@dataclass(slots=True, frozen=True)
class LabAiSettings:
    endpoint_url: str
    api_key: str | None
    roles: tuple[dict[str, object], ...]
    allow_model_hold_release: bool = False

    @property
    def enabled_roles(self) -> list[str]:
        return [str(role["role"]) for role in self.roles if role["isEnabled"]]


def _canonical_role(name: str) -> str:
    for role in FL_MODEL_ROLES:
        if role.lower() == name.strip().lower():
            return role
    raise SystemExit(f"Unknown Family Librarian AI role {name.strip()!r} in lab.env; expected one of {', '.join(FL_MODEL_ROLES)}.")


def lab_ai_settings(values: dict[str, str]) -> LabAiSettings | None:
    """Family Librarian's AI settings as lab.env describes them, or None when lab.env does not set them.

    lab.env is the source of truth whenever FAMILY_LIBRARIAN_LAB_AI_ENDPOINT_URL is set: every role is sent, the
    ones not listed as disabled, so a fresh database (clean-books) comes back with the same AI as before."""
    endpoint_url = values.get("FAMILY_LIBRARIAN_LAB_AI_ENDPOINT_URL", "").strip()
    if not endpoint_url:
        return None
    model = values.get("FAMILY_LIBRARIAN_LAB_AI_MODEL", "").strip()
    if not model:
        raise SystemExit("FAMILY_LIBRARIAN_LAB_AI_ENDPOINT_URL is set, so lab.env must also set FAMILY_LIBRARIAN_LAB_AI_MODEL.")
    reasoning_text = values.get("FAMILY_LIBRARIAN_LAB_AI_REASONING", "").strip() or "Disabled"
    reasoning = next((mode for mode in LAB_AI_REASONING_MODES if mode.lower() == reasoning_text.lower()), None)
    if reasoning is None:
        raise SystemExit(f"FAMILY_LIBRARIAN_LAB_AI_REASONING must be one of {', '.join(LAB_AI_REASONING_MODES)}.")
    roles_text = values.get("FAMILY_LIBRARIAN_LAB_AI_ROLES", "").strip()
    enabled = (
        {_canonical_role(name) for name in roles_text.split(",") if name.strip()}
        if roles_text
        else set(DEFAULT_LAB_AI_ROLES)
    )
    overrides: dict[str, str] = {}
    for pair in values.get("FAMILY_LIBRARIAN_LAB_AI_ROLE_MODELS", "").split(","):
        if not pair.strip():
            continue
        name, separator, role_model = pair.partition("=")
        if not separator or not role_model.strip():
            raise SystemExit(f"FAMILY_LIBRARIAN_LAB_AI_ROLE_MODELS entry {pair.strip()!r} must look like Role=model.")
        overrides[_canonical_role(name)] = role_model.strip()
    api_key = values.get("FAMILY_LIBRARIAN_LAB_AI_API_KEY", "").strip() or None
    roles = tuple(
        {
            "role": role,
            "isEnabled": role in enabled,
            "placement": "Local",
            "localModel": overrides.get(role, model),
            "cloudModel": None,
            "reasoning": reasoning,
        }
        for role in FL_MODEL_ROLES
    )
    release_text = values.get("FAMILY_LIBRARIAN_LAB_AI_ALLOW_HOLD_RELEASE", "false").strip().lower() or "false"
    if release_text not in ("true", "false"):
        raise SystemExit("FAMILY_LIBRARIAN_LAB_AI_ALLOW_HOLD_RELEASE must be true or false.")
    return LabAiSettings(endpoint_url, api_key, roles, release_text == "true")


#: The built-in sources a manually tested lab turns on: Project Gutenberg (provider id ``gutendex``) and LibriVox. A fresh
#: database starts with both off, and ``clean-books`` wipes the setting, so ``up`` and ``clean-books`` turn them on again.
#: ``./lab run`` scenarios are separate: they keep LibriVox off so a slow public service cannot fail an unrelated case.
DEFAULT_LAB_BUILTIN_SOURCES = ("gutendex", "librivox")


def lab_builtin_sources(values: dict[str, str]) -> list[str]:
    """Built-in source ids to enable on ``up``. ``FAMILY_LIBRARIAN_LAB_BUILTIN_SOURCES`` overrides; blank means none."""
    raw = values.get("FAMILY_LIBRARIAN_LAB_BUILTIN_SOURCES")
    if raw is None:
        return list(DEFAULT_LAB_BUILTIN_SOURCES)
    return [name.strip().lower() for name in raw.split(",") if name.strip()]


def _enable_builtin_sources(api: FamilyLibrarianApi, values: dict[str, str]) -> None:
    """Turn the lab's built-in sources on. A failure is reported, not fatal: the lab is still usable without one."""
    for source in lab_builtin_sources(values):
        response = api.set_provider_enabled(source, True)
        if response.status == 200:
            print(f"Built-in source enabled: {source}.", flush=True)
        else:
            print(
                f"WARNING: could not enable the built-in source {source!r} (HTTP {response.status}); "
                "enable it on the Sources page.",
                file=sys.stderr,
                flush=True,
            )


#: Metadata sources that need a key. The lab turns one on only when its key is in lab.env (provider id, env variable).
LAB_METADATA_KEYS = (
    ("hardcover", "FAMILY_LIBRARIAN_LAB_HARDCOVER_TOKEN"),
    ("googlebooks", "FAMILY_LIBRARIAN_LAB_GOOGLEBOOKS_KEY"),
)


def lab_metadata_credentials(values: dict[str, str]) -> list[tuple[str, str]]:
    """``(provider id, key)`` for every metadata source whose key lab.env sets. A blank value means not configured."""
    return [(provider, values[name].strip()) for provider, name in LAB_METADATA_KEYS if values.get(name, "").strip()]


def _apply_lab_metadata(api: FamilyLibrarianApi, values: dict[str, str]) -> None:
    """Store each configured metadata key, then enable that source. Best effort and quiet about the key itself."""
    for provider, credential in lab_metadata_credentials(values):
        saved = api.set_metadata_credential(provider, credential)
        enabled = api.set_provider_enabled(provider, True) if saved.status == 200 else saved
        if saved.status == 200 and enabled.status == 200:
            print(f"Metadata source enabled from lab.env: {provider}.", flush=True)
        else:
            print(
                f"WARNING: could not configure the metadata source {provider!r} "
                f"(key HTTP {saved.status}, enable HTTP {enabled.status}); set it on the Integrations page.",
                file=sys.stderr,
                flush=True,
            )


def _release_provider_downloads(api: FamilyLibrarianApi) -> None:
    """Before FL's records are wiped, have every provider cancel running downloads and delete staged files.

    FL is the only party that knows which downloads exist, and each provider cleans up its own files in its own way
    through the protocol, so nothing downloaded but never approved is left behind at a provider. qBittorrent is left
    alone on purpose: it owns its torrents and their seeding. Best effort: a lab whose FL is down or whose provider
    cannot be reached still resets, and the provider's own retention expires its staged files."""
    try:
        result = api.release_provider_downloads()
    except Exception as exc:  # noqa: BLE001 - the reset must not fail because cleanup could not run
        print(
            f"WARNING: could not release provider downloads before the wipe ({type(exc).__name__}: {exc}). "
            "Providers keep staged files until their own retention expires them.",
            file=sys.stderr,
            flush=True,
        )
        return
    print(
        f"Provider downloads released: {result.get('cancelled', 0)} cancelled, "
        f"{result.get('released', 0)} cleaned up, {result.get('failed', 0)} could not be reached.",
        flush=True,
    )


def _apply_lab_ai(api: FamilyLibrarianApi, values: dict[str, str]) -> None:
    settings = lab_ai_settings(values)
    if settings is None:
        return
    api.configure_model_gateway(endpoint_url=settings.endpoint_url, api_key=settings.api_key, roles=list(settings.roles),
                                allow_model_hold_release=settings.allow_model_hold_release)
    print(
        f"Family Librarian AI configured from lab.env: {settings.endpoint_url}, "
        f"roles {', '.join(settings.enabled_roles) or 'none'}; "
        f"hold release {'on' if settings.allow_model_hold_release else 'off (separate opt-in)'}. "
        "Cloud sharing stays off. Vision needs an explicit role choice and a vision-capable model.",
        flush=True,
    )


@registry.command(
    "ai apply",
    help="Apply lab.env's FAMILY_LIBRARIAN_LAB_AI_* settings to the running Family Librarian (endpoint, model, roles)",
    configure=_configure_project,
)
def handle_ai_apply(args: argparse.Namespace, config: object) -> int:
    values = _load_lab_env()
    if lab_ai_settings(values) is None:
        raise SystemExit("lab.env does not set FAMILY_LIBRARIAN_LAB_AI_ENDPOINT_URL; nothing to apply.")
    api = FamilyLibrarianApi(_host_base(values))
    api.authenticate(values["FAMILY_LIBRARIAN_ADMIN_EMAIL"], values["FAMILY_LIBRARIAN_ADMIN_PASSWORD"])
    _apply_lab_ai(api, values)
    return 0


@registry.command(
    "up",
    help="Check out, build, and deploy Family Librarian's base profile, and leave it running for manual testing",
    configure=_configure_up,
)
def handle_up(args: argparse.Namespace, config: object) -> int:
    _validate_up_options(args)
    # Only guards this command's own setup against overlapping another
    # concurrent `up`/`run` on the same shared DEFAULT_HOST_PORT -- the lock
    # releases once setup finishes; the stack itself is deliberately left
    # running for manual testing (see './lab base down' below), independent
    # of this invocation's lifetime.
    with lab_common.run_lock(label="lab up"):
        if args.refresh:
            # Rebuild+restart only "migrate"/"family-librarian" (--no-deps
            # keeps postgres alone) -- unlike the full path below, this never
            # touches CWA/ABS/clamav/SMTP or re-runs their wiring, so a
            # manual test session's state in those stays put.
            #
            # Still calling ensure_shared_clamav() here: it's idempotent (just
            # confirms/reuses an already-healthy container, per its own
            # docstring) and is the only place that computes
            # FAMILY_LIBRARIAN_CLAMAV_HOST/_PORT pointed at the shared
            # instance. Without it, family-librarian falls back to the
            # compose file's `clamav` default hostname, which no longer
            # resolves now that clamav lives in its own SHARED_CLAMAV_PROJECT
            # -- SecurityScannerHealthCheck then fails /health/ready forever
            # and Docker marks the container unhealthy (matches the
            # `--refresh` failure reported from toontown-int-srv2, 2026-09-01).
            _checkout_source(None)
            values = {**_load_lab_env(), **ensure_shared_clamav()}
            project_name = lab_common.project_name()
            _run_or_exit(values, project_name, "up", "-d", "--no-deps", "--build", "--wait", "migrate", "family-librarian")
            checks, passed = _readiness(values, project_name)
            if not passed:
                print(json.dumps(checks, indent=2), file=sys.stderr)
                raise SystemExit("Family Librarian failed readiness checks after '--refresh'.")
            print(f"Family Librarian refreshed on the current branch: {project_name}.", flush=True)
            services, _ = _compose_service_health(values, project_name)
            _print_connection_info(
                values,
                cwa_running=clients.CWA_SERVICE in services,
                abs_running=clients.ABS_SERVICE in services,
                smtp_running=clients.SMTP_SERVICE in services,
                matrix_running=clients.MATRIX_SERVICE in services,
                sftp_wiring=(
                    clients.CWA_SFTP_SERVICE_KEY in services or clients.CWA_SFTP_SERVICE_PASSWORD in services
                ),
                cwa_relay_is_real=bool(values.get("FAMILY_LIBRARIAN_CWA_SMTP_HOST")),
            )
            return 0

        _checkout_source(args.target)
        values = {**_load_lab_env(), **ensure_shared_clamav()}
        if clients.SMTP_PROFILE in args.profile:
            # Same reason tests/test_smtp.py's own @SUITE.setup calls this:
            # STARTTLS is mandatory (SmtpSecurityMode has no plaintext
            # option), so Mailpit needs a cert the app trusts before manual
            # testing against it can work at all.
            values = {**values, **ensure_smtp_fixture_tls()}
        ep_specs = [_parse_ep_spec(spec) for spec in args.ep]
        providers = [_require_provider(name) for name, _ in ep_specs]
        for provider, (_, ep_branch) in zip(providers, ep_specs):
            _checkout_provider_source(provider, values, ep_branch)
        extra_compose_files = _provider_compose_files(providers)
        project_name = lab_common.project_name()
        for provider in providers:
            _migrate_provider_volumes(provider, _app_project(provider, project_name))
        _up_stacks(values, providers, list(_load_provider_registry().values()))
        profiles = (PROFILE, *args.profile)
        # With --ep, only the selected providers' overlays are loaded, so any other provider already running
        # in this project looks like an orphan to Compose and --remove-orphans would stop it. `base down` is
        # the full teardown.
        orphan_flags = () if providers else ("--remove-orphans",)
        _run_or_exit(
            values, project_name, "up", "--build", "--wait", *orphan_flags,
            profiles=profiles, extra_compose_files=extra_compose_files,
        )
        checks, passed = _readiness(values, project_name)
        if not passed:
            print(json.dumps(checks, indent=2), file=sys.stderr)
            raise SystemExit("Base profile failed readiness checks after 'up'.")

        api = FamilyLibrarianApi(_host_base(values))
        api.authenticate(values["FAMILY_LIBRARIAN_ADMIN_EMAIL"], values["FAMILY_LIBRARIAN_ADMIN_PASSWORD"])
        wiring = _wire_destinations(values, project_name, profiles, api, seed_newcomer=True)
        _apply_lab_ai(api, values)
        _enable_builtin_sources(api, values)
        _apply_lab_metadata(api, values)

    print(f"Family Librarian is up and healthy: {project_name}. Use './lab base down' when finished.", flush=True)
    _print_connection_info(
        values,
        cwa_running=wiring.cwa_client is not None,
        abs_running=wiring.abs_client is not None,
        smtp_running=wiring.smtp_client is not None,
        matrix_running=wiring.matrix_household is not None,
        sftp_wiring=wiring.sftp_wiring is not None,
        cwa_relay_is_real=wiring.cwa_relay_is_real,
    )
    print(flush=True)
    for line in _build_revision_lines(project_name, providers):
        print(line, flush=True)
    return 0


@registry.command("status",help="Report base-profile Compose and HTTP health", configure=_configure_project)
def handle_status(args: argparse.Namespace, config: object) -> int:
    values = _load_lab_env()
    project_name = _project_name(values, args.project_name, unique=False)
    ps = _compose(values, project_name, "ps", "--all", "--format", "json", profiles=ALL_PROFILES, capture=True)
    if ps.returncode:
        print(ps.stderr, file=sys.stderr, end="" if ps.stderr.endswith("\n") else "\n")
        return ps.returncode
    print(f"Project: {project_name}", flush=True)
    print(f"Checkout: {lab_common.repo_checkout_summary() or 'none yet'}", flush=True)
    for line in _status_service_lines(ps.stdout):
        print(line, flush=True)
    checks, passed = _readiness(values, project_name)
    print(flush=True)
    for line in _status_readiness_lines(checks, passed):
        print(lab_common.colorize_urls(line), flush=True)
    if _service_is_running(checks, "family-librarian"):
        print("Connection info:", flush=True)
        _print_connection_info(
            values,
            cwa_running=_service_is_running(checks, clients.CWA_SERVICE),
            abs_running=_service_is_running(checks, clients.ABS_SERVICE),
            smtp_running=_service_is_running(checks, clients.SMTP_SERVICE),
            matrix_running=_service_is_running(checks, clients.MATRIX_SERVICE),
            sftp_wiring=(
                _service_is_running(checks, clients.CWA_SFTP_SERVICE_KEY)
                or _service_is_running(checks, clients.CWA_SFTP_SERVICE_PASSWORD)
            ),
            cwa_relay_is_real=bool(values.get("FAMILY_LIBRARIAN_CWA_SMTP_HOST")),
        )
    registry_providers = list(_load_provider_registry().values())
    _set_provider_source_env(values, registry_providers)
    stack_services: dict[str, dict[str, object]] = {}
    for stack in _provider_stacks(registry_providers):
        stack_services[stack.project], stack_lines = _stack_status(values, stack)
        print(flush=True)
        for line in stack_lines:
            print(line, flush=True)
    provider_lines = _status_provider_lines(checks, stack_services)
    if provider_lines:
        print(flush=True)
        for line in provider_lines:
            print(line, flush=True)
    if _service_is_running(checks, "family-librarian"):
        print(flush=True)
        for line in _build_revision_lines(project_name, sorted(_load_provider_registry().values(), key=lambda p: p.name)):
            print(line, flush=True)
    return 0 if passed else 1


@registry.command(
    "base down",
    help="Stop a base-profile project (or every family-librarian-lab-* project with --all-projects)",
    configure=_configure_down,
)
def handle_down(args: argparse.Namespace, config: object) -> int:
    values = _load_lab_env()
    if args.all_projects:
        _down_all_projects(values)
        return 0
    project_name = _project_name(values, args.project_name, unique=False)
    # Provider stacks have fixed project names and belong to the standard lab, not to another project
    # named on the command line.
    if project_name == lab_common.project_name():
        for stopped in _down_stacks(values):
            print(f"Provider stack stopped: {stopped}", flush=True)
    _run_or_exit(values, project_name, "down", "--remove-orphans", profiles=ALL_PROFILES)
    # `./lab up` starts the shared ClamAV container (ensure_shared_clamav())
    # outside this project -- ALL_PROFILES above never reaches it, so it
    # would otherwise leak past this command's own "stopped" message.
    teardown_shared_clamav()
    print(f"Base profile stopped: {project_name}", flush=True)
    return 0


# Family Librarian's own state: its Postgres database and its file storage. Everything else in the
# project (CWA, ABS, Matrix, provider stacks, the shared ClamAV) is deliberately left alone. So is
# Anna's Archive, which keeps its data in bind mounts outside any Docker volume.
CLEAN_BOOKS_SERVICES = ("family-librarian", "migrate", "postgres")
CLEAN_BOOKS_VOLUMES = ("postgres-data", "family-librarian-data")
# The Project Gutenberg catalogue import (~20 min, ~2M rows) lives in this schema of FL's own database. It is
# self-contained (foreign keys only between its own tables), so it is saved before the wipe and restored after
# `migrate` has recreated the empty tables.
GUTENBERG_SCHEMA = "gutenberg"
CLEAN_BOOKS_DB_USER = "family_librarian"
CLEAN_BOOKS_DB_NAME = "family_librarian"
CLEAN_BOOKS_DUMP_DIR = REPO_ROOT / "runtime" / "clean-books"


def _clean_books_volume_names(project_name: str) -> list[str]:
    return [f"{project_name}_{volume}" for volume in CLEAN_BOOKS_VOLUMES]


def _parse_row_counts(output: str) -> dict[str, int]:
    """`table|count` lines from `psql -At` into {table: count}."""
    counts: dict[str, int] = {}
    for line in output.splitlines():
        name, separator, count = line.strip().partition("|")
        if separator:
            counts[name] = int(count)
    return counts


def _postgres_container(values: dict[str, str], project_name: str) -> str:
    """Container id of the project's *running* postgres service, or '' if it is not running."""
    result = _compose(values, project_name, "ps", "-q", "postgres", capture=True)
    return result.stdout.strip().splitlines()[0] if result.returncode == 0 and result.stdout.strip() else ""


def _psql(container: str, sql: str) -> str:
    result = subprocess.run(
        ["docker", "exec", container, "psql", "-U", CLEAN_BOOKS_DB_USER, "-d", CLEAN_BOOKS_DB_NAME, "-v", "ON_ERROR_STOP=1", "-At", "-c", sql],
        capture_output=True, text=True, check=False,
    )
    if result.returncode:
        raise SystemExit(f"psql failed: {result.stderr.strip()}")
    return result.stdout


def _gutenberg_row_counts(container: str) -> dict[str, int]:
    tables = _psql(
        container,
        f"select table_name from information_schema.tables where table_schema='{GUTENBERG_SCHEMA}' "
        "and table_type='BASE TABLE' order by 1",
    ).split()
    if not tables:
        return {}
    union = " union all ".join(f"select '{table}', count(*) from {GUTENBERG_SCHEMA}.\"{table}\"" for table in tables)
    return _parse_row_counts(_psql(container, union))


def _save_gutenberg(container: str, dump_path: Path) -> dict[str, int]:
    """Dump the gutenberg schema's data to dump_path and return its per-table row counts.

    Raises (before anything is deleted) if the dump fails or is empty."""
    counts = _gutenberg_row_counts(container)
    if not any(counts.values()):
        return counts
    dump_path.parent.mkdir(parents=True, exist_ok=True)
    with dump_path.open("wb") as handle:
        result = subprocess.run(
            ["docker", "exec", container, "pg_dump", "-U", CLEAN_BOOKS_DB_USER, "-d", CLEAN_BOOKS_DB_NAME,
             "-Fc", "--data-only", "-n", GUTENBERG_SCHEMA],
            stdout=handle, stderr=subprocess.PIPE, check=False,
        )
    if result.returncode or dump_path.stat().st_size == 0:
        dump_path.unlink(missing_ok=True)
        raise SystemExit(f"Could not save the Gutenberg catalogue; nothing was deleted: {result.stderr.decode(errors='replace').strip()}")
    return counts


def _restore_gutenberg(container: str, dump_path: Path, expected: dict[str, int]) -> None:
    """Load a dump made by _save_gutenberg() into the freshly migrated (empty) gutenberg tables and
    confirm the row counts match. Leaves dump_path in place on any failure."""
    tables = ", ".join(f'{GUTENBERG_SCHEMA}."{table}"' for table in expected)
    _psql(container, f"truncate {tables} restart identity cascade")
    with dump_path.open("rb") as handle:
        result = subprocess.run(
            ["docker", "exec", "-i", container, "pg_restore", "-U", CLEAN_BOOKS_DB_USER, "-d", CLEAN_BOOKS_DB_NAME,
             "--data-only", "--disable-triggers", "--exit-on-error"],
            stdin=handle, capture_output=True, check=False,
        )
    if result.returncode:
        raise SystemExit(
            f"Restoring the Gutenberg catalogue failed: {result.stderr.decode(errors='replace').strip()}\n"
            f"The saved copy is still at {dump_path}."
        )
    restored = _gutenberg_row_counts(container)
    if restored != expected:
        raise SystemExit(
            f"Gutenberg row counts differ after restore (expected {expected}, got {restored}).\n"
            f"The saved copy is still at {dump_path}."
        )


def _wait_for_migrate(values: dict[str, str], project_name: str, timeout_seconds: int = 300) -> None:
    """Block until the one-shot `migrate` container has exited 0.

    `compose up --wait` reports a one-shot service "Healthy" as soon as it starts, not when it finishes
    (found for real: the Gutenberg restore ran before migrate had created the schema)."""
    result = _compose(values, project_name, "ps", "-a", "-q", "migrate", capture=True)
    container = result.stdout.strip().splitlines()[0] if result.returncode == 0 and result.stdout.strip() else ""
    if not container:
        raise SystemExit("Could not find the migrate container to wait for.")
    try:
        waited = subprocess.run(
            ["docker", "wait", container], capture_output=True, text=True, check=False, timeout=timeout_seconds
        )
    except subprocess.TimeoutExpired:
        raise SystemExit(f"migrate did not finish within {timeout_seconds}s.") from None
    if waited.returncode or waited.stdout.strip() != "0":
        raise SystemExit(f"migrate failed (exit {waited.stdout.strip() or waited.stderr.strip()}); see 'docker logs {container}'.")


def _configure_clean_books(parser: argparse.ArgumentParser) -> None:
    parser.description = (
        "Start Family Librarian over with an empty database and file storage, without tearing the stack down.\n"
        "\n"
        "Removes only the family-librarian-data and postgres-data volumes of the lab project, recreates\n"
        "postgres/migrate/family-librarian from the already-built image (no rebuild), and waits until it is\n"
        "healthy.\n"
        "\n"
        "FIRST: every provider is asked to cancel running downloads and delete its staged files, through Family\n"
        "Librarian, so nothing downloaded but never approved is left behind at a provider (qBittorrent is left\n"
        "alone). Best effort: a lab whose Family Librarian is down still resets.\n"
        "\n"
        "KEPT: registered external providers (saved, then added back through the API with their settings; the API key\n"
        "comes from lab.env; pass --clear-providers to skip), the Project Gutenberg catalogue (saved before the wipe, restored and row-count verified after;\n"
        "pass --wipe-gutenberg to drop it too), Anna's Archive (bind mounts, never touched), CWA, ABS, Matrix,\n"
        "provider stacks, the shared ClamAV, and files already in the shared cwa-ingest volume.\n"
        "\n"
        "LOST: FL users and hand-made settings. External providers, destinations and the AI settings from lab.env\n"
        "are set up again (see above); with --clear-providers, register providers by hand with\n"
        "'./lab base register-external-provider --ep <name>'.\n"
        "\n"
        "REQUESTS: the request list is saved to runtime/clean-books/requests-*.json first (newest 10 kept; never\n"
        "written empty). After the reset, running CWA/Audiobookshelf/SMTP/Matrix and the saved external providers are\n"
        "set up again; then run './lab requeue-books' (or with --todo) to request the saved books again.\n"
        "\n"
        "For a full wipe of everything use './lab down --clean-volumes'. Irreversible, so it asks for a typed\n"
        "'yes' unless --yes is given."
    )
    parser.formatter_class = argparse.RawDescriptionHelpFormatter
    _configure_project(parser)
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Skip the confirmation prompt (required when stdin is not a terminal)",
    )
    parser.add_argument(
        "--wipe-gutenberg",
        action="store_true",
        help="Also discard the imported Project Gutenberg catalogue (re-importing takes ~20 minutes)",
    )
    parser.add_argument(
        "--clear-providers",
        action="store_true",
        help="Do not add the registered external providers back after the reset (they are re-added by default)",
    )


def _clean_books_core(values: dict[str, str], project_name: str, volumes: list[str], args: argparse.Namespace) -> None:
    """Wipe and restart Family Librarian, keeping what the flags keep. The caller holds the lab run lock and has
    already confirmed; `args` needs wipe_gutenberg and clear_providers."""
    keep_gutenberg = not args.wipe_gutenberg
    # Same reason as `up --refresh`: FL must be pointed at the shared ClamAV or /health/ready never passes.
    values = {**values, **ensure_shared_clamav()}
    # While FL still knows which downloads exist: have the providers release them (see the function's docstring).
    try:
        release_api = FamilyLibrarianApi(_host_base(values))
        release_api.authenticate(values["FAMILY_LIBRARIAN_ADMIN_EMAIL"], values["FAMILY_LIBRARIAN_ADMIN_PASSWORD"])
    except Exception as exc:  # noqa: BLE001 - FL may simply be down; the reset still goes ahead
        print(
            f"WARNING: Family Librarian is not reachable ({type(exc).__name__}), so provider downloads were not "
            "released first. Providers keep staged files until their own retention expires them.",
            file=sys.stderr,
            flush=True,
        )
    else:
        _release_provider_downloads(release_api)
        _save_request_snapshot(release_api)
        if not args.clear_providers:
            _save_external_providers(release_api)
    dump_path = CLEAN_BOOKS_DUMP_DIR / f"gutenberg-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.dump"
    saved: dict[str, int] = {}
    if keep_gutenberg:
        container = _postgres_container(values, project_name)
        if not container:
            raise SystemExit(
                "Postgres is not running, so the Gutenberg catalogue cannot be saved first. Start the stack "
                "('./lab up'), or pass --wipe-gutenberg to discard it."
            )
        print("Saving the Gutenberg catalogue...", flush=True)
        saved = _save_gutenberg(container, dump_path)
        if any(saved.values()):
            print(f"Saved {sum(saved.values()):,} rows to {dump_path}", flush=True)
        else:
            print("No Gutenberg catalogue imported yet; nothing to keep.", flush=True)
    _run_or_exit(values, project_name, "rm", "--stop", "--force", *CLEAN_BOOKS_SERVICES)
    for volume in volumes:
        result = subprocess.run(["docker", "volume", "rm", volume], capture_output=True, text=True, check=False)
        if result.returncode and "no such volume" not in result.stderr.lower():
            raise SystemExit(f"Could not remove volume {volume}: {result.stderr.strip()}")
        print(f"Removed volume {volume}" if not result.returncode else f"Volume {volume} was already absent", flush=True)
    if any(saved.values()):
        # postgres + the one-shot migrate only: FL itself stays down until the catalogue is back.
        _run_or_exit(values, project_name, "up", "-d", "--wait", "postgres", "migrate")
        _wait_for_migrate(values, project_name)
        print("Restoring the Gutenberg catalogue...", flush=True)
        _restore_gutenberg(_postgres_container(values, project_name), dump_path, saved)
        dump_path.unlink()
        print("Gutenberg catalogue restored and verified.", flush=True)
    _run_or_exit(values, project_name, "up", "-d", "--wait", *CLEAN_BOOKS_SERVICES)
    checks, passed = _readiness(values, project_name)
    if not passed:
        print(json.dumps(checks, indent=2), file=sys.stderr)
        raise SystemExit("Family Librarian failed readiness checks after 'clean-books'.")
    api = FamilyLibrarianApi(_host_base(values))
    api.authenticate(values["FAMILY_LIBRARIAN_ADMIN_EMAIL"], values["FAMILY_LIBRARIAN_ADMIN_PASSWORD"])
    _apply_lab_ai(api, values)
    _enable_builtin_sources(api, values)
    _apply_lab_metadata(api, values)
    _rewire_running_destinations(values, project_name, api)
    if not args.clear_providers:
        _readd_external_providers(api)


@registry.command(
    "clean-books",
    help="Wipe Family Librarian's database and storage and restart it empty; keeps the Gutenberg catalogue, Anna's, CWA, ABS, providers",
    configure=_configure_clean_books,
)
def handle_clean_books(args: argparse.Namespace, config: object) -> int:
    """Start Family Librarian over without './lab down --clean-volumes' plus a
    full './lab up'. Only FL's Postgres and storage volumes are removed; the
    already-built image is reused (no rebuild), so this takes seconds -- plus
    a minute or two to save/restore the Gutenberg catalogue, which is the
    only slow-to-rebuild data that lives inside FL's own database.

    Destructive and irreversible, hence the confirmation. FL-side state goes
    with the database: users, settings, and provider registrations (re-run
    './lab base register-external-provider --ep <name>' afterwards)."""
    values = _load_lab_env()
    project_name = _project_name(values, args.project_name, unique=False)
    volumes = _clean_books_volume_names(project_name)
    keep_gutenberg = not args.wipe_gutenberg
    if not args.yes:
        if not sys.stdin.isatty():
            raise SystemExit("Refusing to wipe Family Librarian's data without a terminal to confirm; pass --yes.")
        print(f"This permanently deletes Docker volumes: {', '.join(volumes)}", flush=True)
        print(
            "The Gutenberg catalogue will be kept." if keep_gutenberg else "The Gutenberg catalogue will be DELETED too.",
            flush=True,
        )
        print(
            "Registered external providers will be saved and added back after the reset."
            if not args.clear_providers
            else "Registered external providers will NOT be added back (--clear-providers).",
            flush=True,
        )
        for line in _clean_books_request_plan(args):
            print(line, flush=True)
        if input("Type 'yes' to continue: ").strip().lower() != "yes":
            raise SystemExit("Aborted; nothing was deleted.")
    with lab_common.run_lock(label="lab clean-books"):
        _clean_books_core(values, project_name, volumes, args)
    print(
        f"Family Librarian restarted with an empty database and storage: {project_name}. "
        "Run './lab requeue-books' (or with --todo) to request the saved books again.",
        flush=True,
    )
    return 0


#: Compose service that proves a destination is running -> the `up --profile` name that wires it.
_DESTINATION_PROFILE_BY_SERVICE = {
    clients.CWA_SERVICE: clients.CWA_PROFILE,
    clients.ABS_SERVICE: clients.ABS_PROFILE,
    clients.SMTP_SERVICE: clients.SMTP_PROFILE,
    clients.MATRIX_SERVICE: clients.MATRIX_PROFILE,
    clients.CWA_SFTP_SERVICE_KEY: clients.CWA_SFTP_PROFILE_KEY,
    clients.CWA_SFTP_SERVICE_PASSWORD: clients.CWA_SFTP_PROFILE_PASSWORD,
}


def _running_destination_profiles(services: dict[str, object]) -> list[str]:
    """`--profile` names for the destinations that are running, so clean-books can wire them again."""
    return [
        profile
        for service, profile in _DESTINATION_PROFILE_BY_SERVICE.items()
        if isinstance(services.get(service), dict) and services[service].get("state") == "running"
    ]


def _rewire_running_destinations(values: dict[str, str], project_name: str, api: FamilyLibrarianApi) -> None:
    """The wipe removed the settings that point Family Librarian at CWA, Audiobookshelf, SMTP and Matrix, though
    those services kept running. Wire whichever are up, as `./lab up --profile ...` does. Best effort: on failure
    say so and name the command that does it by hand."""
    services, _ = _compose_service_health(values, project_name)
    profiles = _running_destination_profiles(services)
    if not profiles:
        return
    print(f"Wiring running destinations again: {', '.join(profiles)}...", flush=True)
    try:
        _wire_destinations(values, project_name, (PROFILE, *profiles), api)
    except Exception as exc:  # noqa: BLE001 - the reset itself succeeded
        print(
            f"WARNING: could not wire the destinations again ({type(exc).__name__}: {exc}). "
            f"Run './lab up --profile {' '.join(profiles)}' to do it.",
            file=sys.stderr,
            flush=True,
        )


def _clean_books_request_plan(args: argparse.Namespace) -> list[str]:
    """What `clean-books` will do with the request list, for the confirmation prompt."""
    return [
        f"The request list will be saved to {CLEAN_BOOKS_DUMP_DIR} first (status and history are not kept).",
        "Books are NOT requested again by this command. Afterwards, running CWA/Audiobookshelf/SMTP/Matrix and the "
        "saved external providers are set up again; then run "
        "'./lab requeue-books' (every saved book) or "
        "'./lab requeue-books --todo' (only formats that were not Available).",
    ]


def _save_external_providers(api: FamilyLibrarianApi) -> None:
    """Best effort: copy each external provider's registration to runtime/clean-books/providers.json."""
    try:
        providers = request_snapshot.export_providers(api.list_external_providers())
        path = request_snapshot.write_providers(CLEAN_BOOKS_DUMP_DIR, providers)
    except Exception as exc:  # noqa: BLE001 - the reset must still go ahead
        print(f"WARNING: could not save the external providers ({type(exc).__name__}: {exc}).", file=sys.stderr, flush=True)
        return
    print(f"Saved {len(providers)} external provider registration(s) to {path}" if path
          else "No external providers registered; nothing to keep.", flush=True)


def _readd_external_providers(api: FamilyLibrarianApi) -> None:
    """Register the saved external providers again with their saved settings. The API key comes from lab.env via the
    lab's provider registry (the API never returns it); a provider the registry does not know is added without one.
    A provider is switched back on only if it was enabled and its connection test passes. Best effort per provider."""
    try:
        saved = request_snapshot.read_providers(CLEAN_BOOKS_DUMP_DIR)
    except Exception as exc:  # noqa: BLE001
        print(f"WARNING: could not read the saved external providers ({exc}).", file=sys.stderr, flush=True)
        return
    registry_names = _load_provider_registry()
    for item in saved:
        provider_id = str(item["providerId"])
        try:
            created = api.create_external_provider(provider_id, str(item["displayName"]), str(item["baseUrl"]))
            external_id = str(created["id"])
            known = registry_names.get(provider_id)
            note = ""
            if known and known.api_key_env:
                api.set_external_provider_api_key(external_id, lab_common.resolve_setting(known.api_key_env, required=True))
            else:
                note = " (no API key set: not in the lab registry)"
            if item.get("recheckSchedule"):
                api.set_external_provider_recheck_schedule(external_id, str(item["recheckSchedule"]))
            if item.get("automaticAttemptLimit") is not None:
                api.set_external_provider_attempt_limit(external_id, int(item["automaticAttemptLimit"]))
            if item.get("confidenceLevel"):
                api.set_external_provider_confidence(
                    external_id, str(item["confidenceLevel"]), item.get("ebookConfidenceLevel"),
                    item.get("audiobookConfidenceLevel"),
                )
            tested = api.test_external_provider(external_id)
            if item.get("isEnabled") and tested.get("lastTestSucceeded") is True:
                api.set_external_provider_enabled(external_id, True)
                print(f"External provider {provider_id!r} added back and enabled{note}.", flush=True)
            else:
                reason = "its connection test failed" if item.get("isEnabled") else "it was disabled before"
                print(f"External provider {provider_id!r} added back but left disabled: {reason}{note}.", flush=True)
        except BaseException as exc:  # noqa: BLE001 - includes SystemExit from a missing lab.env setting
            print(
                f"WARNING: could not add external provider {provider_id!r} back ({type(exc).__name__}: {exc}). "
                f"Run './lab base register-external-provider --ep {provider_id}'.",
                file=sys.stderr, flush=True,
            )


def _save_request_snapshot(api: FamilyLibrarianApi) -> None:
    """Best effort: save the request list before the wipe. Never blocks the reset."""
    try:
        admin_requests = api.list_requests()
        sources: dict[str, tuple[str, str] | None] = {}
        for item in admin_requests:
            work_id = str((item.get("request") or {}).get("workId", ""))
            if work_id and work_id not in sources:
                found = api.catalog_work(work_id).get("sources") or []
                sources[work_id] = (found[0]["providerId"], found[0]["externalId"]) if found else None
        built = request_snapshot.build_entries(admin_requests, sources)
        enabled = [str(p["providerId"]) for p in api.list_external_providers() if p.get("isEnabled")]
        path = request_snapshot.write_snapshot(CLEAN_BOOKS_DUMP_DIR, built.entries, external_providers=enabled)
    except Exception as exc:  # noqa: BLE001 - the reset must still go ahead
        print(f"WARNING: could not save the request list ({type(exc).__name__}: {exc}).", file=sys.stderr, flush=True)
        return
    if path:
        print(f"Saved {len(built.entries)} book request(s) to {path}", flush=True)
    for item in built.unresolved:
        print(f"WARNING: not saved: {item.title!r} ({item.reason}).", file=sys.stderr, flush=True)


def _configure_clean_target(parser: argparse.ArgumentParser) -> None:
    _configure_project(parser)
    parser.add_argument(
        "--yes", action="store_true", help="Skip the confirmation prompt (required when stdin is not a terminal)"
    )


def _confirm_destructive(args: argparse.Namespace, lines: list[str]) -> None:
    if args.yes:
        return
    if not sys.stdin.isatty():
        raise SystemExit("Refusing to delete data without a terminal to confirm; pass --yes.")
    for line in lines:
        print(line, flush=True)
    if input("Type 'yes' to continue: ").strip().lower() != "yes":
        raise SystemExit("Aborted; nothing was deleted.")


def _service_running(values: dict[str, str], project_name: str, service: str) -> bool:
    services, _ = _compose_service_health(values, project_name)
    entry = services.get(service)
    return isinstance(entry, dict) and entry.get("state") == "running"


def _cwa_clean_lines(values: dict[str, str], project_name: str) -> list[str]:
    url = _client_host_base(values, clients.CWA_DEFAULT_HOST_PORT, "FAMILY_LIBRARIAN_CWA_HOST_PORT")
    return [f"Every book in CWA ({url}, compose project {project_name}) will be removed and its ingest folder emptied."]


def _abs_clean_lines(values: dict[str, str], project_name: str) -> list[str]:
    url = _client_host_base(values, clients.ABS_DEFAULT_HOST_PORT, "FAMILY_LIBRARIAN_ABS_HOST_PORT")
    return [
        f"Every file under {clients.ABS_LIBRARY_FOLDER_PATH} in Audiobookshelf ({url}, compose project {project_name}) "
        f"and every item in the {clients.ABS_LIBRARY_NAME!r} library will be removed. Users and settings are kept."
    ]


def _clean_cwa_core(values: dict[str, str], project_name: str) -> None:
    if not _service_running(values, project_name, clients.CWA_SERVICE):
        print("CWA is not running in this project; nothing to clean ('./lab up --profile cwa-local' starts it).", flush=True)
        return
    try:
        _empty_cwa_library(values, project_name, (PROFILE, clients.CWA_PROFILE), values)
    except AssertionError as exc:
        raise SystemExit(str(exc)) from None
    print("CWA library emptied.", flush=True)


def _clean_abs_core(values: dict[str, str], project_name: str) -> None:
    if not _service_running(values, project_name, clients.ABS_SERVICE):
        print("Audiobookshelf is not running in this project; nothing to clean ('./lab up --profile abs' starts it).", flush=True)
        return
    client = clients.AbsClient(
        host_base_url=_client_host_base(values, clients.ABS_DEFAULT_HOST_PORT, "FAMILY_LIBRARIAN_ABS_HOST_PORT")
    )
    client.ensure_bootstrapped()
    # Files first: the API removes database rows only, and a scan would re-add anything still on disk.
    result = _compose(
        values, project_name, "exec", "-T", clients.ABS_SERVICE, "sh", "-c",
        f"find {clients.ABS_LIBRARY_FOLDER_PATH} -mindepth 1 -delete",
        profiles=(PROFILE, clients.ABS_PROFILE), capture=True,
    )
    if result.returncode:
        raise SystemExit(f"Could not remove the audiobook files: {_redact(result.stderr, values).strip()}")
    item_ids = client.library_item_ids()
    if item_ids:
        client.delete_items(item_ids)
    client.trigger_scan()
    for _ in range(10):
        if not client.library_item_ids():
            break
        time.sleep(1.5)
    else:
        raise SystemExit("Audiobookshelf still lists items after the clean-up.")
    print(f"Audiobookshelf emptied ({len(item_ids)} item(s) removed).", flush=True)


@registry.command(
    "clean-cwa",
    help="Remove every book from the lab's CWA library (CWA itself, its users and settings are kept)",
    configure=_configure_clean_target,
)
def handle_clean_cwa(args: argparse.Namespace, config: object) -> int:
    values = _load_lab_env()
    project_name = _project_name(values, args.project_name, unique=False)
    _confirm_destructive(args, _cwa_clean_lines(values, project_name))
    with lab_common.run_lock(label="lab clean-cwa"):
        _clean_cwa_core(values, project_name)
    return 0


@registry.command(
    "clean-abs",
    help="Remove every audiobook from the lab's Audiobookshelf library (the server, users and settings are kept)",
    configure=_configure_clean_target,
)
def handle_clean_abs(args: argparse.Namespace, config: object) -> int:
    values = _load_lab_env()
    project_name = _project_name(values, args.project_name, unique=False)
    _confirm_destructive(args, _abs_clean_lines(values, project_name))
    with lab_common.run_lock(label="lab clean-abs"):
        _clean_abs_core(values, project_name)
    return 0


@registry.command(
    "clean-library",
    help="clean-abs + clean-cwa + clean-books in one go (then run requeue-books to request the saved books again)",
    configure=_configure_clean_target,
)
def handle_clean_library(args: argparse.Namespace, config: object) -> int:
    """Everything a fresh acquisition test needs emptied. The request list is saved by the clean-books step, so
    './lab requeue-books' afterwards replays it into libraries that no longer own the books. Uses clean-books'
    defaults: the Gutenberg catalogue and external providers are kept."""
    values = _load_lab_env()
    project_name = _project_name(values, args.project_name, unique=False)
    volumes = _clean_books_volume_names(project_name)
    _confirm_destructive(args, [
        *_abs_clean_lines(values, project_name),
        *_cwa_clean_lines(values, project_name),
        f"Family Librarian's database and storage will be wiped (Docker volumes: {', '.join(volumes)}).",
        "Kept: the Gutenberg catalogue and registered external providers (added back afterwards).",
        f"The request list is saved to {CLEAN_BOOKS_DUMP_DIR} first; './lab requeue-books' requests it again.",
    ])
    books_args = argparse.Namespace(wipe_gutenberg=False, clear_providers=False)
    with lab_common.run_lock(label="lab clean-library"):
        _clean_abs_core(values, project_name)
        _clean_cwa_core(values, project_name)
        _clean_books_core(values, project_name, volumes, books_args)
    print(
        f"Library cleaned: {project_name}. Run './lab requeue-books' to request the saved books again.",
        flush=True,
    )
    return 0


def _configure_seed_questions(parser: argparse.ArgumentParser) -> None:
    parser.description = (
        "Leave one request per Phase 5 question kind waiting for an answer, for trying the request-page card, the\n"
        "notification and Matrix by hand. Restarts the sample provider with its question fixtures on, registers and\n"
        "enables it (confidence Strict) if needed, then requests each invented book as reader1.\n"
        "\n"
        "Needs a running lab ('./lab up --profile cwa-local', plus 'abs' for the two audiobook questions) built from a\n"
        "Family Librarian branch that has the fixtures. Nothing is asserted and nothing is cleaned up: use\n"
        "'./lab clean-books' to start over."
    )
    parser.formatter_class = argparse.RawDescriptionHelpFormatter
    _configure_project(parser)


@registry.command(
    "seed-questions",
    help="Seed one request per Phase 5 question kind (invented books) for manual testing",
    configure=_configure_seed_questions,
)
def handle_seed_questions(args: argparse.Namespace, config: object) -> int:
    values = {**_load_lab_env(), clients.EXTERNAL_PROVIDER_QUESTION_FIXTURES_ENV: "1"}
    project_name = _project_name(values, args.project_name, unique=False)
    control_port = _port(values, clients.EXTERNAL_PROVIDER_DEFAULT_HOST_PORT, "FAMILY_LIBRARIAN_EXTERNAL_PROVIDER_HOST_PORT")
    with lab_common.run_lock(label="lab seed-questions"):
        # Only the fixture container: Family Librarian and the rest of the stack are left alone.
        _run_or_exit(
            values, project_name, "up", "-d", "--build", "--force-recreate", "--no-deps", "--wait",
            clients.EXTERNAL_PROVIDER_SERVICE, profiles=(PROFILE, clients.EXTERNAL_PROVIDER_PROFILE),
        )
        api = FamilyLibrarianApi(_host_base(values))
        api.authenticate(values["FAMILY_LIBRARIAN_ADMIN_EMAIL"], values["FAMILY_LIBRARIAN_ADMIN_PASSWORD"])
        clients.SampleProviderControl(f"http://127.0.0.1:{control_port}").reset()
        existing = next(
            (row for row in api.list_external_providers() if row.get("providerId") == question_cases.SAMPLE_PROVIDER_ID),
            None,
        )
        if existing is None:
            question_cases.register_sample_provider(api)
            print("Registered and enabled the sample provider (confidence Strict).", flush=True)
        else:
            row_id = str(existing["id"])
            api.set_external_provider_confidence(row_id, "Strict", None, None)
            api.test_external_provider(row_id)
            api.set_external_provider_enabled(row_id, True)
            print("Sample provider was already registered: set to Strict, tested and enabled.", flush=True)

        reader = api.ensure_reader(clients.CWA_READER1_EMAIL, clients.CWA_READER_DEFAULT_PASSWORD)
        print(f"Requesting as {clients.CWA_READER1_EMAIL}:", flush=True)
        for slug, media_type, why in question_cases.SEED_REQUESTS:
            try:
                request_id, _ = reader.create_demo_request(media_type, slug=slug)
            except AssertionError as exc:
                print(f"  SKIPPED {slug} [{media_type}] ({why}): {exc}", file=sys.stderr, flush=True)
            else:
                print(f"  {slug} [{media_type}] {request_id}: {why}", flush=True)
    print("", flush=True)
    print("Each question appears on the request page within a minute or two. To make a standalone copy of", flush=True)
    print("Cinder Gate appear (it withdraws that question and is fetched on the next check), run:", flush=True)
    print(
        f"  curl -X POST http://127.0.0.1:{control_port}/test/catalog/{question_cases.STANDALONE_CINDER}/enable",
        flush=True,
    )
    return 0


def _configure_requeue_books(parser: argparse.ArgumentParser) -> None:
    parser.description = (
        "Request the books saved by './lab clean-books' again, as fresh requests under their original requesters.\n"
        "\n"
        "By default every saved book is requested again, in the formats it had, whatever its status (--all says\n"
        "the same thing explicitly). --todo requests only the formats that were not Available.\n"
        "\n"
        "Run it after the reset, once external providers are registered and Audiobookshelf/CWA are enabled. Before\n"
        "requesting anything it checks that (1) every external provider that was enabled when the list was saved\n"
        "is enabled now, and (2) the host takes requests for each format involved. If not, it stops and says why;\n"
        "nothing is requested. --skip-unready drops unready formats instead; --force ignores missing providers."
    )
    parser.formatter_class = argparse.RawDescriptionHelpFormatter
    which = parser.add_mutually_exclusive_group()
    which.add_argument("--all", action="store_true", help="Every saved book, in the formats it was requested in (the default)")
    which.add_argument("--todo", action="store_true", help="Only formats that were not Available (Cancelled skipped)")
    parser.add_argument("--skip-unready", action="store_true", help="Drop formats the host cannot take requests for")
    parser.add_argument("--force", action="store_true", help="Go ahead even if a saved external provider is missing")


@registry.command(
    "requeue-books",
    help="Request the books saved by clean-books again (everything by default; --todo for formats not Available)",
    configure=_configure_requeue_books,
)
def handle_requeue_books(args: argparse.Namespace, config: object) -> int:
    snapshot = request_snapshot.latest_snapshot(CLEAN_BOOKS_DUMP_DIR)
    if snapshot is None:
        raise SystemExit(f"No saved requests in {CLEAN_BOOKS_DUMP_DIR}; run './lab clean-books' with requests first.")
    values = _load_lab_env()
    api = FamilyLibrarianApi(_host_base(values))
    api.authenticate(values["FAMILY_LIBRARIAN_ADMIN_EMAIL"], values["FAMILY_LIBRARIAN_ADMIN_PASSWORD"])
    plan = request_snapshot.plan_replay(request_snapshot.read_snapshot(snapshot), todo_only=args.todo)
    print(f"Requeue: {len(plan)} book(s) from {snapshot.name}.", flush=True)

    enabled_now = [str(p["providerId"]) for p in api.list_external_providers() if p.get("isEnabled")]
    missing = request_snapshot.missing_providers(request_snapshot.read_external_providers(snapshot), enabled_now)
    if missing and not args.force:
        raise SystemExit(
            f"External provider(s) enabled when the list was saved are not enabled now: {', '.join(missing)}. "
            "Register them ('./lab base register-external-provider --ep <name>'), or pass --force. Nothing requested."
        )

    needed = {media for item in plan for media in item.media_types}
    formats = api.request_formats()
    unready = {
        media: str((formats.get(media.lower()) or {}).get("reason") or "not ready")
        for media in sorted(needed)
        if not (formats.get(media.lower()) or {}).get("isReady", False)
    }
    if unready and not args.skip_unready:
        for media, reason in unready.items():
            print(f"  {media} requests are not available: {reason}", file=sys.stderr, flush=True)
        raise SystemExit("Fix the above (or pass --skip-unready to drop those formats). Nothing requested.")
    if unready:
        plan, left_out = request_snapshot.drop_unready_formats(plan, set(unready))
        for media, reason in unready.items():
            print(f"  Skipping {media}: {reason}", flush=True)
        for title in left_out:
            print(f"  Left out entirely: {title!r}", flush=True)

    admin_email = api.me().get("email")
    readers: dict[str, FamilyLibrarianApi] = {}
    created = failed = skipped = 0
    for item in plan:
        entry = item.entry
        label = f"{entry.title!r} [{', '.join(item.media_types)}] for {entry.requester_email}"
        try:
            requester = api
            if entry.requester_email.lower() != str(admin_email).lower():
                if entry.requester_email not in readers:
                    readers[entry.requester_email] = api.ensure_reader(
                        entry.requester_email, clients.CWA_READER_DEFAULT_PASSWORD
                    )
                requester = readers[entry.requester_email]
            work_id = requester.resolve_candidate(entry.provider_id, entry.external_id)
            response = requester.create_request(
                work_id, item.media_types, note=entry.note,
                version_kind=entry.version_kind, version_details=entry.version_details,
            )
            owned = request_snapshot.already_owned_formats(response.status, response.body)
            if owned is not None:
                skipped += 1
                print(f"  SKIPPED {label}: already in the library ({', '.join(owned) or 'a requested format'}).", flush=True)
                continue
            if response.status != 201:
                raise AssertionError(f"HTTP {response.status}: {response.body}")
            created += 1
        except Exception as exc:  # noqa: BLE001 - keep going; the summary lists what failed
            failed += 1
            print(f"  FAILED {label}: {exc}", file=sys.stderr, flush=True)
    print(f"Requeue: {created} created, {skipped} skipped (already in the library), {failed} failed.", flush=True)
    return 1 if failed else 0


def _configure_ep(parser: argparse.ArgumentParser) -> None:
    provider_choices = _provider_selector_names()
    parser.add_argument(
        "--ep",
        required=True,
        metavar="NAME",
        choices=provider_choices,
        help="External-provider plugin name from external-providers.local.yaml "
        "(gitignored; none configured on this host means no valid values here).",
    )


@registry.command(
    "base register-external-provider",
    help="Register a provider plugin with Family Librarian: create it, set its API key, test it, enable it",
    configure=_configure_ep,
)
def handle_register_external_provider(args: argparse.Namespace, config: object) -> int:
    """Deliberately a separate, opt-in command rather than folded into './lab
    up --ep ...': registration is a real, live call against the provider's
    own upstream (its /manifest, /health), which can be slow or hang
    (VPN_REQUIRED-style providers refuse rather than bypass a missing VPN) --
    'up' itself should stay fast and deterministic."""
    provider = _require_provider(args.ep)
    values = _load_lab_env()
    api = FamilyLibrarianApi(_host_base(values))
    api.authenticate(values["FAMILY_LIBRARIAN_ADMIN_EMAIL"], values["FAMILY_LIBRARIAN_ADMIN_PASSWORD"])
    created = api.create_external_provider(provider.name, provider.name, provider.internal_url)
    provider_id = created["id"]
    if provider.api_key_env:
        api_key = lab_common.resolve_setting(provider.api_key_env, required=True)
        api.set_external_provider_api_key(provider_id, api_key)
    tested = api.test_external_provider(provider_id)
    if tested.get("lastTestSucceeded") is not True:
        raise SystemExit(f"Connection test failed for provider {provider.name!r}: {tested}")
    api.set_external_provider_enabled(provider_id, True)
    print(f"External provider {provider.name!r} registered, tested, and enabled (id={provider_id}).", flush=True)
    return 0


@registry.command(
    "base sync-external-provider-metadata",
    help="Run a provider plugin's real metadata sync + rebuild inside its running container",
    configure=_configure_ep,
)
def handle_sync_external_provider_metadata(args: argparse.Namespace, config: object) -> int:
    """Drives the provider's own sync/rebuild scripts directly via `compose
    exec` rather than its (unauthenticated-by-design, never network-exposed)
    /admin HTML forms -- more stable, and needs no port published for this
    automated path at all. This is a one-time, persistent-volume operation:
    re-running './lab up'/'./lab run' should reuse the already-populated data
    volume rather than re-syncing real, slow, live-network data every time."""
    provider = _require_provider(args.ep)
    if not provider.sync_command and not provider.rebuild_command:
        raise SystemExit(
            f"Provider {provider.name!r} has no sync_command/rebuild_command configured in "
            f"{EXTERNAL_PROVIDERS_REGISTRY_FILE} -- nothing to run."
        )
    values = _load_lab_env()
    project_name = lab_common.project_name()
    extra_compose_files = _provider_compose_files([provider])

    def run_in_app(command: Sequence[str]) -> None:
        if provider.stacks:
            _set_provider_source_env(values, list(_load_provider_registry().values()))
            _run_stack_or_exit(values, provider.stacks[-1], "exec", provider.app_service, *command)
        else:
            _run_or_exit(values, project_name, "exec", provider.app_service, *command, extra_compose_files=extra_compose_files)

    if provider.sync_command:
        print(f"Running metadata sync for {provider.name!r} (can take a long time against real data)...", flush=True)
        run_in_app(provider.sync_command)
    if provider.rebuild_command:
        print(f"Rebuilding metadata index for {provider.name!r}...", flush=True)
        run_in_app(provider.rebuild_command)
    print(f"Metadata sync complete for {provider.name!r}.", flush=True)
    return 0


@registry.command(
    "base restart-external-provider",
    help="Restart a provider plugin's VPN sidecar (if any), everything sharing its network, and the app",
    configure=_configure_ep,
)
def handle_restart_external_provider(args: argparse.Namespace, config: object) -> int:
    """Known limitation, documented rather than auto-healed: if a provider's
    VPN sidecar restarts on its own (for any reason), the app container
    sharing its network namespace (network_mode: service:<vpn>) silently
    goes network-dead -- that binding doesn't survive the sidecar's
    container being recreated. Restart the sidecar first, then the app, so
    the app reattaches to the sidecar's new namespace instance."""
    provider = _require_provider(args.ep)
    values = _load_lab_env()
    project_name = lab_common.project_name()
    if provider.stacks:
        registry_providers = list(_load_provider_registry().values())
        base = provider.stacks[0].project
        # Everything built on the same first stack is stranded with it, so all of those are recreated.
        group = [provider, *(
            other for other in registry_providers
            if other.name != provider.name and other.stacks and other.stacks[0].project == base
        )]
        _set_provider_source_env(values, registry_providers)
        recreated: list[str] = []
        for stack in _provider_stacks(group):
            if stack.project != base and not _stack_container_ids(stack):
                continue
            _run_stack_or_exit(values, stack, "up", "--detach", "--force-recreate", "--wait")
            recreated.append(stack.project)
        print(f"Recreated {', '.join(recreated)} for provider {provider.name!r}.", flush=True)
        return 0
    # Recreating a shared sidecar strands every provider behind it, not just the one named, so the whole
    # group is restarted and its overlays loaded.
    group = _providers_sharing_vpn(provider, list(_load_provider_registry().values()))
    extra_compose_files = _provider_compose_files(group)
    # Sidecar first, then everything that shares its namespace: each must
    # re-bind to the sidecar's new namespace instance, not the dead old one.
    restarted = [
        service
        for service in (
            provider.vpn_service,
            *(companion for member in group for companion in member.companion_services or ()),
            *(member.app_service for member in group),
        )
        if service
    ]
    for service in restarted:
        _run_or_exit(values, project_name, "restart", service, extra_compose_files=extra_compose_files)
    print(f"Restarted {', '.join(restarted)} for provider {provider.name!r}.", flush=True)
    return 0


LAB_PROJECT_PREFIX = "family-librarian-lab"


def _down_all_projects(values: dict[str, str]) -> None:
    """Tear down every family-librarian-lab-* Compose project Docker knows
    about, regardless of profile or how it was created: the standard
    `./lab up` project, the shared ClamAV project, or a scenario-run
    project (`family-librarian-lab-<test-id>-<timestamp>`) left behind by a
    crashed or interrupted `./lab run`.

    `--all` (not just running projects) so a fully-stopped-but-not-removed
    leftover is still caught. The prefix match is exact and case-sensitive
    on purpose: a bare `docker compose ls` on this same host also lists an
    entirely unrelated `family-librarian`/`family-librarian-debug` project
    (someone's own separate, non-lab dev stack for the product itself) --
    matching on "family-librarian" without the "-lab" would sweep that too.
    """
    # Provider stacks first, from their own files and dependents first.
    stack_names = _down_stacks(values, volumes=True)
    for name in stack_names:
        print(f"Tore down provider stack {name}.", flush=True)

    result = subprocess.run(
        ["docker", "compose", "ls", "--all", "--format", "json"], capture_output=True, text=True, check=False
    )
    if result.returncode:
        print(result.stderr, file=sys.stderr, end="")
        raise SystemExit("Could not list Compose projects.")
    try:
        projects = json.loads(result.stdout or "[]")
    except json.JSONDecodeError as error:
        raise SystemExit(f"Could not parse `docker compose ls` output: {error}") from error

    names = sorted(
        {
            project["Name"]
            for project in projects
            if isinstance(project, dict) and str(project.get("Name", "")).startswith(LAB_PROJECT_PREFIX)
        }
    )
    if not names:
        print(f"No {LAB_PROJECT_PREFIX}* Compose projects found.", flush=True)
        return

    failures: list[str] = []
    for name in names:
        print(f"Tearing down {name}...", flush=True)
        outcome = _compose(values, name, "down", "--volumes", "--remove-orphans", profiles=ALL_PROFILES, capture=True)
        if outcome.returncode:
            failures.append(name)
            print(_redact(outcome.stderr, values), file=sys.stderr, end="")

    ok_count = len(names) - len(failures)
    print(f"Tore down {ok_count}/{len(names)} {LAB_PROJECT_PREFIX}* project(s).", flush=True)
    if failures:
        raise SystemExit(f"Failed to tear down: {', '.join(failures)} -- see output above.")


def _profiles_for(suite: Suite) -> tuple[str, ...]:
    """Derive the extra destination profile(s) a suite's scenario factory
    needs to bring up.

    A suite that declares its own `extra_profiles` (e.g. a "base"-group
    suite that still needs a real, then-stopped CWA destination) always wins
    -- that's an explicit, per-suite requirement independent of `group`.
    Otherwise fall back to the group-as-profile convention so
    `--test-group cwa-local`/`--test-group abs`/`--test-group cwa-sftp-key`/
    `--test-group cwa-sftp-password` each bring up exactly the destination
    they test."""
    if suite.extra_profiles:
        return suite.extra_profiles
    if suite.group in (
        clients.CWA_PROFILE,
        clients.ABS_PROFILE,
        clients.CWA_SFTP_PROFILE_KEY,
        clients.CWA_SFTP_PROFILE_PASSWORD,
    ):
        return (suite.group,)
    return ()


def _require_supervised_provider_image(values: dict[str, str], suites: Sequence[Suite]) -> None:
    """Stop before any build, shared service or case if the supervised provider's test image is not built.

    Every warm-group case boots one stack carrying the union of the warm suites' profiles, so this image gates
    candidate-triage and the artifact suites as well as supervised-provider itself. Without this check Compose
    reported the missing image once per case: the 2026-12-03 full run lost 68 cases in five suites, only after
    nearly an hour of earlier suites, and the run prerequisites still passed."""
    if not any(clients.SUPERVISED_PROVIDER_PROFILE in _profiles_for(suite) for suite in suites):
        return
    image = values.get(clients.SUPERVISED_PROVIDER_IMAGE_ENV) or clients.SUPERVISED_PROVIDER_DEFAULT_IMAGE
    if _docker("image", "inspect", image).returncode == 0:
        return
    sharing = sorted(suite.name for suite in suites if suite.name in scenario_reuse.WARM_GROUPS)
    raise SystemExit(
        f"The supervised-provider test image {image!r} does not exist locally, and it is never pulled. Build it from "
        f"the provider's source (docs/02-external-provider-plugins.md) and name it in "
        f"{clients.SUPERVISED_PROVIDER_IMAGE_ENV}, or leave supervised-provider out of this selection. Every "
        f"warm-group case boots one stack that includes it, so it is also required by: {', '.join(sharing)}."
    )


SUPERVISED_BASE_IMAGE = "family-librarian-lab-supervised-base"
SUPERVISED_RUNTIME_IMAGE = "family-librarian-lab-supervised-runtime"


def _source_commit(source_dir: Path) -> str:
    result = subprocess.run(
        ["git", "-C", str(source_dir), "rev-parse", "--short=12", "HEAD"], capture_output=True, text=True, check=False,
    )
    if result.returncode or not result.stdout.strip():
        raise SystemExit(f"Cannot read the commit of {source_dir}: {result.stderr.strip() or 'no output'}")
    return result.stdout.strip()


def _supervised_runtime_provider() -> ProviderConfig:
    declared = sorted(
        (cfg for cfg in _load_provider_registry().values() if cfg.supervised_runtime), key=lambda cfg: cfg.name)
    if not declared:
        raise SystemExit(
            f"No provider in {EXTERNAL_PROVIDERS_REGISTRY_FILE} declares a supervised_runtime, so the "
            f"supervised-provider test image cannot be built. Add `supervised_runtime: {{dockerfile: ..., "
            f"base_build_arg: ...}}` to the provider entry (external-providers.local.yaml.example shows it), or "
            f"build the image yourself and name it in {clients.SUPERVISED_PROVIDER_IMAGE_ENV}."
        )
    if len(declared) > 1:
        raise SystemExit(
            f"More than one provider declares a supervised_runtime ({', '.join(cfg.name for cfg in declared)}); "
            f"the supervised-provider suite needs exactly one. Name the image to use in "
            f"{clients.SUPERVISED_PROVIDER_IMAGE_ENV} or remove the extra declaration."
        )
    return declared[0]


def _build_supervised_image(step: str, image: str, *arguments: str) -> None:
    print(f"Building the supervised test runtime's {step}: {image}", flush=True)
    result = _docker("build", *arguments)
    if result.returncode:
        tail = "\n".join((result.stderr or result.stdout or "").strip().splitlines()[-15:])
        raise SystemExit(f"Building the supervised test runtime's {step} failed:\n{tail}")


def _ensure_supervised_provider_image(
    values: dict[str, str], suites: Sequence[Suite], *, ref: str | None, refresh: bool,
) -> None:
    """Make the supervised-provider test image exist, and name it in `values`, before any suite starts.

    An image the operator names (lab.env or the environment) wins and is only verified. Otherwise the lab builds
    it from the registered provider's own source: the provider's production image, then its test layer on top of
    exactly that image, both tagged with the provider commit so an unchanged commit is never rebuilt. The
    provider ref is the registry's branch unless `ref` overrides it for this run. Every failure surfaces here,
    seconds into the run, not once per case after earlier suites have spent an hour."""
    if not any(clients.SUPERVISED_PROVIDER_PROFILE in _profiles_for(suite) for suite in suites):
        return
    if values.get(clients.SUPERVISED_PROVIDER_IMAGE_ENV):
        _require_supervised_provider_image(values, suites)
        return
    provider = _supervised_runtime_provider()
    if refresh:
        _checkout_provider_source(provider, {}, ref)
    source_dir = lab_common.repo_dir(key=provider.name)
    if not source_dir.is_dir():
        raise SystemExit(f"{provider.name}: no checkout at {source_dir} yet; run without --skip-build to create it.")
    dockerfile = source_dir / provider.supervised_runtime["dockerfile"]
    if not dockerfile.is_file():
        raise SystemExit(
            f"{provider.name}: the supervised test layer {provider.supervised_runtime['dockerfile']!r} does not "
            f"exist at {_source_commit(source_dir)}; pick a ref that has it with --supervised-ref."
        )
    commit = _source_commit(source_dir)
    base, runtime = f"{SUPERVISED_BASE_IMAGE}:{commit}", f"{SUPERVISED_RUNTIME_IMAGE}:{commit}"
    if _docker("image", "inspect", runtime).returncode:
        _build_supervised_image("production image", base, "-t", base, str(source_dir))
        _build_supervised_image(
            "test layer", runtime, "-f", str(dockerfile),
            "--build-arg", f"{provider.supervised_runtime['base_build_arg']}={base}", "-t", runtime, str(source_dir),
        )
    else:
        print(f"Supervised test runtime already built for {provider.name} {commit}: {runtime}", flush=True)
    values[clients.SUPERVISED_PROVIDER_IMAGE_ENV] = runtime


def _check_no_conflicting_containers(values: dict[str, str]) -> None:
    """Fail fast, with a clear message naming the actual container, if a
    port every scenario in this run needs is already held by something
    else -- rather than letting each case fail independently with a
    cryptic Docker networking error.

    Found for real: a single scenario leaked by an earlier, interrupted
    `lab run` (its own teardown never got a chance to run) held CWA's fixed
    host port, and every case in the *next* run failed one at a time with
    "port is already allocated" -- `run_lock()` only guards against a second
    `lab run` process overlapping this one; it has no way to know about a
    container left running by a run that already exited.
    """
    fixed_ports = {
        "family-librarian": int(values.get("FAMILY_LIBRARIAN_HOST_PORT", DEFAULT_HOST_PORT)),
        "cwa": int(values.get("FAMILY_LIBRARIAN_CWA_HOST_PORT", clients.CWA_DEFAULT_HOST_PORT)),
        "abs": int(values.get("FAMILY_LIBRARIAN_ABS_HOST_PORT", clients.ABS_DEFAULT_HOST_PORT)),
        "mailpit": int(values.get("FAMILY_LIBRARIAN_SMTP_HOST_PORT", clients.SMTP_DEFAULT_HOST_PORT)),
    }
    result = subprocess.run(["docker", "ps", "--format", "{{.Names}}\t{{.Ports}}"], capture_output=True, text=True, check=False)
    if result.returncode:
        # Don't block a run just because this diagnostic itself couldn't run
        # (docker CLI missing/misbehaving) -- the real `up` call will fail
        # loudly on its own if docker is genuinely unusable.
        return

    conflicts: list[str] = []
    for line in result.stdout.splitlines():
        name, _, ports = line.partition("\t")
        if not name:
            continue
        if name.startswith((SHARED_CWA_PROJECT, SHARED_POSTGRES_PROJECT, SHARED_CLAMAV_PROJECT)):
            # The run's own shared services: ensure_shared_*() takes these
            # down and starts them fresh, so a leftover is not a conflict.
            continue
        for label, port in fixed_ports.items():
            if f":{port}->" in ports:
                conflicts.append(f"  {name}  (holding {label}'s port {port})")

    if conflicts:
        raise SystemExit(
            "Found already-running container(s) holding a port this run needs, likely "
            "leaked from a previous run or a manual './lab up' session:\n"
            + "\n".join(conflicts)
            + "\n\nRun './lab base down --all-projects' to clean up everything this lab "
            "could have started, then try again."
        )


def _describe_run_plan(args: argparse.Namespace) -> RunPlan:
    plan = RunPlan(label="Family Librarian Lab", host=lab_common.current_hostname())
    checkout = lab_common.repo_checkout_summary()
    if checkout:
        plan.add("Current checkout", checkout)
    else:
        plan.add("Current checkout", "none yet")

    if args.skip_build:
        plan.add("Resolved source", "existing image (no checkout/build)")
        plan.add("Source action", "reuse currently built image")
    elif args.target:
        plan.add("Resolved source", f"branch or tag {args.target!r}")
        plan.add("Source action", "fetch origin, checkout/reset, build image")
    else:
        plan.add("Resolved source", "refresh current branch")
        plan.add("Source action", "fetch origin, fast-forward current branch, build image")

    selection = f"group {args.test_group}"
    if args.case:
        selection += f", case {args.case}"
    plan.add("Suites", selection)
    plan.add(
        "Scenario cleanup",
        "keep each scenario project (--keep)" if args.keep else "remove each scenario project after its case",
    )
    return plan


def _write_se_lab_report_record(
    *,
    selector: str,
    all_results: list,
    failed: bool,
    started_at: datetime,
    completed_at: datetime,
    run_directory: Path,
) -> None:
    """Additive: also populate se-lab's own generic report/status mechanism
    (`report run`/`report latest`) alongside this lab's own
    results-<suite>.json / results-suite-run.json files.

    Confirmed broken for this lab until now, not by anything this run
    itself does wrong: se-lab's report/artifact system was ported wholesale
    during se-lab's original bootstrap, classified "generic" by grepping
    m3undle-lab's common.py for product-specific string references -- never
    actually verified against a real consumer calling it end to end.
    `./lab report latest` returned "No recorded lab run." even immediately
    after a real, successful run, for both family-librarian-lab and
    m3undle-lab. This function is the first real integration proof; it must
    never mask or replace the results this lab's own artifacts already
    provide, only add to them, so any failure here is a warning, not a
    raised error.
    """
    try:
        lab_root_commit = lab_common.git_commit(REPO_ROOT, short=True)
        lab_root_branch = lab_common.git_branch(REPO_ROOT)
        product_is_checkout = lab_common.is_git_checkout(lab_common.repo_dir())
        product_branch = lab_common.repo_current_branch() if product_is_checkout else None
        product_commit = lab_common.repo_head_commit(short=True) if product_is_checkout else None
        started_iso = started_at.strftime("%Y-%m-%dT%H:%M:%SZ")
        completed_iso = completed_at.strftime("%Y-%m-%dT%H:%M:%SZ")
        duration_seconds = (completed_at - started_at).total_seconds()

        se_run_id, se_summary_path, _ = lab_common.create_results_run(f"suites-{selector}")
        se_summary_path.write_text(
            json.dumps(
                {
                    "metadata": {
                        "run_id": se_run_id,
                        "lab_repo_branch": lab_root_branch,
                        "lab_repo_commit": lab_root_commit,
                        "product_branch": product_branch,
                        "product_commit": product_commit,
                        "hostname": lab_common.current_hostname(),
                        "timestamp_utc": started_iso,
                        "completed_at_utc": completed_iso,
                        "duration_seconds": duration_seconds,
                    },
                    "suites": [
                        {
                            "suite": result.suite_name,
                            "status": (
                                "FAIL" if (result.failed or result.drifted or not result.setup_ok) else "PASS"
                            ),
                            "passed": result.passed,
                            "failed": result.failed,
                            "skipped": result.skipped,
                            "elapsed_seconds": result.duration_seconds,
                        }
                        for result in all_results
                    ],
                },
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
        lab_common.write_latest_artifact_record(
            {
                "kind": "run-summary",
                "run_id": se_run_id,
                "status": "FAIL" if failed else "PASS",
                "host": lab_common.current_hostname(),
                "source_type": "branch" if product_branch else None,
                "source_ref": product_branch,
                "product_commit": product_commit,
                "lab_commit": lab_root_commit,
                "started_at_utc": started_iso,
                "completed_at_utc": completed_iso,
                "duration_seconds": duration_seconds,
                "summary_path": str(se_summary_path),
                "artifacts_dir": str(run_directory),
            }
        )
    except Exception as error:  # never let se-lab's parallel reporting mask a real test result
        print(f"Warning: could not populate se-lab's shared report/status record: {error}", file=sys.stderr)


@registry.command(
    "run",
    help="Run black-box integration suites against fresh, isolated base-profile projects",
    configure=_configure_run,
)
def handle_run(args: argparse.Namespace, config: object) -> int:
    _validate_run_options(args)
    if not _describe_run_plan(args).confirm(assume_yes=args.yes):
        print("Aborted.", flush=True)
        return 1
    started_at = datetime.now(UTC)
    _SHARED_CWA_REPLACEMENTS.clear()
    suites = select_suites(discover_suites(TESTS_ROOT), group=args.test_group, case=args.case)
    if not suites:
        selector = f" and case {args.case!r}" if args.case else ""
        raise SystemExit(f"No suites found for group {args.test_group!r}{selector}.")
    scenario_reuse.validate_group_policies(suites)
    if any(suite.name in scenario_reuse.WARM_GROUPS for suite in suites):
        _scenario_group_type()

    # Every scenario reuses the same fixed DEFAULT_HOST_PORT regardless of
    # its own unique, timestamped Compose project name -- a second `run`
    # overlapping this one, or a stale container this one's own teardown
    # never reached (killed mid-run, crashed), collides on that port with a
    # raw, confusing Docker bind error instead of a clear "already running"
    # message. See se-lab's agent.common.run_lock() for the full rationale.
    with lab_common.run_lock(label="lab run"):
        if not args.skip_build:
            _checkout_source(args.target)
        values = {**_load_lab_env(), **_AUTOMATED_RUN_ENVIRONMENT}
        _check_no_conflicting_containers(values)
        _ensure_supervised_provider_image(
            values, suites, ref=args.supervised_ref, refresh=not args.skip_build)
        if not args.skip_build:
            build_project = lab_common.project_name()
            _run_or_exit(
                values, build_project, "build", *SOURCE_BUILT_SERVICES,
                profiles=(PROFILE, clients.EXTERNAL_PROVIDER_PROFILE),
            )

        selector = args.case.lower() if args.case else args.test_group
        run_id = f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%S%fZ')}-suites-{selector}"
        run_directory = RESULTS_ROOT / run_id
        run_directory.mkdir(parents=True, exist_ok=False)

        # One factory, one run_suites() call, regardless of how many
        # different compose profiles the selected suites need between them
        # -- se-lab's dashboard/summary already tracks progress across an
        # arbitrary suite list in one continuous run (see m3undle_lab).
        # _scoped_for_run() is what points the shared factory at each
        # suite's own required profile(s) while that suite's own
        # setup/case/teardown is what's actually running.
        factory = _BaseScenarioFactory(values, keep=args.keep)
        global _RUN_OWNS_SHARED_SERVICES
        _RUN_OWNS_SHARED_SERVICES = True
        try:
            factory.shared_database_env = ensure_shared_postgres(values)
            factory.shared_cwa_env = ensure_shared_cwa(values)
            factory.shared_scanner_env = ensure_shared_clamav()
            if _run_prerequisites(factory, run_directory):
                summary = run_suites(
                    _scoped_for_run(suites, factory), results_dir=run_directory, label="Family Librarian Lab",
                    scenario_factory=factory,
                )
            else:
                summary = SuitesRunSummary(results=[SuiteRunResult(
                    suite_name="run-prerequisites", setup_ok=False,
                    setup_error="Run prerequisites failed; see results-run-prerequisites.json and its artifacts_dir.",
                    expected=0, actual=0, failed=1,
                )], failed=True)
        finally:
            _RUN_OWNS_SHARED_SERVICES = False
            factory.close_groups()
            # --keep leaves kept scenarios pointing at these, so keep them too.
            if not args.keep:
                _stop_shared_cwa(values)
                _stop_shared_postgres(values)
                _stop_shared_clamav()
        all_results = summary.results
        failed = summary.failed

        report = {
            "run_id": run_id,
            "profile": PROFILE,
            "group": args.test_group,
            "case": args.case,
            "outcome": "fail" if failed else "pass",
            "prerequisites": "results-run-prerequisites.json",
            "completed_at_utc": datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ"),
            "shared_cwa_replacements": [path.name for path in _SHARED_CWA_REPLACEMENTS],
            "scenario_lifecycle": factory.lifecycle_report(),
            "suites": [
                {
                    "suite": result.suite_name,
                    "expected": result.expected,
                    "actual": result.actual,
                    "setup_ok": result.setup_ok,
                    "setup_error": result.setup_error,
                    "duration_seconds": result.duration_seconds,
                    "drifted": result.drifted,
                    "result": f"results-{result.suite_name}.json",
                }
                for result in all_results
            ],
        }
        summary_path = run_directory / "results-suite-run.json"
        summary_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(f"Suite result captured: {summary_path}", flush=True)

        completed_at = datetime.now(UTC)
        _write_se_lab_report_record(
            selector=selector, all_results=all_results, failed=failed,
            started_at=started_at, completed_at=completed_at, run_directory=run_directory,
        )
        run_report = RunReport(label="Family Librarian Lab")
        if lab_common.is_git_checkout(lab_common.repo_dir()):
            branch = lab_common.repo_current_branch() or "detached"
            commit = lab_common.repo_head_commit(short=True) or "unknown"
            run_report.add("Source", f"branch {branch}")
            run_report.add("Product commit", commit)
        run_report.add("Lab commit", lab_common.git_commit(REPO_ROOT, short=True) or "unknown")
        if _SHARED_CWA_REPLACEMENTS:
            run_report.add(
                "Shared CWA replaced",
                f"{len(_SHARED_CWA_REPLACEMENTS)} time(s); find out why: "
                + ", ".join(f"results/{path.name}" for path in _SHARED_CWA_REPLACEMENTS),
            )
        run_report.add("Started at UTC", started_at.strftime("%Y-%m-%dT%H:%M:%SZ"))
        run_report.add("Completed at UTC", completed_at.strftime("%Y-%m-%dT%H:%M:%SZ"))
        run_report.add("Duration", lab_common.format_duration(int((completed_at - started_at).total_seconds())))
        run_report.add("Result", "FAIL" if failed else "PASS")
        lifecycle = factory.lifecycle_report()
        run_report.add("Scenario stacks", f"{lifecycle['scenario_starts']} starts, {lifecycle['reused_cases']} reused cases")
        run_report.print()

        return 1 if failed else 0


def _configure_report_failed(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--from-run", default=None, help="A results/ run directory name to inspect (default: the most recent run)"
    )
    parser.add_argument("--include-skipped", action="store_true", help="Also list skipped cases, not just failed ones")


def _resolve_run_directory(from_run: str | None) -> Path:
    if from_run:
        candidate = RESULTS_ROOT / from_run
        if not candidate.is_dir():
            raise SystemExit(f"No such run directory: {candidate}")
        return candidate
    # Every `lab run` writes to a directory named "<timestamp>-suites-<selector>"
    # (see handle_run) -- sorted by name, the newest timestamp sorts last.
    candidates = sorted(RESULTS_ROOT.glob("*-suites-*"))
    if not candidates:
        raise SystemExit(f"No runs found under {RESULTS_ROOT}. Run './lab run' first.")
    return candidates[-1]


_CASE_STAMP_LENGTH = len("YYYYmmddTHHMMSS")


def _find_case_artifact_dir(case_id: str, started: str, finished: str) -> Path | None:
    """The folder this run saved for the case (compose-logs.txt, api-trace.json), or None.

    Case folders are named "<time>-<project>" and results/ holds many runs, so only folders created between this
    run's start and end count. A case that failed before its containers started saved none, and an older run's
    folder for the same case would describe a different failure. A case can open its scenario under a suffixed id
    (CWA-S-02 also uses "cwa-s-02-key"); the newest of this run's folders wins.
    """
    needle = f"-{LAB_PROJECT_PREFIX}-{case_id.lower()}-"
    matches = [
        path
        for path in RESULTS_ROOT.glob(f"*-{LAB_PROJECT_PREFIX}-*")
        if path.is_dir() and needle in path.name.lower() and started <= path.name[:_CASE_STAMP_LENGTH] <= finished
    ]
    return max(matches, key=lambda path: path.name, default=None)


def _run_time_window(run_directory: Path, suite_run: dict) -> tuple[str, str]:
    """When a run began and ended, as the second-precision stamps case folder names start with."""
    finished = suite_run.get("completed_at_utc")
    if not finished:
        # Runs recorded before this field existed: their summary was written as they ended.
        written = (run_directory / "results-suite-run.json").stat().st_mtime
        finished = datetime.fromtimestamp(written, UTC).strftime("%Y%m%dT%H%M%S")
    return run_directory.name[:_CASE_STAMP_LENGTH], str(finished)[:_CASE_STAMP_LENGTH]


@registry.command(
    "report failed",
    help="Show just the failed (optionally also skipped) cases from a run, not the full firehose",
    configure=_configure_report_failed,
)
def handle_report_failed(args: argparse.Namespace, config: object) -> int:
    run_directory = _resolve_run_directory(args.from_run)
    suite_run_path = run_directory / "results-suite-run.json"
    if not suite_run_path.is_file():
        raise SystemExit(f"No results-suite-run.json in {run_directory}")
    suite_run = json.loads(suite_run_path.read_text(encoding="utf-8"))

    started, finished = _run_time_window(run_directory, suite_run)

    wanted = {"fail"} | ({"skip"} if args.include_skipped else set())
    found = False
    print(f"Run: {run_directory.name}\n", flush=True)
    for suite_entry in suite_run.get("suites", []):
        suite_name = suite_entry.get("suite")
        if suite_entry.get("setup_error"):
            found = True
            print(f"[{suite_name}] SUITE SETUP FAILED: {suite_entry['setup_error']}")
            continue
        result_path = run_directory / str(suite_entry.get("result", ""))
        if not result_path.is_file():
            continue
        suite_results = json.loads(result_path.read_text(encoding="utf-8"))
        for case in suite_results.get("results", []):
            status = case.get("status")
            if status not in wanted:
                continue
            found = True
            case_id = case.get("name", "?")
            print(f"[{suite_name}] {str(status).upper()} {case_id}: {case.get('message', '')}")
            artifact_dir = _find_case_artifact_dir(case_id, started, finished)
            if artifact_dir is not None:
                print(f"    logs: {artifact_dir}")
            else:
                print("    logs: this run saved none for this case (it may have failed before its containers started)")

    if not found:
        suffix = "" if args.include_skipped else " (pass --include-skipped to also see skips)"
        print(f"No failed cases in this run.{suffix}")
    return 0
