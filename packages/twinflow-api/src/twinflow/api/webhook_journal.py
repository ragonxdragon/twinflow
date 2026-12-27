"""The file a webhook dispatcher keeps its state in, so a restart loses nothing.

One JSON record on each line, appended and flushed to the disk before the
dispatcher acts on it. The first line names the format. The dispatcher reads
the records back in order when it is built, and that is the whole of recovery.

A process that stops in the middle of an append leaves a last line with no
newline. That record was never acted on, so opening the file cuts it off. A
line that is whole and does not parse is damage of another kind, and it is
refused.

One dispatcher writes one journal. Nothing here locks the file against a
second one. The file grows with every try and is never compacted.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from twinflow.schemas import canonical_bytes

_HEADER = {"kind": "webhook_journal", "version": 1}


class WebhookJournalError(ValueError):
    """A journal file this release cannot read."""


class WebhookJournal:
    """An append-only file of records, each on the disk before `append` returns."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._records: list[dict[str, Any]] = []
        whole = b""
        if path.exists():
            content = path.read_bytes()
            whole = content[: content.rfind(b"\n") + 1]
            if len(whole) < len(content):
                with path.open("r+b") as file:
                    file.truncate(len(whole))
                    os.fsync(file.fileno())
        if not whole:
            self.append(_HEADER)
            return
        lines = [self._parse(line, at) for at, line in enumerate(whole.splitlines(), start=1)]
        if lines[0] != _HEADER:
            raise WebhookJournalError(f"{path} does not start as a version 1 webhook journal")
        self._records = lines[1:]

    def _parse(self, line: bytes, at: int) -> dict[str, Any]:
        try:
            record = json.loads(line)
        except ValueError:
            record = None
        if not isinstance(record, dict) or "kind" not in record:
            raise WebhookJournalError(f"line {at} of {self._path} is not a journal record")
        return record

    @property
    def records(self) -> tuple[dict[str, Any], ...]:
        """The records the file held when it was opened."""
        return tuple(self._records)

    def append(self, record: Mapping[str, Any]) -> None:
        """Write one record, and return once it is on the disk."""
        with self._path.open("ab") as file:
            file.write(canonical_bytes(dict(record)) + b"\n")
            file.flush()
            os.fsync(file.fileno())


__all__ = ["WebhookJournal", "WebhookJournalError"]
