"""VAL-GATE-DOCSITE-001: the navigation reaches every page, and the built site holds.

The gate is falsified by "one strict-mode build warning, a specification
section absent from the navigation, or one broken link in the built site".

A checker over a site with no broken links reports green whether it works or
parses nothing. So every case of the checker's selftest corpus is parametrized
here by name, and a refusal that stops firing names itself. The navigation is
then checked against the pages on disk, which needs no build. The build itself
is the slow test: it writes the site into a temporary directory in strict mode
and runs the checker over what it wrote, which is what `just docs-build` does.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
GATE = REPO_ROOT / "scripts" / "checks" / "docsite-gate.py"

#: The build of `just docs-build`, with the site written somewhere else.
BUILD = (
    "uv",
    "run",
    "--with",
    "mkdocs-material",
    "--with",
    "pymdown-extensions",
    "mkdocs",
    "build",
    "--strict",
    "--site-dir",
)


def _load():
    """Import the checker by path, because its filename is not an identifier."""
    spec = importlib.util.spec_from_file_location("docsite_gate", GATE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gate = _load()
CONFIG = gate.MKDOCS.read_text(encoding="utf-8")


def _rules(findings: list[str]) -> set[str]:
    return {finding.split()[0] for finding in findings}


@pytest.mark.parametrize(
    ("name", "change", "addition", "rule"),
    gate.SELFTEST_CASES,
    ids=[case[0] for case in gate.SELFTEST_CASES],
)
def test_each_built_site_rule_fires_on_the_site_made_to_break_it(name, change, addition, rule):
    assert _rules(gate.selftest_site(change, addition)) == ({rule} if rule else set()), name


@pytest.mark.parametrize(
    ("name", "config", "pages", "rule"),
    gate.NAV_SELFTEST_CASES,
    ids=[case[0] for case in gate.NAV_SELFTEST_CASES],
)
def test_each_navigation_rule_fires_on_the_navigation_made_to_break_it(name, config, pages, rule):
    assert _rules(gate.selftest_nav(config, pages)) == ({rule} if rule else set()), name


def test_the_selftest_exits_clean():
    assert gate.selftest() == 0


def test_a_finding_names_the_page_and_the_line(tmp_path):
    (tmp_path / "index.html").write_text('<p>ok</p>\n<a href="gone/">x</a>\n', encoding="utf-8")
    assert gate.site_findings(tmp_path) == [
        "SITE-3  index.html:2 points at gone/, which is not built"
    ]


def test_a_link_out_to_another_site_is_not_fetched_and_not_refused(tmp_path):
    (tmp_path / "index.html").write_text(
        '<a href="https://example.test/gone">x</a><a href="mailto:a@example.test">y</a>',
        encoding="utf-8",
    )
    assert gate.site_findings(tmp_path) == []


def test_a_resource_from_the_sites_own_origin_is_not_another_origin(tmp_path):
    (tmp_path / "index.html").write_text(
        '<img src="https://docs.example.test/kit/logo.png">', encoding="utf-8"
    )
    assert gate.site_findings(tmp_path, origin="docs.example.test") == []
    assert _rules(gate.site_findings(tmp_path, origin="other.example.test")) == {"SITE-5"}


# ------------------------------------------------------ this repository's site


def test_the_navigation_reaches_every_page_under_docs():
    """The second clause, without a build: no page is left out and no entry dangles."""
    assert gate.nav_findings(CONFIG, gate.DOCS) == []


def test_every_design_section_is_a_navigation_entry():
    """Named for the clause as the gate words it: every specification section."""
    named = set(gate.nav_pages(CONFIG))
    sections = sorted(path.name for path in (gate.DOCS / "design").glob("*.md"))
    assert sections
    assert [name for name in sections if f"design/{name}" not in named] == []


def test_the_site_is_published_under_the_path_its_absolute_links_use():
    assert gate.base_path(CONFIG) == "/twinflow/"
    assert gate.site_origin(CONFIG) == "ragonxdragon.github.io"


def test_the_theme_is_told_not_to_load_fonts_from_a_font_host():
    """SITE-5 is what catches it in the built site. This is the setting behind it."""
    assert "\n  font: false\n" in CONFIG


def test_a_missing_site_is_reported_and_not_passed(tmp_path, capsys):
    assert gate.main(["--site", str(tmp_path)]) == 1
    assert "no built site" in capsys.readouterr().out


@pytest.mark.slow
def test_the_site_builds_strict_and_the_built_site_is_clean(tmp_path):
    """The gate itself: a strict build with no warning, then the check over it."""
    env = {key: value for key, value in os.environ.items() if key != "VIRTUAL_ENV"}
    env["NO_MKDOCS_2_WARNING"] = "1"
    built = subprocess.run(  # noqa: S603 - fixed argv
        (*BUILD, str(tmp_path / "site")),
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert built.returncode == 0, built.stdout[-2000:] + built.stderr[-2000:]
    assert "WARNING" not in built.stdout + built.stderr

    findings = gate.site_findings(
        tmp_path / "site", base=gate.base_path(CONFIG), origin=gate.site_origin(CONFIG)
    )
    assert findings == []
    assert gate.main(["--site", str(tmp_path / "site")]) == 0
