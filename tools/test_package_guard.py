"""Exercise real clean artifacts and disposable, deliberately invalid neighbors."""
import importlib.util
import base64
import binascii
import csv
from email.parser import BytesParser
import hashlib
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import unittest
import warnings
import zipfile

spec = importlib.util.spec_from_file_location("check_package", Path(__file__).with_name("check_package.py"))
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


class PackageGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = Path(os.environ["EVIDATTICE_GUARD_SOURCE"]).resolve()
        cls.wheel = Path(os.environ["EVIDATTICE_GUARD_WHEEL"]).resolve()
        cls.sdist = Path(os.environ["EVIDATTICE_GUARD_SDIST"]).resolve()
        for path in (cls.source, cls.wheel, cls.sdist):
            if not path.exists():
                raise RuntimeError("real clean source/wheel/sdist required")
        cls.version = tomllib.loads((cls.source / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
        cls.sdist_prefix = f"evidattice-{cls.version}/"

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="evidattice-guard-")
        self.addCleanup(self.temporary.cleanup)
        self.work = Path(self.temporary.name)
        self.assertFalse(self.work.is_relative_to(self.source))

    def source_copy(self):
        return Path(shutil.copytree(self.source, self.work / "source"))

    def wheel_copy(self, *, additions=(), replacement=None, drop=None, update_record=False):
        target = self.work / "changed.whl"
        with zipfile.ZipFile(self.wheel) as original, zipfile.ZipFile(target, "w") as changed:
            contents = {}
            for entry in original.infolist():
                if entry.filename != drop:
                    data = original.read(entry)
                    if replacement and entry.filename == replacement[0]:
                        data = replacement[1]
                    contents[entry.filename] = (entry, data)
            if update_record:
                record = next(name for name in contents if name.endswith("/RECORD"))
                output = io.StringIO(newline="")
                writer = csv.writer(output)
                for name, (_, data) in contents.items():
                    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
                    writer.writerow((name, "" if name == record else "sha256=" + digest,
                                     "" if name == record else len(data)))
                contents[record] = (contents[record][0], output.getvalue().encode())
            for entry, data in contents.values():
                changed.writestr(entry, data)
            for name, data in additions:
                changed.writestr(name, data)
        return target

    def sdist_copy(self, *, addition=None, replacement=None, replacements=None, drop=None):
        target = self.work / "changed.tar.gz"
        replacements = dict(replacements or {})
        if replacement:
            replacements[replacement[0]] = replacement[1]
        with tarfile.open(self.sdist) as original, tarfile.open(target, "w:gz") as changed:
            for entry in original:
                if entry.name == drop:
                    continue
                data = original.extractfile(entry).read() if entry.isfile() else None
                if entry.name in replacements:
                    data = replacements[entry.name]
                    entry.size = len(data)
                changed.addfile(entry, io.BytesIO(data) if data is not None else None)
            if addition:
                entry, data = addition
                changed.addfile(entry, io.BytesIO(data) if data is not None else None)
        return target

    def test_real_clean_source_wheel_and_sdist(self):
        result = guard.check(self.source, self.wheel, self.sdist)
        self.assertEqual(result["status"], "PASS")
        wheel_members = {entry["path"] for entry in result["wheel"]["members"]}
        self.assertIn("evidattice/__init__.py", wheel_members)
        self.assertIn("evidattice/py.typed", wheel_members)
        self.assertIn("evidattice/schema.sql", wheel_members)
        sdist_members = {entry["path"] for entry in result["sdist"]["members"]}
        self.assertIn(self.sdist_prefix + "pyproject.toml", sdist_members)
        self.assertIn(self.sdist_prefix + "src/evidattice/schema.sql", sdist_members)
        self.assertNotIn(self.sdist_prefix + "setup.py", sdist_members)
        self.assertNotIn(self.sdist_prefix + "tools/public_files.txt", sdist_members)
        self.assertFalse(any(name.startswith(self.sdist_prefix + "sql/schema") for name in sdist_members))

    def test_unlisted_source_files_are_rejected(self):
        source = self.source_copy()
        for name in ("PLAN.md", "TASK.md", "evidence/raw.json", "data.sqlite", "nested.zip", ".env"):
            with self.subTest(name=name):
                path = source / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("synthetic fixture\n")
                with self.assertRaisesRegex(guard.Rejected, "forbidden"):
                    guard.check(source)
                path.unlink()
                if path.parent.name == "evidence":
                    path.parent.rmdir()
        notes = source / "docs/notes.md"
        notes.write_text("# Notes\n\nOrdinary public documentation.\n")
        self.assertEqual(guard.check(source)["status"], "PASS")

    def test_forbidden_name_cannot_be_admitted_by_inventory(self):
        source = self.source_copy()
        (source / "TASK.md").write_text("synthetic task\n")
        with self.assertRaisesRegex(guard.Rejected, "forbidden member"):
            guard.check(source)
        (source / "TASK.md").unlink()
        (source / "sql/schema.sql").write_text("select 1;\n")
        with self.assertRaisesRegex(guard.Rejected, "duplicate schema"):
            guard.check(source)

    def test_missing_source_file(self):
        source = self.source_copy()
        notice = (source / "NOTICE").read_bytes()
        (source / "NOTICE").unlink()
        with self.assertRaisesRegex(guard.Rejected, "missing required source file"):
            guard.check(source)
        (source / "NOTICE").write_bytes(notice)
        (source / "src/evidattice/schema.sql").unlink()
        with self.assertRaisesRegex(guard.Rejected, "missing canonical schema"):
            guard.check(source)

    def test_source_symlink_is_rejected(self):
        source = self.source_copy()
        (source / "README.md").unlink()
        (source / "README.md").symlink_to(self.source / "README.md")
        with self.assertRaisesRegex(guard.Rejected, "source link"):
            guard.check(source)

    def test_specific_content_is_rejected_without_echoing_it(self):
        source = self.source_copy()
        examples = [
            "/" + "Users/synthetic-person/private/notes",
            "/" + "Volumes/synthetic-disk/private/notes",
            "-----BEGIN " + "PRIVATE KEY-----",
            "ghp_" + "a" * 36,
            "AKIA" + "A" * 16,
            "sk-proj-" + "z" * 40,
        ]
        for value in examples:
            with self.subTest(kind=value[:3]):
                (source / "README.md").write_text(value)
                with self.assertRaisesRegex(guard.Rejected, "value omitted") as caught:
                    guard.check(source)
                self.assertNotIn(value, str(caught.exception))
        completed = subprocess.run([sys.executable, "-I", "-B", str(Path(guard.__file__)),
                                    "--source", str(source)], capture_output=True, text=True)
        self.assertEqual(completed.returncode, 1)
        self.assertIn("value omitted", completed.stdout)
        self.assertNotIn(examples[-1], completed.stdout + completed.stderr)

    def test_ordinary_security_documentation_is_valid(self):
        source = self.source_copy()
        with (source / "README.md").open("a") as output:
            output.write("\nDo not record passwords, tokens or secrets. Use an API key from your environment.\n")
        self.assertEqual(guard.check(source)["status"], "PASS")

    def test_unexpected_wheel_member(self):
        for name in ("evidattice/extra.py", "mcp_flightrecorder/__init__.py"):
            with self.subTest(name=name):
                wheel = self.wheel_copy(additions=[(name, b"pass\n")])
                with self.assertRaisesRegex(guard.Rejected, "wheel inventory differs"):
                    guard.check(self.source, wheel)

    def packaged_schemas(self):
        schemas = sorted(p.name for p in (self.source / "src/evidattice").glob("*.sql"))
        self.assertIn("schema.sql", schemas)
        return schemas

    def test_missing_wheel_schema(self):
        for filename in self.packaged_schemas():
            name = f"evidattice/{filename}"
            with self.subTest(name=name):
                wheel = self.wheel_copy(drop=name, update_record=True)
                with self.assertRaisesRegex(guard.Rejected, "wheel inventory differs"):
                    guard.check(self.source, wheel)

    def test_wheel_content_cannot_diverge_from_source(self):
        for filename in self.packaged_schemas():
            name = f"evidattice/{filename}"
            with self.subTest(name=name):
                wheel = self.wheel_copy(replacement=(name, b"select 1;\n"), update_record=True)
                self.assert_valid_record(wheel)
                with self.assertRaisesRegex(guard.Rejected, "wheel content differs"):
                    guard.check(self.source, wheel)

    def test_sdist_behavior_schema_must_match_source(self):
        for filename in self.packaged_schemas():
            rel = f"src/evidattice/{filename}"
            name = self.sdist_prefix + rel
            with self.subTest(name=rel):
                missing = self.sdist_copy(drop=name)
                with self.assertRaisesRegex(guard.Rejected, "sdist inventory differs"):
                    guard.check(self.source, sdist=missing)
                changed = self.sdist_copy(replacement=(name, b"select 1;\n"))
                with self.assertRaisesRegex(guard.Rejected, f"sdist content differs from source: {rel}"):
                    guard.check(self.source, sdist=changed)

    def test_check_entrypoints_accepts_declared_pytest11_and_rejects_undeclared(self):
        base = b"[console_scripts]\nevidattice = evidattice.cli:main\n"
        with_pytest11 = base + b"\n[pytest11]\nevidattice = evidattice.pytest_scope\n"
        declared = {"entry-points": {"pytest11": {"evidattice": "evidattice.pytest_scope"}}}
        guard.check_entrypoints(base, {})
        guard.check_entrypoints(with_pytest11, declared)
        with self.assertRaisesRegex(guard.Rejected, "incorrect CLI entrypoints"):
            guard.check_entrypoints(with_pytest11, {})
        with self.assertRaisesRegex(guard.Rejected, "incorrect CLI entrypoints"):
            guard.check_entrypoints(base, declared)
        with self.assertRaisesRegex(guard.Rejected, "incorrect CLI entrypoints"):
            guard.check_entrypoints(base + b"fr = evidattice.cli:main\n", {})
        with self.assertRaisesRegex(guard.Rejected, "incorrect CLI entrypoints"):
            guard.check_entrypoints(
                with_pytest11.replace(b"evidattice.pytest_scope", b"evidattice.other"), declared
            )

    def test_wheel_metadata_and_record_are_checked(self):
        with zipfile.ZipFile(self.wheel) as archive:
            metadata = next(n for n in archive.namelist() if n.endswith("/METADATA"))
            record = next(n for n in archive.namelist() if n.endswith("/RECORD"))
            entrypoints = next(n for n in archive.namelist() if n.endswith("/entry_points.txt"))
            top_level = next(n for n in archive.namelist() if n.endswith("/top_level.txt"))
            data = archive.read(metadata)
            for original, changed, reason in (
                (f"Version: {self.version}".encode(), b"Version: 0.0.0", "metadata Version"),
                (b"Name: evidattice", b"Name: mcp-flightrecorder", "metadata Name"),
                (b"https://github.com/Steady-Hand-AI/evidattice/issues", b"https://example.invalid/issues", "Project-URL"),
                (b"Author: Volodymyr Barylyak", b"Author: Somebody Else", "metadata Author"),
                (b"Requires-Python: >=3.11", b"Requires-Dist: unexpected-package>=1\nRequires-Python: >=3.11", "dependency metadata"),
            ):
                with self.subTest(reason=reason):
                    self.assertIn(original, data)
                    wheel = self.wheel_copy(replacement=(metadata, data.replace(original, changed, 1)))
                    with self.assertRaisesRegex(guard.Rejected, reason):
                        guard.check(self.source, wheel)
            for alias in (b"fr", b"mcp-flightrecorder"):
                with self.subTest(alias=alias):
                    data = archive.read(entrypoints) + alias + b" = evidattice.cli:main\n"
                    wheel = self.wheel_copy(replacement=(entrypoints, data), update_record=True)
                    with self.assertRaisesRegex(guard.Rejected, "incorrect CLI entrypoints"):
                        guard.check(self.source, wheel)
            wheel = self.wheel_copy(
                replacement=(top_level, b"evidattice\nmcp_flightrecorder\n"), update_record=True
            )
            with self.assertRaisesRegex(guard.Rejected, "incorrect import package"):
                guard.check(self.source, wheel)
            wheel = self.wheel_copy(replacement=(record, archive.read(record).replace(b"sha256=", b"sha256=X", 1)))
        with self.assertRaisesRegex(guard.Rejected, "RECORD mismatch"):
            guard.check(self.source, wheel)

    def assert_valid_record(self, wheel):
        with zipfile.ZipFile(wheel) as archive:
            record = next(name for name in archive.namelist() if name.endswith("/RECORD"))
            rows = list(csv.reader(io.StringIO(archive.read(record).decode())))
            self.assertEqual(len(rows), len(archive.namelist()))
            self.assertEqual({row[0] for row in rows}, set(archive.namelist()))
            for name, digest, size in rows:
                if name == record:
                    self.assertEqual((digest, size), ("", ""))
                else:
                    data = archive.read(name)
                    self.assertEqual(digest, "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode())
                    self.assertEqual(size, str(len(data)))

    def encoded_description(self, header, body):
        encoded = b"begin 644 README.md\n" + b"".join(
            binascii.b2a_uu(body[index:index + 45]) for index in range(0, len(body), 45)
        ) + b" \nend\nUnreviewed generated description.\n"
        data = header + b"\nContent-Transfer-Encoding: x-uuencode\n\n" + encoded
        # The email decoder drops the trailing prose, so decoded equality alone
        # cannot establish that every generated description byte is reviewed.
        self.assertEqual(BytesParser().parsebytes(data).get_payload(decode=True), body)
        return data

    def test_wheel_description_and_content_type_match_source(self):
        with zipfile.ZipFile(self.wheel) as archive:
            name = next(n for n in archive.namelist() if n.endswith("/METADATA"))
            original = archive.read(name)
        header, separator, body = original.partition(b"\n\n")
        self.assertEqual(separator, b"\n\n")
        self.assertEqual(body, (self.source / "README.md").read_bytes())
        for data, reason in (
            (header + separator + b"Unreviewed generated description.\n", "metadata description"),
            (header + separator, "metadata description"),
            (self.encoded_description(header, body), "Content-Transfer-Encoding"),
            (original.replace(b"Description-Content-Type: text/markdown", b"Description-Content-Type: text/plain", 1), "Description-Content-Type"),
        ):
            with self.subTest(reason=reason):
                self.assertNotEqual(data, original)
                wheel = self.wheel_copy(replacement=(name, data), update_record=True)
                self.assert_valid_record(wheel)
                with self.assertRaisesRegex(guard.Rejected, reason):
                    guard.check(self.source, wheel)

    def test_both_sdist_descriptions_and_content_types_match_source(self):
        with tarfile.open(self.sdist) as archive:
            originals = {entry.name: archive.extractfile(entry).read() for entry in archive
                         if entry.isfile() and entry.name.endswith("/PKG-INFO")}
        self.assertEqual(len(originals), 2)
        for name, original in originals.items():
            header, separator, body = original.partition(b"\n\n")
            self.assertEqual(body, (self.source / "README.md").read_bytes())
            for data, reason in (
                (header + separator + b"Unreviewed generated description.\n", "metadata description"),
                (self.encoded_description(header, body), "Content-Transfer-Encoding"),
                (original.replace(b"Description-Content-Type: text/markdown", b"Description-Content-Type: text/plain", 1), "Description-Content-Type"),
            ):
                with self.subTest(member=name, reason=reason):
                    self.assertNotEqual(data, original)
                    sdist = self.sdist_copy(replacement=(name, data))
                    with self.assertRaisesRegex(guard.Rejected, reason):
                        guard.check(self.source, sdist=sdist)

    def test_utf8_readme_is_preserved_in_all_metadata(self):
        source = self.source_copy()
        readme = (source / "README.md").read_bytes() + "\nUnicode control: café, π, 日本語.\n".encode("utf-8")
        (source / "README.md").write_bytes(readme)
        with zipfile.ZipFile(self.wheel) as archive:
            name = next(n for n in archive.namelist() if n.endswith("/METADATA"))
            metadata = archive.read(name).partition(b"\n\n")[0] + b"\n\n" + readme
        self.assertEqual(BytesParser().parsebytes(metadata).get_payload(decode=True), readme)
        wheel = self.wheel_copy(replacement=(name, metadata), update_record=True)
        self.assert_valid_record(wheel)
        with tarfile.open(self.sdist) as archive:
            replacements = {entry.name: archive.extractfile(entry).read().partition(b"\n\n")[0] + b"\n\n" + readme
                            for entry in archive if entry.isfile() and entry.name.endswith("/PKG-INFO")}
        self.assertEqual(len(replacements), 2)
        replacements[self.sdist_prefix + "README.md"] = readme
        sdist = self.sdist_copy(replacements=replacements)
        self.assertEqual(guard.check(source, wheel, sdist)["status"], "PASS")

    def test_unsafe_wheel_paths_and_duplicates(self):
        for name in ("../outside.py", "/absolute.py", "C:/drive.py", "a\\b.py", "a//b.py"):
            with self.subTest(name=name):
                wheel = self.wheel_copy(additions=[(name, b"synthetic\n")])
                with self.assertRaisesRegex(guard.Rejected, "unsafe member path"):
                    guard.check(self.source, wheel)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            wheel = self.wheel_copy(additions=[("evidattice/__init__.py", b"pass\n")])
        with self.assertRaisesRegex(guard.Rejected, "duplicate archive member"):
            guard.check(self.source, wheel)

    def test_archive_links_are_rejected(self):
        entry = zipfile.ZipInfo("link")
        entry.external_attr = 0o120777 << 16
        wheel = self.wheel_copy(additions=[(entry, b"outside")])
        with self.assertRaisesRegex(guard.Rejected, "non-regular wheel"):
            guard.check(self.source, wheel)
        entry = tarfile.TarInfo(self.sdist_prefix + "link")
        entry.type = tarfile.SYMTYPE
        entry.linkname = "../../outside"
        sdist = self.sdist_copy(addition=(entry, None))
        with self.assertRaisesRegex(guard.Rejected, "non-regular sdist"):
            guard.check(self.source, sdist=sdist)

    def test_sdist_path_and_private_member_are_rejected(self):
        for name, reason in (("../outside", "unsafe member path"),
                             (self.sdist_prefix + "AGENTS.md", "forbidden member"),
                             (self.sdist_prefix + "extra.py", "sdist inventory differs")):
            with self.subTest(name=name):
                entry = tarfile.TarInfo(name)
                entry.size = 10
                sdist = self.sdist_copy(addition=(entry, b"synthetic\n"))
                with self.assertRaisesRegex(guard.Rejected, reason):
                    guard.check(self.source, sdist=sdist)

    def test_sdist_source_bytes_and_manifest_are_checked(self):
        sdist = self.sdist_copy(replacement=(self.sdist_prefix + "NOTICE", b"changed\n"))
        with self.assertRaisesRegex(guard.Rejected, "sdist content differs"):
            guard.check(self.source, sdist=sdist)
        sdist = self.sdist_copy(replacement=(self.sdist_prefix + "src/evidattice.egg-info/SOURCES.txt", b"README.md\n"))
        with self.assertRaisesRegex(guard.Rejected, "sdist build manifest"):
            guard.check(self.source, sdist=sdist)


if __name__ == "__main__":
    unittest.main(verbosity=2)
