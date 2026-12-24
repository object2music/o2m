"""Puts the repository's `o2m/` folder in the package `o2m_service`, as it is: main.py,
its modules and the pages. The names inside do not change (main.py imports `o2m_core`),
so the service runs from site-packages as from a checkout: `python <o2m_service>/main.py`.

Built from the repository only (`pip install ./packaging/o2m-service`, or from git): the
folder it packages is outside this one."""

import os
import pathlib

from setuptools import find_packages, setup
from setuptools.command.build_py import build_py

HERE = pathlib.Path(__file__).resolve().parent
SOURCE = HERE.parents[1] / "o2m"
FOLDER = os.path.relpath(SOURCE, HERE)


class WithoutTests(build_py):
    def find_package_modules(self, package, package_dir):
        return [m for m in super().find_package_modules(package, package_dir)
                if not m[1].startswith("test_")]


setup(
    packages=["o2m_service"] + [f"o2m_service.{p}" for p in find_packages(FOLDER, include=["o2m_*"])],
    package_dir={"o2m_service": FOLDER},
    package_data={"o2m_service": ["static/**/*"]},
    install_requires=[line.strip() for line in (SOURCE / "requirements.txt").read_text().splitlines()
                      if line.strip() and not line.startswith("#")],
    cmdclass={"build_py": WithoutTests},
)
