"""The chart of a curve, as an SVG file written with the standard library.

Two panels share the device counts. The upper one is the rate, offered and
achieved. The lower one is the latency on a log scale, with the limit the knee
is read at. The two never share an axis, because one with two scales can be made
to show any crossing.

Colors are from the Okabe-Ito set, which stays apart under the common forms of
color blindness, and each line is named at its end as well.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from html import escape
from typing import Literal

from twinflow.loadtest.report import CRITERIA, P99_LIMIT_MS, ScalingReport

Theme = Literal["light", "dark"]
THEMES: tuple[Theme, ...] = ("light", "dark")

_INK = {
    "light": {
        "surface": "#ffffff",
        "text": "#1f2328",
        "quiet": "#59636e",
        "grid": "#d9dee3",
        "first": "#0072b2",
        "second": "#d55e00",
    },
    "dark": {
        "surface": "#0d1117",
        "text": "#e6edf3",
        "quiet": "#9198a1",
        "grid": "#30363d",
        "first": "#56b4e9",
        "second": "#e69f00",
    },
}

_WIDTH, _HEIGHT = 760, 560
_LEFT, _RIGHT = 72, 640
_UPPER, _LOWER = (92, 272), (340, 500)


def _steps(top: float) -> list[float]:
    """Round values from zero to at least `top`, in four or five steps."""
    raw = top / 4
    size = 10.0 ** math.floor(math.log10(raw))
    step = next(size * factor for factor in (1, 2, 2.5, 5, 10) if size * factor >= raw)
    return [step * index for index in range(math.ceil(top / step - 1e-9) + 1)]


def _spread(ends: Sequence[float], gap: float = 15.0) -> list[float]:
    """Move labels down until each is `gap` below the one above it."""
    placed: dict[int, float] = {}
    last = -math.inf
    for index in sorted(range(len(ends)), key=lambda each: ends[each]):
        last = max(ends[index], last + gap)
        placed[index] = last
    return [placed[index] for index in range(len(ends))]


def scaling_chart(report: ScalingReport, *, theme: Theme = "light") -> str:
    """The SVG text of one curve. The same curve and theme give the same text."""
    ink = _INK[theme]
    samples = report.samples
    counts = [float(sample.device_count) for sample in samples]
    across = _steps(counts[-1])

    def x(value: float) -> float:
        return _LEFT + (_RIGHT - _LEFT) * value / across[-1]

    parts: list[str] = []

    def text(
        left: float, top: float, words: str, *, color: str = "quiet", anchor: str = "start",
        size: int = 12, weight: int = 400,
    ) -> None:  # fmt: skip
        parts.append(
            f'<text x="{left:.1f}" y="{top:.1f}" fill="{ink[color]}" font-size="{size}" '
            f'font-weight="{weight}" text-anchor="{anchor}">{escape(words)}</text>'
        )

    def rule(x1: float, y1: float, x2: float, y2: float, color: str, dash: str = "") -> None:
        dashed = f' stroke-dasharray="{dash}"' if dash else ""
        parts.append(
            f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
            f'stroke="{ink[color]}" stroke-width="1"{dashed}/>'
        )

    def panel(
        lines: Sequence[tuple[str, str, Sequence[float]]],
        y: Callable[[float], float],
        ticks: Sequence[float],
    ) -> None:
        for tick in ticks:
            rule(_LEFT, y(tick), _RIGHT, y(tick), "grid")
            text(_LEFT - 8, y(tick) + 4, f"{tick:,g}", anchor="end")
        labels = _spread([y(values[-1]) for _, _, values in lines])
        for (name, color, values), at in zip(lines, labels, strict=True):
            points = " ".join(
                f"{x(count):.1f},{y(value):.1f}"
                for count, value in zip(counts, values, strict=True)
            )
            dash = ' stroke-dasharray="6 4"' if color == "quiet" else ""
            parts.append(
                f'<polyline points="{points}" fill="none" stroke="{ink[color]}" '
                f'stroke-width="2" stroke-linejoin="round"{dash}/>'
            )
            if color != "quiet":
                parts.extend(
                    f'<circle cx="{x(count):.1f}" cy="{y(value):.1f}" r="4" '
                    f'fill="{ink[color]}" stroke="{ink["surface"]}" stroke-width="2"/>'
                    for count, value in zip(counts, values, strict=True)
                )
            text(x(counts[-1]) + 10, at + 4, name, color="text")

    # The rates, from zero.
    rates = _steps(max(sample.offered_eps for sample in samples))
    top, bottom = _UPPER
    panel(
        (
            ("offered", "quiet", [sample.offered_eps for sample in samples]),
            ("stored", "first", [sample.achieved_eps for sample in samples]),
        ),
        lambda value: bottom - (bottom - top) * value / rates[-1],
        rates,
    )
    text(_LEFT, top - 14, "Messages a second", color="text", size=13, weight=600)

    # The latencies, in whole decades around every value and the limit.
    seen = [
        value for each in samples for value in (each.e2e_latency_ms_p50, each.e2e_latency_ms_p99)
    ]
    low = math.floor(math.log10(max(min(seen), 1e-3)))
    high = math.ceil(math.log10(max(*seen, P99_LIMIT_MS)))
    floor, ceiling = _LOWER[1], _LOWER[0]

    def decade(value: float) -> float:
        share = (math.log10(max(value, 10.0**low)) - low) / (high - low)
        return floor - (floor - ceiling) * share

    panel(
        (
            ("p50", "first", [sample.e2e_latency_ms_p50 for sample in samples]),
            ("p99", "second", [sample.e2e_latency_ms_p99 for sample in samples]),
        ),
        decade,
        [10.0**power for power in range(low, high + 1)],
    )
    rule(_LEFT, decade(P99_LIMIT_MS), _RIGHT, decade(P99_LIMIT_MS), "text", "2 3")
    text(_LEFT + 6, decade(P99_LIMIT_MS) - 6, f"limit for p99, {P99_LIMIT_MS:,g} ms")
    text(
        _LEFT, ceiling - 14, "Latency in ms, from due to stored, log scale",
        color="text", size=13, weight=600,
    )  # fmt: skip

    for tick in across:
        text(x(tick), floor + 18, f"{tick:,g}", anchor="middle")
    text((_LEFT + _RIGHT) / 2, floor + 40, "Devices", color="text", anchor="middle")

    knees = [knee.device_count for name in CRITERIA if (knee := report.knee(name)) is not None]
    if knees:
        at = x(min(knees))
        rule(at, _UPPER[0], at, _UPPER[1], "text", "2 3")
        rule(at, _LOWER[0], at, _LOWER[1], "text", "2 3")
        text(at - 6, _UPPER[0] + 12, f"knee, {min(knees):,}", color="text", anchor="end")
        headline = f"The knee is at {min(knees):,} devices"
    else:
        headline = f"No knee up to {samples[-1].device_count:,} devices"
    hardware = report.hardware
    text(_LEFT, 28, headline, color="text", size=17, weight=600)
    text(
        _LEFT, 48,
        f"{report.source} on {hardware.cpu_class}, {hardware.logical_cores} threads, "
        f"{hardware.ram_gb} GB; {report.topology}",
    )  # fmt: skip

    return "\n".join(
        (
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {_WIDTH} {_HEIGHT}" '
            f'width="{_WIDTH}" height="{_HEIGHT}" role="img" '
            f'aria-label="{escape(headline, quote=True)}" '
            f'font-family="system-ui, -apple-system, Segoe UI, sans-serif">',
            f'<rect width="{_WIDTH}" height="{_HEIGHT}" fill="{ink["surface"]}"/>',
            *parts,
            "</svg>\n",
        )
    )


__all__ = ["THEMES", "Theme", "scaling_chart"]
