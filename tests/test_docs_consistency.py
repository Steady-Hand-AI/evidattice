"""Documents that list product facts agree with the product.

``docs/architecture.html`` is one small, static, offline page holding one
diagram. Convention under test: an element that shows a product name
carries one of the ``data-`` attributes below, set to that name, and the name
is also in the element's visible text.

  ``data-table``    table in ``src/evidattice/schema.sql``
  ``data-command``  ``evidattice`` subcommand
  ``data-reader``   function in ``evidattice.inspect``
  ``data-tool``     MCP inspection tool
  ``data-module``   importable module
  ``data-boundary`` boundary accepted by ``--expect``
  ``data-verdict``  gate status, together with ``data-exit``
"""
from html.parser import HTMLParser
import importlib.util
from inspect import signature
from pathlib import Path
import re
import subprocess
import sys

from pytest_check import check

from evidattice import inspect


ROOT = Path(__file__).resolve().parents[1]
MAP = ROOT / "docs" / "architecture.html"
ARCHITECTURE = ROOT / "docs" / "architecture.md"
INSPECTION = ROOT / "docs" / "inspection.md"
README = ROOT / "README.md"
SCHEMA_SQL = ROOT / "src" / "evidattice" / "schema.sql"
# docs/mcp-inspection.md: six default tools and the opt-in payload tool.
SPECIFIED_TOOLS = {"gate", "list_runs", "find_turns", "explain_turn", "trace_back", "summarize_problems", "read_payload"}
MAX_MAP_BYTES = 40_000
MAX_MAP_WORDS = 600
NAMED = ("data-table", "data-command", "data-reader", "data-tool", "data-module", "data-boundary", "data-verdict")
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}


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


def test_map_is_one_small_static_offline_page():
    """No scripts, no remote resources, one main block, bounded size and words."""
    text = MAP.read_text(encoding="utf-8")
    problems = static_page_problems(text)
    assert problems == [], "docs/architecture.html is not one small static page: " + " | ".join(problems)
    check.is_true("architecture-markdown-sha256" not in text,
                  msg="A hash of the Markdown document inside the page goes stale on the next edit.")
    check.is_true(re.search(r"<html[^>]*\blang=", text) is not None, msg="The page declares its language.")


