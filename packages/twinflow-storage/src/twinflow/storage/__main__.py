"""The process entry point behind the historian service of the garage tier.

    python -m twinflow.storage --run-id garage-001

`deploy/garage/docker-compose.yaml` names this command once and passes its
settings as environment, so every flag reads its default from there.

WHAT THIS PROCESS RECORDS

Every frame the broker delivers on the Sparkplug namespace, as one event per
frame, appended to a `Historian` and written to `--historian-root` when the
process is stopped. The `api` service reads the same volume back with
`read_run`, so a run recorded here is a run the dashboard can serve.

The payload is recorded as the bytes that crossed the wire, base64 encoded,
rather than decoded. Decoding a Sparkplug payload is `twinflow.sensors`'
knowledge, and rule A1.2 keeps the two domain packages independent. A historian
that stores what it received is also the one a later decoder can be checked
against: nothing about the frame was interpreted on the way in.

WHAT THE SNAPSHOT IS BUILT FROM

The profile this process was started with. `config_hash` is the profile's
bytes, `schema_snapshot_hash` the facility schema it validated against, and
`faults_hash` the empty catalog, because the garage tier injects no fault. The
seed and tick rate come out of the profile, so two historians started on one
profile record runs whose snapshots agree.

The clock is a `SimClock` that is never advanced. The devices publish their
births at sim instant zero on a clock of their own, and the historian records
them at the instant it reads. Advancing a clock from the wall here would put the
machine into the arrival record of every event, which doctrine D-01 forbids.
"""

from __future__ import annotations

import argparse
import base64
import os
import platform
import signal
import threading
from datetime import UTC, datetime, timedelta
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from types import FrameType
from typing import Any

from twinflow.config import FACILITY_SCHEMA, load_facility
from twinflow.kernel import Clock, Frame, Network, SimClock
from twinflow.schemas import Envelope, digest_hex
from twinflow.storage.adapters import write_run
from twinflow.storage.historian import ConfigSnapshot, Historian

#: The Sparkplug B namespace, all of it. The historian is the one subscriber
#: that wants every group, every node, and every message type.
SPARKPLUG_FILTER = "spBv1.0/#"

#: The producer role the recorded frames carry. Every frame on the Sparkplug
#: namespace was published by a device agent, and the envelope schema fixes the
#: producer set, so the role is the publisher's and the historian only stamps
#: the dense sequence doctrine D-07 asks of it.
PRODUCER_ID = "device-agent"

#: The client identity the broker's access control list names.
IDENTITY = "historian"

EVENT_TYPE = "twinflow.uns.frame_received"
EVENT_SOURCE = "/twinflow/garage/historian"

DEFAULT_PROFILE = "/etc/twinflow/facility.yaml"
DEFAULT_BROKER_URL = "mqtts://broker:8884"
DEFAULT_CERT_DIR = "/etc/twinflow/certs"
DEFAULT_ROOT = "/var/lib/twinflow"
DEFAULT_RUN_ID = "garage-001"

#: The CloudEvents `time` attribute is the declared epoch plus sim time, the
#: same derivation the scripted demo uses, so no wall-clock read reaches a log.
EPOCH = datetime(2026, 1, 1, tzinfo=UTC)

#: The distributions whose versions the sidecar records.
_PACKAGES = ("twinflow-config", "twinflow-kernel", "twinflow-schemas", "twinflow-storage")


class ConfigurationError(ValueError):
    """A setting this process cannot start without, named rather than guessed."""


def _schemas_root() -> Path:
    # packages/twinflow-storage/src/twinflow/storage/__main__.py -> repo root
    return Path(__file__).resolve().parents[5] / "schemas"


def snapshot_for(profile: Path, *, run_id: str, schemas_root: Path | None = None) -> ConfigSnapshot:
    """The hashed core of doctrine D-01 for a run recorded off one profile."""
    document, _ = load_facility(profile, schemas_root=schemas_root)
    run = document["run"]
    schema = (schemas_root or _schemas_root()) / FACILITY_SCHEMA
    tick_hz = int(run["tick_hz"])
    return ConfigSnapshot(
        run_id=run_id,
        seed=int(run["seed"]),
        replication_index=0,
        mode="production",
        config_hash=digest_hex(profile.read_bytes(), person=b"twinflow-conf", size=32),
        schema_snapshot_hash=digest_hex(schema.read_bytes(), person=b"twinflow-schm", size=32),
        faults_hash=digest_hex(b"[]", person=b"twinflow-flts", size=32),
        profile=profile.name,
        scenario=None,
        tick_hz=tick_hz,
        horizon_ticks=int(run["horizon_seconds"]) * tick_hz,
        warmup_ticks=0,
    )


