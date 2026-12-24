"""A coding-agent CLI for open-source contributors."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("patchtrail")
except PackageNotFoundError:  # Running from a source folder without installing.
    __version__ = "development"
