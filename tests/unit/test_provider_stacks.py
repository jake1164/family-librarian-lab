"""Unit coverage for providers deployed as Compose projects of their own (``stacks``)."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "se-lab"))

from family_librarian_lab import commands  # noqa: E402

GATEWAY = commands.ProviderStack("lab-gateway", "external-providers/gateway.yaml")
ONE = commands.ProviderStack("lab-one", "external-providers/one.yaml")
TWO = commands.ProviderStack("lab-two", "external-providers/two.yaml")


def _provider(name: str, *stacks: commands.ProviderStack, **extra) -> commands.ProviderConfig:
    return commands.ProviderConfig(
        name=name, compose_file=None, internal_url=f"http://{name}", app_service=f"{name}-app",
        stacks=stacks, **extra,
    )


def _registry(monkeypatch: pytest.MonkeyPatch, *entries: dict) -> None:
    monkeypatch.setattr(commands.lab_common, "load_local_registry", lambda _name: {"providers": list(entries)})


def _entry(**extra) -> dict:
    return {"name": "one", "internal_url": "http://host:1", "app_service": "one-app", **extra}


def test_registry_reads_stacks_and_needs_no_overlay_with_them(monkeypatch: pytest.MonkeyPatch):
    _registry(monkeypatch, _entry(stacks=[
        {"project": "lab-gateway", "compose_file": "external-providers/gateway.yaml"},
        {"project": "lab-one", "compose_file": "external-providers/one.yaml"},
    ]))
    provider = commands._load_provider_registry()["one"]
    assert provider.stacks == (GATEWAY, ONE)
    assert provider.compose_file is None
    assert commands._provider_compose_files([provider]) == []
    assert commands._app_project(provider, "lab") == "lab-one"


@pytest.mark.parametrize("extra", [{}, {"stacks": [{"project": "lab-one"}]}])
def test_registry_requires_an_overlay_or_complete_stacks(monkeypatch: pytest.MonkeyPatch, extra: dict):
    _registry(monkeypatch, _entry(**extra))
    with pytest.raises(SystemExit):
        commands._load_provider_registry()


def test_registry_rejects_an_invalid_project_name(monkeypatch: pytest.MonkeyPatch):
    _registry(monkeypatch, _entry(stacks=[{"project": "Not Valid", "compose_file": "x.yaml"}]))
    with pytest.raises(SystemExit):
        commands._load_provider_registry()


def test_shared_stack_is_listed_once_and_must_agree_on_its_file():
    assert commands._provider_stacks([_provider("one", GATEWAY, ONE), _provider("two", GATEWAY, TWO)]) == [
        GATEWAY, ONE, TWO,
    ]
    conflicting = _provider("two", commands.ProviderStack("lab-gateway", "other.yaml"), TWO)
    with pytest.raises(SystemExit):
        commands._provider_stacks([_provider("one", GATEWAY, ONE), conflicting])


class _FakeStacks:
    """Container ids per project; ``up`` replaces the ids of the projects named in ``recreates``."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, containers: dict[str, set[str]], recreates: set[str]):
        self.containers, self.recreates, self.calls = containers, recreates, []
        monkeypatch.setattr(
            commands, "_stack_container_ids", lambda stack: frozenset(self.containers.get(stack.project, ())),
        )
        monkeypatch.setattr(commands, "_run_stack_or_exit", self._run)

    def _run(self, _values, stack, *arguments):
        self.calls.append((stack.project, arguments))
        if arguments[0] == "down":
            self.containers.pop(stack.project, None)
        elif stack.project in self.recreates or "--force-recreate" in arguments or stack.project not in self.containers:
            self.containers[stack.project] = {f"{stack.project}-{len(self.calls)}"}

    def forced(self) -> list[str]:
        return [project for project, arguments in self.calls if "--force-recreate" in arguments]


def test_up_keeps_dependents_when_their_base_is_unchanged(monkeypatch: pytest.MonkeyPatch):
    fake = _FakeStacks(monkeypatch, {"lab-gateway": {"a"}, "lab-one": {"b"}}, recreates=set())
    commands._up_stacks({}, [_provider("one", GATEWAY, ONE)])
    assert [project for project, _ in fake.calls] == ["lab-gateway", "lab-one"]
    assert fake.forced() == []


def test_up_recreates_running_dependents_after_their_base_changes(monkeypatch: pytest.MonkeyPatch):
    fake = _FakeStacks(monkeypatch, {"lab-gateway": {"a"}, "lab-one": {"b"}, "lab-two": {"c"}}, recreates={"lab-gateway"})
    commands._up_stacks({}, [_provider("one", GATEWAY, ONE), _provider("two", GATEWAY, TWO)])
    assert fake.forced() == ["lab-one", "lab-two"]


