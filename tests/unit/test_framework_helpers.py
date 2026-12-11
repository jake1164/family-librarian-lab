from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "se-lab"))

from agent import compose, http
from agent.fixtures import tls
from family_librarian_lab import clients, commands


def test_protocol_and_compose_mechanisms_are_shared_instead_of_copied():
    assert clients._http is http.request
    assert clients.ensure_sftp_test_keypair.__module__ == "agent.fixtures.ssh"
    assert commands.ProviderStack is compose.Stack
    assert commands._services_from_ps is compose.service_states
    assert commands._running_image_revision is compose.running_image_revision
    assert commands._docker is compose.docker


def test_smtp_tls_keeps_consumer_mount_paths_but_uses_shared_credentials(tmp_path, monkeypatch):
    material = tmp_path / "tls"
    material.mkdir()
    (material / "ca.crt").write_text("lab CA")
    (material / "server.crt").write_text("server certificate")
    certs = tls.TestCertificates(material)
    calls = []
    monkeypatch.setattr(commands, "SMTP_TLS_DIR", material)
    monkeypatch.setattr(commands, "SMTP_CA_BUNDLE_PATH", material / "bundle.pem")
    monkeypatch.setattr(tls, "ensure_test_certificates", lambda *args, **kwargs: calls.append((args, kwargs)) or certs)
    monkeypatch.setattr(tls, "write_image_ca_bundle", lambda *args: calls.append(args))
    values = commands.ensure_smtp_fixture_tls()
    assert (material / "ca.pem").read_text() == "lab CA"
    assert (material / "server.pem").read_text() == "server certificate"
    assert values["SSL_CERT_FILE"] == "/etc/ssl/lab-smtp-ca-bundle.pem"
    assert calls[0][1] == {"names": (clients.SMTP_INTERNAL_HOST,), "ip_addresses": ()}


def test_public_urls_use_the_shared_ipv6_aware_host_formatter(monkeypatch):
    monkeypatch.setenv("LAB_EXTERNAL_HOST", "::1")
    assert commands._public_url({}, 1234, "EXAMPLE_PORT") == "http://[::1]:1234"


def test_full_cleanup_uses_shared_project_boundary_matching_after_provider_stacks(monkeypatch):
    calls = []
    monkeypatch.setattr(commands, "_down_stacks", lambda *_, **kwargs: calls.append(("providers", kwargs)) or [])
    monkeypatch.setattr(commands.lab_common, "compose_down_all", lambda **kwargs: calls.append(("lab", kwargs)) or [])
    commands._down_all_projects({})
    assert calls == [("providers", {"volumes": True}), ("lab", {"remove_volumes": True})]
