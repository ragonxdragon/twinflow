#!/usr/bin/env python3
"""VAL-GATE-DOCSITE-001: the documentation site, checked as it was built.

    SITE-1  a page under docs/ that the navigation does not reach
    SITE-2  a navigation entry that names no page
    SITE-3  a link, image, stylesheet, or script that resolves to no built file
    SITE-4  a fragment that names no id in the page it points at
    SITE-5  a page that loads a stylesheet, script, font, or image from another
            origin

The gate has three clauses. The strict build is `mkdocs build --strict`, which
`just docs-build` runs first and which fails on its own warning. This file is
the other two: every page reachable from the navigation, and the link check
over the built site.

WHY THE BUILT SITE AND NOT THE SOURCE
-------------------------------------
scripts/checks/link-gate.py already checks every relative link in the Markdown.
It cannot see what the build adds: the theme's stylesheets and scripts, the
table of contents, the previous and next links, the 404 page with its absolute
paths, and the slug mkdocs gives each heading. A source link to a heading can
be right by link-gate's reading and still miss the id the theme rendered. So
the HTML is parsed and each reference is resolved against the files the build
wrote, spelled the way the build spelled them. The lookup is in a listing and
not on the file system, because the published site is case-sensitive and a
Windows or macOS checkout is not.

WHAT IS OUT OF SCOPE
--------------------
A link a reader follows to another site is somebody else's uptime, and a gate
that fetches URLs fails on a network and not on a defect. SITE-5 is the other
direction and is in scope: a resource the page itself loads from another
origin. mkdocs.yml says the site ships no third-party fonts and can be hosted
behind a firewall, and a stylesheet link to a font host is how that stops
being true with nothing failing. The check reads HTML attributes. A script
that fetches something at run time is not visible to it.

Usage:

    python scripts/checks/docsite-gate.py              the navigation and ./site
    python scripts/checks/docsite-gate.py --site DIR   a site built elsewhere
    python scripts/checks/docsite-gate.py --selftest   prove each refusal fires

The selftest is the point of doctrine D-12. A checker over a site with no
broken links reports the same green whether it works or parses nothing, so
each rule is fired on a site built to break it and a clean site is checked for
silence.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import posixpath
import re
import sys
import tempfile
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

for _stream in (sys.stdout, sys.stderr):
    if isinstance(_stream, io.TextIOWrapper):
        # reconfigure raises on an encoding this platform lacks.
        with contextlib.suppress(ValueError):
            _stream.reconfigure(encoding="utf-8")

REPO_ROOT = Path(__file__).resolve().parents[2]
MKDOCS = REPO_ROOT / "mkdocs.yml"
DOCS = REPO_ROOT / "docs"
SITE = REPO_ROOT / "site"

#: One navigation entry: an optional title, then a page.
NAV_ENTRY = re.compile(r"^\s*-\s+(?:.*:\s+)?(\S+\.md)\s*$")

SITE_URL = re.compile(r"^site_url:\s*(\S+)\s*$", re.MULTILINE)

#: The attributes that name another resource, by tag.
REFERENCES = {
    "a": "href",
    "iframe": "src",
    "img": "src",
    "link": "href",
    "script": "src",
    "source": "src",
}

#: The `rel` values under which a `link` element makes the browser fetch its
#: target, or open a connection to it. `canonical` and `alternate` name a page
#: and fetch nothing.
FETCHING_RELS = frozenset(
    {"dns-prefetch", "icon", "modulepreload", "preconnect", "prefetch", "preload", "stylesheet"}
)

#: The tags whose reference is fetched when the page loads, whatever their rel.
FETCHING_TAGS = frozenset({"iframe", "img", "script", "source"})


class Reference:
    """One attribute of one element that names another resource."""

    __slots__ = ("fetched", "line", "target")

    def __init__(self, target: str, line: int, *, fetched: bool) -> None:
        self.target = target
        self.line = line
        self.fetched = fetched


class _Page(HTMLParser):
    """The ids a page defines and the references it makes."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.ids: set[str] = set()
        self.references: list[Reference] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        found = {name: value for name, value in attrs if value is not None}
        if "id" in found:
            self.ids.add(found["id"])
        if tag == "a" and "name" in found:
            self.ids.add(found["name"])
        target = found.get(REFERENCES.get(tag, ""))
        if not target:
            return
        rels = set(found.get("rel", "").lower().split())
        fetched = tag in FETCHING_TAGS or (tag == "link" and bool(rels & FETCHING_RELS))
        self.references.append(Reference(target, self.getpos()[0], fetched=fetched))


