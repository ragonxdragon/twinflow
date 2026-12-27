#!/bin/sh
# Start the garage tier, and check that a device reaches the historian and that
# the run it recorded reaches the REST surface.
#
#   sh deploy/garage/make-certs.sh
#   sh deploy/garage/smoke.sh
#
# Every hop is a container on its own segment: a device on `ot`, the broker, and
# the historian on `it`, each under its own certificate. The stack is stopped at
# the end, and its volumes are removed, so run it on a machine with no recorded
# run to keep. It refuses to start when a volume of the stack is already there.
#
# Needs docker with compose, and curl.

set -eu

here=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd) # docs-lint-ok DASH-02 the POSIX end-of-options marker, not a transliterated dash
export TWINFLOW_RUN_ID=garage-smoke
export TWINFLOW_EPOCH=2026-01-01T00:00:00Z

stack() {
  docker compose -f "$here/docker-compose.yaml" "$@"
}

if docker volume inspect twinflow-garage_historian-data >/dev/null 2>&1; then
  echo "BLOCKED: the volume twinflow-garage_historian-data is there, and this script removes it" >&2
  exit 1
fi

finish() {
  code=$?
  if [ "$code" -ne 0 ]; then
    stack ps --all >&2 || true
    stack logs --tail 60 >&2 || true
  fi
  stack down --volumes >/dev/null 2>&1 || true
  exit "$code"
}
trap finish EXIT

# until_true <what is awaited> <command...>
until_true() {
  awaited=$1
  shift
  tries=0
  until "$@"; do
    tries=$((tries + 1))
    if [ "$tries" -ge 60 ]; then
      echo "FAIL: $awaited did not happen in 60 seconds" >&2
      return 1
    fi
    sleep 1
  done
  echo "ok: $awaited"
}

connected() {
  stack logs broker 2>/dev/null | grep -q "New client connected from .* as $1 "
}

ready() {
  curl --silent --fail --output /dev/null http://127.0.0.1:8000/readyz
}

stack up --detach

until_true "the historian holds a session" connected historian

# A birth is not retained, so one published before the historian subscribed is
# not in its run. The devices start again now that it listens.
stack restart device-portal-03 device-temp-01
until_true "portal-03 holds a session" connected portal-03
until_true "temp-01 holds a session" connected temp-01

# A clean stop publishes the device death, and the historian writes on its own.
stack stop device-portal-03 device-temp-01
stack stop historian

stack run --rm --no-deps --no-TTY historian python - <<'PY'
from pathlib import Path

from twinflow.storage.adapters import read_run

run = read_run(Path("/var/lib/twinflow/garage-smoke"))
seen = {event.data["topic"] for event in run.events()}
group = "spBv1.0/twinflow:dc-01:receiving"
wanted = {
    topic
    for name in ("portal-03", "temp-01")
    for topic in (
        f"{group}/NBIRTH/{name}",
        f"{group}/DBIRTH/{name}/{name}",
        f"{group}/DDEATH/{name}/{name}",
    )
}
assert wanted <= seen, f"not recorded: {sorted(wanted - seen)}; recorded: {sorted(seen)}"
print(f"ok: {len(run)} frames recorded, with both births and the death of each device")
PY

# The REST surface reads the volume when it starts.
stack restart api
until_true "the REST surface serves the run" ready
