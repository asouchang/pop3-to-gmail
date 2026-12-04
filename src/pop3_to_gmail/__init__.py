"""POP3-to-Gmail mail fetcher and importer."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("pop3-to-gmail")
except PackageNotFoundError:
    __version__ = "0.0.0.dev0"