def read_page(path: Path) -> _Page:
    page = _Page()
    page.feed(path.read_text(encoding="utf-8", errors="replace"))
    page.close()
    return page


# ------------------------------------------------------------ the navigation


def nav_pages(config: str) -> list[str]:
    """Every page the `nav` block of an mkdocs configuration names, in order."""
    pages: list[str] = []
    inside = False
    for line in config.splitlines():
        if line.startswith("nav:"):
            inside = True
        elif inside and line[:1] not in ("", " ", "#"):
            break
        elif inside and (entry := NAV_ENTRY.match(line)):
            pages.append(entry.group(1))
    return pages


def nav_findings(config: str, docs: Path) -> list[str]:
    """SITE-1 and SITE-2: the navigation against the pages on disk."""
    named = nav_pages(config)
    on_disk = sorted(path.relative_to(docs).as_posix() for path in docs.rglob("*.md"))
    findings = [
        f"SITE-1  docs/{page} is reached from no navigation entry"
        for page in on_disk
        if page not in named
    ]
    findings += [
        f"SITE-2  the navigation names {page}, and docs/ has no such page"
        for page in named
        if page not in on_disk
    ]
    return findings


# ------------------------------------------------------------- the built site


def base_path(config: str) -> str:
    """The path the site is published under, from `site_url`, with both slashes."""
    declared = SITE_URL.search(config)
    path = urlsplit(declared.group(1)).path if declared else "/"
    return "/" + path.strip("/") + "/" if path.strip("/") else "/"


def site_origin(config: str) -> str:
    declared = SITE_URL.search(config)
    return urlsplit(declared.group(1)).netloc if declared else ""


def _resolve(page: str, path: str, base: str, files: frozenset[str]) -> str | None:
    """The built file a path names from a page, or None when it names none."""
    if not path:
        return page
    if path.startswith("/"):
        if path.startswith(base):
            path = path[len(base) :]
        elif path + "/" == base:
            path = ""
        else:
            return None
        target = posixpath.normpath(path) if path else "."
    else:
        target = posixpath.normpath(posixpath.join(posixpath.dirname(page), path))
    if target.startswith(".."):
        return None
    if target == ".":
        target = "index.html"
    if target in files:
        return target
    index = f"{target}/index.html"
    return index if index in files else None


def site_findings(site: Path, *, base: str = "/", origin: str = "") -> list[str]:
    """SITE-3, SITE-4, and SITE-5 over every HTML page under `site`."""
    files = frozenset(
        path.relative_to(site).as_posix() for path in site.rglob("*") if path.is_file()
    )
    pages = {name: read_page(site / name) for name in sorted(files) if name.endswith(".html")}
    findings: list[str] = []

    for name, page in pages.items():
        for reference in page.references:
            where = f"{name}:{reference.line}"
            parts = urlsplit(reference.target)
            if parts.scheme in ("http", "https") or (not parts.scheme and parts.netloc):
                if reference.fetched and parts.netloc != origin:
                    findings.append(f"SITE-5  {where} loads {reference.target} from another origin")
                continue
            if parts.scheme:
                continue
            target = _resolve(name, unquote(parts.path), base, files)
            if target is None:
                findings.append(f"SITE-3  {where} points at {reference.target}, which is not built")
                continue
            fragment = unquote(parts.fragment)
            if fragment and target in pages and fragment not in pages[target].ids:
                findings.append(
                    f"SITE-4  {where} points at #{fragment}, and {target} has no such id"
                )
    return findings


# ----------------------------------------------------------------- selftest

_CLEAN = {
    "index.html": '<h1 id="top">Home</h1><a href="design/">design</a>'
    '<a href="design/#scope">scope</a><link rel="stylesheet" href="assets/site.css">'
    '<a href="https://example.test/elsewhere">out</a>'
    '<link rel="canonical" href="https://docs.example.test/kit/">',
    "design/index.html": '<h2 id="scope">Scope</h2><a href="..">home</a><a href="../#top">top</a>'
    '<img src="../assets/plan.png"><a href="#scope">here</a>',
    "404.html": '<link rel="stylesheet" href="/kit/assets/site.css"><a href="/kit/">home</a>',
    "assets/site.css": "",
    "assets/plan.png": "",
}

