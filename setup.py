"""What pyproject.toml cannot say: a wheel carries the parts of js built from
rust/, in tools/bin beside the package, where js looks for its tools."""

import subprocess
from pathlib import Path

from setuptools import setup
from setuptools.command.bdist_wheel import bdist_wheel
from setuptools.command.build_py import build_py


class WithRustParts(build_py):
    def run(self):
        if self.editable_mode:
            super().run()
            return
        subprocess.run(["scripts/rust-build.sh"], check=True)
        super().run()
        source = Path("js/rust-build")  # not there: js does their work in Python
        for part in Path("tools/bin").glob(f"js-*-{source.read_text().strip()}") if source.exists() else ():
            self.mkpath(f"{self.build_lib}/tools/bin")
            self.copy_file(str(part), f"{self.build_lib}/{part}")


class ForThisMachine(bdist_wheel):
    def finalize_options(self):
        super().finalize_options()
        self.root_is_pure = False

    def get_tag(self):
        return "py3", "none", super().get_tag()[2]


setup(cmdclass={"build_py": WithRustParts, "bdist_wheel": ForThisMachine})
