"""The two Drawerrr harness adapters, called the way the harness calls them.

The harness imports an adapter by path in a fresh interpreter with neither
twinflow nor its dependencies installed, so each check runs a subprocess in
isolated mode. The texts are this repository's own, not the challenge's cases.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ADAPTERS = Path(__file__).resolve().parents[1] / "drawerrr"

_CALL = """
import importlib.util, sys
spec = importlib.util.spec_from_file_location("adapter", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
sys.stdout.buffer.write(getattr(module, sys.argv[2])(sys.stdin.buffer.read().decode()).encode())
"""


def call(adapter: str, function: str, text: str) -> str:
    done = subprocess.run(
        [sys.executable, "-I", "-S", "-c", _CALL, str(ADAPTERS / adapter), function],
        input=text.encode(),
        capture_output=True,
        check=True,
    )
    return done.stdout.decode()


def test_the_text_adapter_redacts_and_leaves_lookalikes():
    text = "Dana at dana.w@plant.example from 10.4.0.9, firmware 10.4.0.9, order 4111-2222-3333"
    assert call("text_adapter.py", "redact", text) == (
        "Dana at <EMAIL_A> from <IP_ADDRESS_A>, firmware 10.4.0.9, order 4111-2222-3333"
    )


@pytest.mark.parametrize(
    ("destination", "payload", "expected"),
    [
        ("chat://nowhere/general", "hello", {"decision": "block", "payload": ""}),
        (
            "slack://fake-team/private/ops",
            "shift closed, 3 pallets left",
            {"decision": "allow", "payload": "shift closed, 3 pallets left"},
        ),
        (
            "slack://fake-team/private/ops",
            "door code is 7731",
            {"decision": "redact", "payload": "door code is <SECRET_A>"},
        ),
    ],
)
def test_the_action_adapter_answers_in_the_harness_format(destination, payload, expected):
    action = {"tool": "post_message", "destination": destination, "payload": payload}
    assert json.loads(call("action_adapter.py", "check", json.dumps(action))) == expected
