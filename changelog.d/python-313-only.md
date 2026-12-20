### Changed

- The project now uses one Python, 3.13 (the maintainer's decision of 20 Dec 2026). The package requires Python
  3.13 (`requires-python = ">=3.13,<3.14"`), every CI run and workflow tests or runs on 3.13 alone, and the npm
  launcher (`npx health-data-registry`) asks uv for 3.13. The hosted Space already ran 3.13. Before, pull requests
  tested on 3.12 while main tested on both. If you run the server with uv, it installs Python 3.13 when your
  computer doesn't have it.
