### Changed

- Pull-request fuzzing (ClusterFuzzLite) now runs 5 minutes, shared among the harnesses a change reaches, instead of
  20 (the maintainer's decision of 20 Dec 2026), and its job times out after 20 minutes instead of 45. The Thursday
  batch run, which fuzzes each harness for much longer, is unchanged.
