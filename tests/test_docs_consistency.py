"""Acceptance: documents that list product facts agree with the product.

Reviewer-prepared checks.

* ``docs/testing.md`` prints the two test selections that ``tools/ci.sh`` runs.
* ``docs/architecture.html`` is one small, static, offline page holding one
  diagram. Map convention under test: an element that shows a product name
  carries one of the ``data-`` attributes below, set to that name, and the
  name is also in the element's visible text.

  ``data-table``    table in ``sql/schema.sql``
  ``data-command``  ``evidattice`` subcommand
  ``data-reader``   function in ``evidattice.inspect``
  ``data-tool``     MCP inspection tool
  ``data-module``   importable module
  ``data-boundary`` boundary accepted by ``--expect``
  ``data-verdict``  gate status, together with ``data-exit``
"""
from html.parser import HTMLParser
import importlib.util
from pathlib import Path
import re
import subprocess
import sys

from pytest_check import check

from evidattice import inspect

if sys.flags.optimize:
    raise RuntimeError("Acceptance checks must not run with Python assertions disabled.")

ROOT = Path(__file__).resolve().parents[1]
TESTING = ROOT / "docs" / "testing.md"
CI = ROOT / "tools" / "ci.sh"
MAP = ROOT / "docs" / "architecture.html"
ARCHITECTURE = ROOT / "docs" / "architecture.md"
README = ROOT / "README.md"
SCHEMA_SQL = ROOT / "sql" / "schema.sql"
# docs/mcp-inspection.md: five default metadata tools and the opt-in payload tool.
SPECIFIED_TOOLS = {"list_runs", "find_turns", "explain_turn", "trace_back", "summarize_problems", "read_payload"}
MAX_MAP_BYTES = 40_000
MAX_MAP_WORDS = 600
NAMED = ("data-table", "data-command", "data-reader", "data-tool", "data-module", "data-boundary", "data-verdict")
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
MODULE = re.compile(r"tests/test_\w+\.py")
FENCE = re.compile(r"^```([A-Za-z0-9_-]*)[^\n]*\n(.*?)^```[ \t]*$", re.S | re.M)


def ci_selections(script):
    """The core and integration module lists, in the order the script defines them."""
    return [MODULE.findall(body) for body in re.findall(r"^\s*tests=\((.*?)^\s*\)", script, re.S | re.M)]


def section(text, number):
    """Body of the numbered second-level section of the testing document."""
    match = re.search(rf"^## {number}\. .*?(?=^## |\Z)", text, re.S | re.M)
    return match.group(0) if match else ""


def documented_selection(text, number):
    """Modules of the first pytest command inside one numbered section."""
    for language, body in FENCE.findall(section(text, number)):
        if language == "sh" and "-m pytest" in body:
            return MODULE.findall(body[body.index("-m pytest"):])
    return []


def stated_counts(text):
    """Every 'N-module' statement about the core and the integration selection."""
    core = [int(n) for n in re.findall(r"(\d+)-module (?:SDK-free|core) suite", text)]
    integration = [int(n) for n in re.findall(r"(\d+)-module (?:main )?integration (?:selection|suite)", text)]
    return core, integration


def selection_problems(script, document):
    problems = []
    lists = ci_selections(script)
    if len(lists) != 2:
        return ["tools/ci.sh no longer defines exactly two tests=( ... ) lists"]
    counts = stated_counts(document)
    for name, number, selected, stated in (("core", 1, lists[0], counts[0]), ("integration", 2, lists[1], counts[1])):
        shown = documented_selection(document, number)
        if len(set(selected)) != len(selected) or len(set(shown)) != len(shown):
            problems.append(name + ": a module is listed twice")
        missing, extra = sorted(set(selected) - set(shown)), sorted(set(shown) - set(selected))
        if missing:
            problems.append(name + ": run by tools/ci.sh but not shown in docs/testing.md: " + ", ".join(missing))
        if extra:
            problems.append(name + ": shown in docs/testing.md but not run by tools/ci.sh: " + ", ".join(extra))
        if not stated or any(count != len(selected) for count in stated):
            problems.append(name + ": docs/testing.md states " + str(stated) + " modules; tools/ci.sh runs "
                            + str(len(selected)))
    return problems