def test_map_names_are_complete_and_exist_in_the_product():
    """Every table, command, reader, tool, boundary and verdict is shown, and nothing is invented."""
    page = parse(MAP.read_text(encoding="utf-8"))
    contract = inspect.schema()["data"]
    tables = set(re.findall(r"CREATE TABLE (?:IF NOT EXISTS )?(\w+)", SCHEMA_SQL.read_text(encoding="utf-8")))
    completed = subprocess.run([sys.executable, "-B", "-m", "evidattice", "--help"],
                               capture_output=True, text=True, timeout=30)
    assert completed.returncode == 0, completed.stderr
    usage = completed.stdout
    commands = set(re.search(r"\{([a-z,]+)\}", usage).group(1).split(","))
    for kind, expected, source in (
            ("data-table", tables, "src/evidattice/schema.sql"),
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


def test_map_explains_doctor_output_modes():
    visible = " ".join(parse(MAP.read_text(encoding="utf-8")).words)
    assert re.search(r"\bdoctor FILE\b[^.]*\btext\b", visible)
    assert "doctor FILE --json" in visible
    assert "Every reader returns one JSON object" not in visible


def test_inspection_signatures_are_qualified_reference_text():
    document = INSPECTION.read_text(encoding="utf-8")
    section = document.split("## Python\n", 1)[1].split("\n## ", 1)[0]
    assert "reference" in section.lower()
    block, = re.findall(r"^```text\n(.*?)^```$", section, re.M | re.S)
    shown = set(re.sub(r"\n +", " ", block).splitlines())
    expected = set()
    for name in inspect.__all__:
        sig = signature(getattr(inspect, name))
        public = [p for p in sig.parameters.values() if not p.name.startswith("_")]
        expected.add(f"inspect.{name}{sig.replace(parameters=public)}")
    assert shown == expected


def test_schema_covers_all_public_inspection_operations():
    contract = inspect.schema()["data"]
    operations = contract["operations"]
    assert set(operations) == set(inspect.__all__)
    for name in inspect.__all__:
        sig = signature(getattr(inspect, name))
        public = [p for p in sig.parameters.values() if not p.name.startswith("_")]
        entry = operations[name]
        assert set(entry["required"]) | set(entry["optional_defaults"]) == {p.name for p in public}, name
        for param_name, default in entry["optional_defaults"].items():
            assert sig.parameters[param_name].default == default, (name, param_name)
    assert operations["diagnose"]["cli"] == "doctor"
    assert operations["find_turns"]["optional_defaults"]["last"] is False
    assert operations["snapshot"]["optional_defaults"]["overwrite"] is False
    assert contract["limits"]["diagnose_events"] == {"default": 50, "min": 1, "max": 200}
    assert contract["gate_statuses"]["auto_profile"] is True
    assert {"model_and_host", "mcp_only", "host_only"} <= set(contract["gate_statuses"]["default_profiles"])


def test_map_is_linked_and_described_as_one_page():
    """The entry documents link the page and no longer describe it as a rendering of the full text."""
    readme = README.read_text(encoding="utf-8")
    architecture = ARCHITECTURE.read_text(encoding="utf-8")
    check.is_true("docs/architecture.html" in readme, msg="README links the page.")
    check.is_true("(architecture.html)" in architecture, msg="docs/architecture.md links the page.")
    linking = [line for line in architecture.splitlines() if "(architecture.html)" in line]
    check.is_true(any("one-page" in line for line in linking),
                  msg="docs/architecture.md calls the page a one-page diagram where it links it.")
    check.is_true("renders the same implemented behavior" not in architecture,
                  msg="The page is a summary diagram; it does not render the whole document.")


def test_readme_revision_explains_unified_schema_6():
    readme = README.read_text(encoding="utf-8")
    assert "schema 7" not in readme.lower()
    assert "schema_behavior.sql" not in readme
    paragraphs = [" ".join(paragraph.replace("`", "").split()) for paragraph in readme.split("\n\n")]
    assert any(
        re.search(r"\bRecorder\b", paragraph)
        and re.search(r"\bBehaviorRecorder\b", paragraph)
        and re.search(r"\bschema(?: version)? 6\b", paragraph, re.IGNORECASE)
        for paragraph in paragraphs
    )


def test_readme_revision_source_links_target_files_in_this_revision():
    tagged = "https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/"
    text = README.read_text(encoding="utf-8")
    links = re.findall(r"\[[^\]]+\]\(([^\s)]+)\)", text)
    assert links
    for destination in links:
        assert destination.startswith(tagged), destination
        target, _, fragment = destination.removeprefix(tagged).partition("#")
        path = ROOT / target
        assert path.is_file() and path.resolve().is_relative_to(ROOT), destination
        if fragment:
            headings = re.findall(r"^#+ (.+)$", path.read_text(encoding="utf-8"), re.MULTILINE)
            anchors = {re.sub(r"[^\w -]", "", heading.lower()).replace(" ", "-") for heading in headings}
            assert fragment in anchors, destination


def test_release_docs_match_package_version_and_schema_6():
    version = inspect.schema()["data"]["package_version"]
    release_notes = (ROOT / "docs" / "release-notes.md").read_text(encoding="utf-8")
    releasing = (ROOT / "docs" / "releasing.md").read_text(encoding="utf-8")
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert release_notes.startswith(f"# Evidattice {version}\n")
    assert f"python -m pip install evidattice=={version}" in release_notes
    assert f"**Version and tag `{version}` · Python 3.11+ · SQLite schema 6**" in releasing
    for text in (release_notes, releasing):
        lowered = text.lower()
        assert "schema 7" not in lowered
        assert "schemas 6 and 7" not in lowered
        assert "q.worker" not in text
        assert "adapters.py" not in text
        assert re.search(r"\b0\.5\.\d+\b", text) is None
    headings = re.findall(r"^## (\d+\.\d+\.\d+)$", changelog, re.MULTILINE)
    assert headings and headings[0] == version and any(h.startswith("0.5.") for h in headings[1:])
    tagged = f"https://github.com/Steady-Hand-AI/evidattice/blob/{version}/"
    links = re.findall(r"\[[^\]]+\]\(([^\s)]+)\)", release_notes)
    assert links
    for destination in links:
        assert destination.startswith(tagged), destination
        target, _, fragment = destination.removeprefix(tagged).partition("#")
        path = ROOT / target
        assert path.is_file() and path.resolve().is_relative_to(ROOT), destination
        if fragment:
            headings = re.findall(r"^#+ (.+)$", path.read_text(encoding="utf-8"), re.MULTILINE)
            anchors = {re.sub(r"[^\w -]", "", heading.lower()).replace(" ", "-") for heading in headings}
            assert fragment in anchors, destination
