"""Build the installed resources from the canonical schemas."""
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py


class BuildWithSchema(build_py):
    def run(self):
        super().run()
        if self.editable_mode:
            return
        package = Path(self.build_lib) / "evidattice"
        for name in ("schema.sql", "schema_behavior.sql"):
            self.copy_file(str(Path("sql") / name), str(package / name))


setup(cmdclass={"build_py": BuildWithSchema})