#: Each case: a name, the file to change in the clean site, what to append to
#: it, and the rule that has to fire. None means the clean site, which is silent.
SELFTEST_CASES: tuple[tuple[str, str | None, str, str | None], ...] = (
    ("a clean site is silent", None, "", None),
    ("a link to a page that is not built", "index.html", '<a href="missing/">x</a>', "SITE-3"),
    ("a stylesheet that is not built", "index.html", '<link href="assets/gone.css">', "SITE-3"),
    (
        "an image spelled in another case",
        "design/index.html",
        '<img src="../assets/Plan.png">',
        "SITE-3",
    ),
    ("an absolute path outside the site", "404.html", '<a href="/other/">x</a>', "SITE-3"),
    ("a link that climbs out of the site", "index.html", '<a href="../up/">x</a>', "SITE-3"),
    ("a fragment the target page lacks", "index.html", '<a href="design/#goals">x</a>', "SITE-4"),
    ("a fragment this page lacks", "design/index.html", '<a href="#goals">x</a>', "SITE-4"),
    (
        "a stylesheet from a font host",
        "index.html",
        '<link rel="stylesheet" href="https://fonts.example.test/css">',
        "SITE-5",
    ),
    (
        "a connection opened to another origin",
        "index.html",
        '<link rel="preconnect" href="https://fonts.example.test">',
        "SITE-5",
    ),
    (
        "a script from another origin",
        "index.html",
        '<script src="//cdn.example.test/a.js"></script>',
        "SITE-5",
    ),
)

NAV_SELFTEST_CASES: tuple[tuple[str, str, tuple[str, ...], str | None], ...] = (
    (
        "a navigation that reaches every page",
        "nav:\n  - Home: index.md\n  - A:\n      - a/b.md\n",
        ("index.md", "a/b.md"),
        None,
    ),
    ("a page no entry reaches", "nav:\n  - Home: index.md\n", ("index.md", "a/b.md"), "SITE-1"),
    (
        "an entry that names no page",
        "nav:\n  - Home: index.md\n  - Gone: gone.md\n",
        ("index.md",),
        "SITE-2",
    ),
    (
        "an entry after the block is not navigation",
        "nav:\n  - Home: index.md\nextra:\n  - Gone: gone.md\n",
        ("index.md",),
        None,
    ),
)


def selftest_site(change: str | None, addition: str) -> list[str]:
    """The findings on the clean fixture site with one file extended."""
    with tempfile.TemporaryDirectory(prefix="twinflow-docsite-") as tmp:
        root = Path(tmp)
        for name, body in _CLEAN.items():
            target = root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(body + (addition if name == change else ""), encoding="utf-8")
        return site_findings(root, base="/kit/", origin="docs.example.test")


def selftest_nav(config: str, pages: tuple[str, ...]) -> list[str]:
    """The findings of one navigation against a docs tree holding `pages`."""
    with tempfile.TemporaryDirectory(prefix="twinflow-docsite-") as tmp:
        root = Path(tmp)
        for name in pages:
            target = root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("# page\n", encoding="utf-8")
        return nav_findings(config, root)


def _judged(name: str, findings: list[str], rule: str | None) -> bool:
    fired = {finding.split()[0] for finding in findings}
    if fired == ({rule} if rule else set()):
        return True
    print(f"[docsite-gate] SELFTEST FAIL: {name}: expected {rule or 'silence'}, got {findings}")
    return False


def selftest() -> int:
    results = [
        _judged(name, selftest_site(change, addition), rule)
        for name, change, addition, rule in SELFTEST_CASES
    ]
    results += [
        _judged(name, selftest_nav(config, pages), rule)
        for name, config, pages, rule in NAV_SELFTEST_CASES
    ]
    if not all(results):
        return 1
    print(f"[docsite-gate] selftest: {len(results)} cases, every refusal fires")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--site", type=Path, default=SITE, help="the built site to check")
    parser.add_argument("--selftest", action="store_true", help="prove the refusals fire")
    args = parser.parse_args(argv)

    if args.selftest:
        return selftest()

    config = MKDOCS.read_text(encoding="utf-8")
    findings = nav_findings(config, DOCS)
    if not (args.site / "index.html").is_file():
        print(f"[docsite-gate] no built site at {args.site}; run `just docs-build`")
        return 1
    findings += site_findings(args.site, base=base_path(config), origin=site_origin(config))

    for finding in findings:
        print(f"[docsite-gate] {finding}")
    if findings:
        print(f"[docsite-gate] FAIL: {len(findings)} finding(s)")
        return 1
    pages = sum(1 for _ in args.site.rglob("*.html"))
    print(f"[docsite-gate] clean: {len(nav_pages(config))} navigation entries, {pages} built pages")
    return 0


if __name__ == "__main__":
    sys.exit(main())