def test_a_new_dependent_does_not_force_the_others(monkeypatch: pytest.MonkeyPatch):
    fake = _FakeStacks(monkeypatch, {"lab-gateway": {"a"}, "lab-two": {"c"}}, recreates=set())
    commands._up_stacks({}, [_provider("one", GATEWAY, ONE), _provider("two", GATEWAY, TWO)])
    assert fake.forced() == []


def test_replacing_a_shared_base_also_recreates_running_stacks_of_providers_not_selected(
    monkeypatch: pytest.MonkeyPatch,
):
    one, two = _provider("one", GATEWAY, ONE), _provider("two", GATEWAY, TWO)
    fake = _FakeStacks(monkeypatch, {"lab-gateway": {"a"}, "lab-one": {"b"}, "lab-two": {"c"}}, recreates={"lab-gateway"})
    commands._up_stacks({}, [one], [one, two])
    assert fake.forced() == ["lab-one", "lab-two"]


def test_a_stack_that_is_not_running_is_not_started_for_an_unselected_provider(monkeypatch: pytest.MonkeyPatch):
    one, two = _provider("one", GATEWAY, ONE), _provider("two", GATEWAY, TWO)
    fake = _FakeStacks(monkeypatch, {"lab-gateway": {"a"}, "lab-one": {"b"}}, recreates={"lab-gateway"})
    commands._up_stacks({}, [one], [one, two])
    assert [project for project, _ in fake.calls] == ["lab-gateway", "lab-one"]


def test_restart_recreates_the_base_and_every_running_stack_built_on_it(monkeypatch: pytest.MonkeyPatch):
    one, two = _provider("one", GATEWAY, ONE), _provider("two", GATEWAY, TWO)
    fake = _FakeStacks(monkeypatch, {"lab-gateway": {"a"}, "lab-one": {"b"}, "lab-two": {"c"}}, recreates=set())
    monkeypatch.setattr(commands, "_require_provider", lambda _name: one)
    monkeypatch.setattr(commands, "_load_provider_registry", lambda: {"one": one, "two": two})
    monkeypatch.setattr(commands, "_load_lab_env", lambda: {})
    monkeypatch.setattr(commands.lab_common, "project_name", lambda: "lab")
    assert commands.handle_restart_external_provider(SimpleNamespace(ep="one"), None) == 0
    assert fake.forced() == ["lab-gateway", "lab-one", "lab-two"]

    fake.calls.clear()
    del fake.containers["lab-two"]
    assert commands.handle_restart_external_provider(SimpleNamespace(ep="one"), None) == 0
    assert fake.forced() == ["lab-gateway", "lab-one"]


@pytest.mark.parametrize("volumes", [False, True])
def test_down_stops_running_stacks_dependents_first(monkeypatch: pytest.MonkeyPatch, volumes: bool):
    fake = _FakeStacks(monkeypatch, {"lab-gateway": {"a"}, "lab-one": {"b"}}, recreates=set())
    monkeypatch.setattr(
        commands, "_load_provider_registry",
        lambda: {"one": _provider("one", GATEWAY, ONE), "two": _provider("two", GATEWAY, TWO)},
    )
    assert commands._down_stacks({}, volumes=volumes) == ["lab-one", "lab-gateway"]
    assert all(("--volumes" in arguments) is volumes for _, arguments in fake.calls)


def test_status_reads_a_stack_provider_from_its_own_stacks(monkeypatch: pytest.MonkeyPatch):
    provider = _provider("one", GATEWAY, ONE, vpn_service="vpn", companion_services=["one-dl"])
    monkeypatch.setattr(commands, "_load_provider_registry", lambda: {"one": provider})
    running = {"state": "running"}
    stacks = {"lab-gateway": {"vpn": running}, "lab-one": {"one-app": running, "one-dl": running}}
    assert commands._status_provider_lines({"compose_services": {}}, stacks)[1] == "  one: running -- http://one"
    del stacks["lab-gateway"]["vpn"]
    assert "degraded (not running: vpn)" in commands._status_provider_lines({"compose_services": {}}, stacks)[1]


def test_stack_commands_use_the_stack_file_and_project(monkeypatch: pytest.MonkeyPatch):
    seen: dict[str, object] = {}

    def run(command, **_kwargs):
        seen["command"] = command
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(commands.subprocess, "run", run)
    monkeypatch.setattr(commands.lab_common, "active_dashboard", lambda: None)
    commands._stack_compose({}, ONE, "up", "--wait")
    command = seen["command"]
    assert command[command.index("--project-name") + 1] == "lab-one"
    assert command[command.index("--file") + 1] == str(commands.REPO_ROOT / ONE.compose_file)
    assert command.count("--file") == 1 and "--profile" not in command
    assert str(commands.COMPOSE_FILE) not in command
