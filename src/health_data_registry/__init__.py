"""health-data-registry: a read-only MCP server over reviewed public health dataset contracts."""

from importlib import metadata as _metadata

# The installed package's own version, from pyproject.toml through its metadata, so a release bumps the version in
# one place. Every place that reports it (the MCP server, the hosted server's info, the fetch User-Agent,
# private-store records) runs an installed package: the Space image, the PyPI wheel the npm and mcpb launchers run,
# CI and `uv run`. Only an import straight from src/ with nothing installed (the Trusted gate, the fuzz build) has no
# metadata; it gets "0+unknown", and none of those report a version. tests/test_distribution.py checks that an
# installed package never reports it.
#
# The metadata is the installed distribution's, not a check on the files being imported: a run that skips `uv run`
# after pyproject.toml changes (a stale editable install), or puts src/ on PYTHONPATH beside another installed
# wheel, reports that install's version. CI syncs first, and the same test compares it with pyproject.toml.
try:
    __version__ = _metadata.version("health-data-registry")
except _metadata.PackageNotFoundError:
    __version__ = "0+unknown"
