# /// script
# requires-python = ">=3.13,<3.14"
# dependencies = ["odcs-covenant"]
#
# [tool.uv]
# # The next two are copied from covenant's own: uv reads them from the root project, here this script.
# exclude-dependencies = ["dbt-core-experimental-parser"]
# build-constraint-dependencies = [
#     "certifi==2026.11.20",
#     "charset-normalizer==3.5.3",
#     "hatchling==1.33.0",
#     "idna==3.22",
#     "packaging==26.4",
#     "pathspec==1.1.1",
#     "pluggy==1.7.0",
#     "requests==2.34.2",
#     "semver==3.2.2",
#     "setuptools==84.2.1",
#     "tomlkit==0.15.3",
#     "trove-classifiers==2026.9.21.13",
#     "urllib3==2.8.1",
#     "wheel==0.48.0",
# ]
#
# [tool.uv.sources]
# odcs-covenant = { git = "https://github.com/jtouley/covenant", rev = "0d765ed4def25dac6ebc9aa130e449603d8fc0ff" }
# ///
"""covenant alone, in a lock of its own, so the repo's pyproject.toml, uv.lock and dbt versions don't change
(.github/workflows/covenant-versions.yml). The arguments are covenant's, for example `versions --base origin/main`.

PyPI's `covenant` is someone else's project: the distribution is `odcs-covenant`, taken from git at a full commit
SHA (v0.5.0). To move it, change rev above, copy `exclude-dependencies` and `build-constraint-dependencies` again from
covenant's pyproject.toml at that commit, and run `uv lock --script tools/covenant/covenant_versions.py`. Nothing
updates this lock by itself (Dependabot's uv entry covers the root project); `uv lock --upgrade --script
tools/covenant/covenant_versions.py` refreshes the other packages.
"""

from covenant.cli import entry

if __name__ == "__main__":
    entry()