class Recorder:
    """Turns delivered frames into envelopes and appends them, one producer.

    The network thread calls `record` and the main thread calls `close`, so a
    lock keeps an append from landing after the seal.
    """

    def __init__(self, historian: Historian, clock: Clock) -> None:
        self._historian = historian
        self._clock = clock
        self._seq = 0
        self._lock = threading.Lock()
        self._closed = False

    @property
    def historian(self) -> Historian:
        return self._historian

    def envelope(self, frame: Frame) -> Envelope:
        run_id = self._historian.snapshot.run_id
        sim_ts = int(self._clock.now())
        data: dict[str, Any] = {
            "topic": frame.topic,
            "payload_b64": base64.b64encode(frame.payload).decode("ascii"),
            "qos": frame.qos,
            "retain": frame.retain,
        }
        return Envelope(
            specversion="1.0",
            id=f"{run_id}-{PRODUCER_ID}-{self._seq}",
            source=EVENT_SOURCE,
            type=EVENT_TYPE,
            time=EPOCH + timedelta(seconds=sim_ts / self._historian.snapshot.tick_hz),
            datacontenttype="application/json",
            dataschema="twinflow:schemas/envelope/v1.json",
            subject=frame.topic,
            twinflowsimts=str(sim_ts),
            twinflowrunid=run_id,
            twinflowproducerid=PRODUCER_ID,
            twinflowseq=str(self._seq),
            data=data,
        )

    def record(self, frame: Frame) -> None:
        with self._lock:
            if self._closed:
                return
            self._historian.append(self.envelope(frame))
            self._seq += 1

    def close(self, root: Path, *, started: datetime | None, finished: datetime | None) -> Path:
        """Seal the log and write the run directory the `api` service reads."""
        with self._lock:
            self._closed = True
            provenance = self._historian.seal(
                started_wall_utc=started,
                finished_wall_utc=finished,
                host=platform.node(),
                packages=_package_versions(),
            )
            return write_run(self._historian, provenance, root)


def _package_versions() -> dict[str, str]:
    found: dict[str, str] = {}
    for name in _PACKAGES:
        try:
            found[name] = version(name)
        except PackageNotFoundError:
            continue
    return found


def listen(recorder: Recorder, network: Network, identity: str) -> None:
    """Connect as the historian identity and subscribe to the whole namespace."""
    network.connect(identity)
    network.subscribe(SPARKPLUG_FILTER, recorder.record)


def parse_broker(url: str) -> tuple[str, int]:
    """The host and port of an `mqtts://host:port` broker address."""
    scheme, _, rest = url.partition("://")
    if scheme != "mqtts":
        raise ConfigurationError(
            f"--broker-url is an mqtts address, got {url!r}. The broker demands a client "
            f"certificate, and a plain listener would present the historian's identity "
            f"in the clear"
        )
    host, _, port = rest.partition(":")
    if not host or not port.isdigit():
        raise ConfigurationError(f"--broker-url names no host and port: {url!r}")
    return host, int(port)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="twinflow.storage", description="Record the UNS into a run directory."
    )
    env = os.environ.get
    parser.add_argument("--run-id", default=env("TWINFLOW_RUN_ID", DEFAULT_RUN_ID))
    parser.add_argument("--profile", default=env("TWINFLOW_PROFILE", DEFAULT_PROFILE))
    parser.add_argument("--broker-url", default=env("TWINFLOW_BROKER_URL", DEFAULT_BROKER_URL))
    parser.add_argument("--cert-dir", default=env("TWINFLOW_CERT_DIR", DEFAULT_CERT_DIR))
    parser.add_argument("--historian-root", default=env("TWINFLOW_HISTORIAN_ROOT", DEFAULT_ROOT))
    parser.add_argument(
        "--identity",
        default=env("TWINFLOW_IDENTITY", IDENTITY),
        help="the client identity, which the broker matches to its access control list",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    from twinflow.kernel.mqtt import MqttNetwork, TlsFiles

    args = build_parser().parse_args(argv)
    host, port = parse_broker(args.broker_url)
    clock = SimClock()
    snapshot = snapshot_for(Path(args.profile), run_id=args.run_id)
    recorder = Recorder(Historian(clock=clock, snapshot=snapshot), clock)

    certs = Path(args.cert_dir)
    network = MqttNetwork(
        host=host,
        port=port,
        tls=TlsFiles(
            ca_certs=certs / "ca.pem", certfile=certs / "cert.pem", keyfile=certs / "key.pem"
        ),
    )

    # Wall time is read for the sidecar and nowhere else. D-01 puts it there.
    started = datetime.now(UTC)  # nondeterminism-ok: provenance sidecar only
    listen(recorder, network, args.identity)

    stopping = threading.Event()

    def stop(_signum: int, _frame: FrameType | None) -> None:
        stopping.set()

    for received in (signal.SIGTERM, signal.SIGINT):
        signal.signal(received, stop)
    stopping.wait()

    network.disconnect()
    finished = datetime.now(UTC)  # nondeterminism-ok: provenance sidecar only
    recorder.close(Path(args.historian_root), started=started, finished=finished)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
