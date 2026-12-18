from tempfile import TemporaryDirectory

from setuptools import setup


def build_package():
    # Setuptools copies the whole build tree, including modules removed since a prior build.
    with TemporaryDirectory(prefix=".wheel-", dir=".") as build_base:
        setup(options={"build": {"build_base": build_base}})


if __name__ == "__main__":
    build_package()
