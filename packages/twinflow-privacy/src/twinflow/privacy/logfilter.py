"""A `logging.Filter` that releases every record through the boundary.

    handler.addFilter(RedactingFilter(boundary))

The record's message is formatted, released to the log sink, and stored back
with its arguments cleared, so a handler that formats again cannot reintroduce
a value from `args`. Exception text is released the same way, because a
traceback that quotes a failing argument is a log line like any other.
"""

from __future__ import annotations

import logging

from twinflow.privacy.boundary import Boundary
from twinflow.privacy.policy import Sink


class RedactingFilter(logging.Filter):
    def __init__(self, boundary: Boundary, name: str = "") -> None:
        super().__init__(name)
        self._boundary = boundary

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = self._boundary.release(record.getMessage(), Sink.log())
        record.args = None
        if record.exc_info and record.exc_info[1] is not None:
            text = logging.Formatter().formatException(record.exc_info)
            record.exc_text = self._boundary.release(text, Sink.log())
            record.exc_info = None
        return True
