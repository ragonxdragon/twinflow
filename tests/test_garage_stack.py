"""The garage tier's parts against each other: certificates, access rules, and processes.

Each part passes its own tests with a name in it that another part spells
differently. These tests take the name from the process that uses it, and look
for it in the file that supplies it. `deploy/garage/smoke.sh` starts the
containers and is the test of the whole.
"""

from __future__ import annotations

import os
import shutil
import ssl
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

import twinflow.kernel.mqtt as kernel_mqtt
import twinflow.sensors.__main__ as device_agent
import twinflow.storage.__main__ as historian
from twinflow.kernel import Frame, InMemoryBus, SimClock
from twinflow.kernel.mqtt import TlsFiles, tls_context

GARAGE = Path(__file__).resolve().parents[1] / "deploy" / "garage"
COMPOSE = yaml.safe_load((GARAGE / "docker-compose.yaml").read_text(encoding="utf-8"))
DEVICES = sorted(
    service["environment"]["TWINFLOW_EQUIPMENT"]
    for service in COMPOSE["services"].values()
    if service["labels"]["com.twinflow.role"] == "device"
)

needs_openssl = pytest.mark.skipif(
    shutil.which("sh") is None or shutil.which("openssl") is None,
    reason="make-certs.sh runs under sh and calls openssl",
)


def _grants(user: str, access: str) -> set[str]:
    """The topics the access control list gives `user` for `access`."""
    found: set[str] = set()
    current = None
    for line in (GARAGE / "mosquitto" / "acl").read_text(encoding="utf-8").splitlines():
        words = line.split()
        if words[:1] == ["user"]:
            current = words[1]
        elif words[:2] == ["topic", access] and current == user:
            found.add(words[2])
    return found


def test_the_compose_file_has_devices_to_check():
    assert DEVICES == ["portal-03", "temp-01"]


@pytest.mark.parametrize("equipment", DEVICES)
def test_the_broker_lets_a_device_publish_every_frame_it_sends(equipment: str):
    """The will counts. Mosquitto drops a frame with no grant and reports nothing."""
    bus = InMemoryBus()
    seen: list[Frame] = []
    listener = bus.client()
    listener.connect("listener")
    listener.subscribe("#", seen.append)
    args = device_agent.build_parser().parse_args(["--equipment", equipment])

    for ending in ("farewell", "drop"):
        session = device_agent.build_session(equipment, group_id=args.group_id, clock=SimClock())
        network = bus.client()
        device_agent.announce(session, network, equipment)
        if ending == "drop":
            network.drop()
        else:
            device_agent.farewell(session, network, equipment)

    sent = {frame.topic for frame in seen}
    assert {topic.split("/")[2] for topic in sent} == {"NBIRTH", "DBIRTH", "DDEATH", "NDEATH"}
    assert sent <= _grants(equipment, "write")


def test_no_device_may_publish_as_another():
    portal, temp = (_grants(equipment, "write") for equipment in DEVICES)
    assert portal and temp and not portal & temp


def test_the_historian_may_read_what_it_subscribes_to():
    assert historian.SPARKPLUG_FILTER in _grants(historian.IDENTITY, "read")


def _issue(directory: Path) -> Path:
    shutil.copy(GARAGE / "make-certs.sh", directory)
    subprocess.run(
        ["sh", "make-certs.sh"], cwd=directory, check=True, capture_output=True, timeout=300
    )
    return directory / "certs"


@pytest.fixture(scope="module")
def issued(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _issue(tmp_path_factory.mktemp("garage"))


class _Opened(Exception):
    """Raised in place of connecting, with the files the process opened."""


def _refuse_to_connect(**settings: Any) -> None:
    raise _Opened(settings["tls"])


def _files_opened(monkeypatch: pytest.MonkeyPatch, process: Any, argv: list[str]) -> TlsFiles:
    monkeypatch.setattr(kernel_mqtt, "MqttNetwork", _refuse_to_connect)
    monkeypatch.setattr(device_agent, "MqttNetwork", _refuse_to_connect)
    with pytest.raises(_Opened) as opened:
        process.main(argv)
    return opened.value.args[0]


def _handshake(client: ssl.SSLContext, server: ssl.SSLContext) -> dict[str, Any]:
    """Shake hands in memory, and return the certificate the server saw."""
    to_client, to_server = ssl.MemoryBIO(), ssl.MemoryBIO()
    near = client.wrap_bio(to_client, to_server, server_hostname="broker")
    far = server.wrap_bio(to_server, to_client, server_side=True)
    waiting = [near, far]
    for _ in range(10):
        for side in list(waiting):
            try:
                side.do_handshake()
            except ssl.SSLWantReadError:
                continue
            waiting.remove(side)
    assert not waiting
    return dict(far.getpeercert() or {})


@needs_openssl
@pytest.mark.parametrize("identity", [*DEVICES, historian.IDENTITY])
def test_a_process_and_the_broker_accept_each_other(
    identity: str, issued: Path, monkeypatch: pytest.MonkeyPatch
):
    """With the files each side opens, under the strict check Python 3.13 turned on."""
    certs = ["--cert-dir", str(issued / identity)]
    if identity == historian.IDENTITY:
        profile = GARAGE.parents[1] / "profiles" / "micro_fulfillment.yaml"
        files = _files_opened(monkeypatch, historian, [*certs, "--profile", str(profile)])
    else:
        files = _files_opened(monkeypatch, device_agent, [*certs, "--equipment", identity])

    broker = issued / "broker"
    server = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH, cafile=str(broker / "ca.crt"))
    server.load_cert_chain(broker / "broker.crt", broker / "broker.key")
    server.verify_mode = ssl.CERT_REQUIRED
    client = tls_context(files)
    for context in (server, client):
        context.verify_flags |= ssl.VERIFY_X509_STRICT

    seen = _handshake(client, server)

    names = {key: value for part in seen["subject"] for key, value in part}
    assert names["commonName"] == identity


@needs_openssl
@pytest.mark.skipif(os.name == "nt", reason="Windows has no file mode to read")
def test_a_container_user_can_read_a_key_and_another_host_user_cannot(issued: Path):
    assert issued.stat().st_mode & 0o077 == 0
    assert (issued / "ca").stat().st_mode & 0o077 == 0
    for identity in ("broker", *DEVICES, historian.IDENTITY):
        assert (issued / identity).stat().st_mode & 0o005 == 0o005
        for path in (issued / identity).iterdir():
            assert path.stat().st_mode & 0o004, path


@needs_openssl
def test_a_ca_with_no_key_usage_is_replaced(tmp_path: Path):
    certs = _issue(tmp_path)
    old = certs / "ca" / "ca.crt"
    kept = old.read_bytes()
    subprocess.run(["sh", "make-certs.sh"], cwd=tmp_path, check=True, capture_output=True)
    assert old.read_bytes() == kept

    environment = {**os.environ, "MSYS2_ARG_CONV_EXCL": "/CN="}
    bare = ["openssl", "req", "-x509", "-key", "ca.key", "-out", "ca.crt", "-subj", "/CN=old"]
    subprocess.run(bare, cwd=certs / "ca", check=True, capture_output=True, env=environment)
    bare_ca = old.read_bytes()
    subprocess.run(["sh", "make-certs.sh"], cwd=tmp_path, check=True, capture_output=True)
    assert old.read_bytes() != bare_ca