class Page(HTMLParser):
    """Tags, visible words and the text inside each element that carries a naming attribute."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tags, self.attributes, self.words, self.named = [], [], [], []
        self._stack, self._hidden = [], 0

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        self.attributes.extend(attrs)
        if tag in VOID:
            return
        entry = None
        for key, value in attrs:
            if key in NAMED:
                entry = {"kind": key, "name": value or "", "attrs": dict(attrs), "text": []}
                self.named.append(entry)
        self._stack.append((tag, entry))
        if tag in ("style", "script", "title"):
            self._hidden += 1

    def handle_startendtag(self, tag, attrs):
        self.tags.append(tag)
        self.attributes.extend(attrs)

    def handle_endtag(self, tag):
        while self._stack:
            open_tag, _ = self._stack.pop()
            if open_tag in ("style", "script", "title"):
                self._hidden -= 1
            if open_tag == tag:
                break

    def handle_data(self, data):
        if self._hidden:
            return
        self.words.extend(data.split())
        for _, entry in self._stack:
            if entry is not None:
                entry["text"].append(data)


def parse(text):
    page = Page()
    page.feed(text)
    page.close()
    return page


def names(page, kind):
    return {entry["name"] for entry in page.named if entry["kind"] == kind}


def static_page_problems(text):
    """Reasons why a page is not one small, static, offline page with one diagram."""
    page = parse(text)
    problems = []
    if len(text.encode("utf-8")) > MAX_MAP_BYTES:
        problems.append("larger than " + str(MAX_MAP_BYTES) + " bytes")
    if len(page.words) > MAX_MAP_WORDS:
        problems.append("more than " + str(MAX_MAP_WORDS) + " visible words")
    for tag in ("script", "link", "img", "iframe", "object", "embed", "video", "audio", "details", "nav", "table"):
        if tag in page.tags:
            problems.append("contains <" + tag + ">")
    for tag in ("main", "h1"):
        if page.tags.count(tag) != 1:
            problems.append("needs exactly one <" + tag + ">")
    if any(key.startswith("on") for key, _ in page.attributes):
        problems.append("contains an event-handler attribute")
    lowered = text.lower()
    for token in ("http://", "https://", "url(", "@import", "@font-face", "javascript:"):
        if token in lowered:
            problems.append("contains " + token)
    if not any(key == "name" and value == "viewport" for key, value in page.attributes):
        problems.append("has no viewport meta element")
    return problems


def test_control_selection_check_reports_a_module_missing_from_the_document():
    script = "if core; then\n    tests=(\n        tests/test_a.py tests/test_b.py\n    )\nelse\n    tests=(\n        tests/test_c.py\n    )\nfi\n"
    stale = ("## 1. Core\nThe **1-module SDK-free suite**.\n```sh\npython -m pytest tests/test_a.py\n```\n"
             "## 2. SDK\nThe **1-module integration selection**.\n```sh\npython -m pytest tests/test_c.py\n```\n")
    current = stale.replace("1-module SDK-free", "2-module SDK-free").replace("tests/test_a.py", "tests/test_a.py tests/test_b.py")
    assert any("tests/test_b.py" in problem for problem in selection_problems(script, stale)), \
        "The control document omits a module and must be reported."
    assert selection_problems(script, current) == [], "The control document that matches the script must pass."


def test_control_page_check_reports_scripts_remote_resources_and_size():
    good = ('<!doctype html><html lang="en"><head><meta name="viewport" content="width=device-width">'
            "<title>t</title></head><body><main><h1>Map</h1><p>one diagram</p></main></body></html>")
    assert static_page_problems(good) == [], "The minimal control page must pass."
    bad = good.replace("<p>one diagram</p>", '<script>x()</script><img src="https://example.invalid/a.png">'
                       + "<p>" + "word " * (MAX_MAP_WORDS + 1) + "</p>")
    problems = " | ".join(static_page_problems(bad))
    for expected in ("<script>", "<img>", "https://", "visible words"):
        assert expected in problems, "The control page defect must be reported: " + expected


def test_testing_document_shows_the_selections_that_ci_runs():
    """AR-AUD-01: docs/testing.md lists and counts the modules tools/ci.sh runs."""
    problems = selection_problems(CI.read_text(encoding="utf-8"), TESTING.read_text(encoding="utf-8"))
    assert problems == [], "docs/testing.md and tools/ci.sh disagree: " + " | ".join(problems)


def test_map_is_one_small_static_offline_page():
    """AR-MAP-01 and AR-MAP-02: no scripts, no remote resources, one main block, bounded size and words."""
    text = MAP.read_text(encoding="utf-8")
    problems = static_page_problems(text)
    assert problems == [], "docs/architecture.html is not one small static page: " + " | ".join(problems)
    check.is_true("architecture-markdown-sha256" not in text,
                  msg="A hash of the Markdown document inside the page goes stale on the next edit.")
    check.is_true(re.search(r"<html[^>]*\blang=", text) is not None, msg="The page declares its language.")


def test_map_names_are_complete_and_exist_in_the_product():
    """AR-MAP-03: every table, command, reader, tool, boundary and verdict is shown, and nothing is invented."""
    page = parse(MAP.read_text(encoding="utf-8"))
    contract = inspect.schema()["data"]
    tables = set(re.findall(r"CREATE TABLE (?:IF NOT EXISTS )?(\w+)", SCHEMA_SQL.read_text(encoding="utf-8")))
    usage = subprocess.run([sys.executable, "-I", "-B", "-m", "evidattice", "--help"],
                           capture_output=True, text=True, timeout=30).stdout
    commands = set(re.search(r"\{([a-z,]+)\}", usage).group(1).split(","))
    for kind, expected, source in (
            ("data-table", tables, "sql/schema.sql"),
            ("data-command", commands, "evidattice --help"),
            ("data-reader", set(inspect.__all__), "evidattice.inspect.__all__"),
            ("data-tool", SPECIFIED_TOOLS, "docs/mcp-inspection.md"),
            ("data-boundary", set(contract["expect_boundaries"]), "the inspection contract"),
            ("data-verdict", set(contract["gate_statuses"]["values"]), "the inspection contract")):
        shown = names(page, kind)
        check.equal(shown, expected, msg=kind + " names must equal " + source + ": missing "
                    + str(sorted(expected - shown)) + ", unknown " + str(sorted(shown - expected)))
    for entry in page.named:
        text = " ".join("".join(entry["text"]).split())
        check.is_true(entry["name"].lower() in text.lower(),
                      msg=entry["kind"] + "=" + entry["name"] + " must also be visible in its element.")
        if entry["kind"] == "data-module":
            check.is_true(importlib.util.find_spec(entry["name"]) is not None,
                          msg="Module shown on the map must be importable: " + entry["name"])
        if entry["kind"] == "data-verdict":
            check.equal(entry["attrs"].get("data-exit"), str(contract["gate_statuses"]["exits"].get(entry["name"])),
                        msg="The exit code shown for verdict " + entry["name"] + " must match the contract.")
            check.is_true(str(entry["attrs"].get("data-exit")) in text,
                          msg="The exit code of verdict " + entry["name"] + " must be visible.")
    check.is_true(names(page, "data-module"), msg="The map names at least one importable module.")
    version = [value for key, value in page.attributes if key == "data-schema-version"]
    check.equal(version, [str(contract["database_schema_version"])],
                msg="The map states the recording schema version once, equal to the installed contract.")


def test_map_is_linked_and_described_as_one_page():
    """AR-MAP-04: the entry documents link the page and no longer describe it as a rendering of the full text."""
    readme = README.read_text(encoding="utf-8")
    architecture = ARCHITECTURE.read_text(encoding="utf-8")
    check.is_true("docs/architecture.html" in readme, msg="README links the page.")
    check.is_true("(architecture.html)" in architecture, msg="docs/architecture.md links the page.")
    linking = [line for line in architecture.splitlines() if "(architecture.html)" in line]
    check.is_true(any("one-page" in line for line in linking),
                  msg="docs/architecture.md calls the page a one-page diagram where it links it.")
    check.is_true("renders the same implemented behavior" not in architecture,
                  msg="The page is a summary diagram; it does not render the whole document.")
