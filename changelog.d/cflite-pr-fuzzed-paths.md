### Changed

- Pull-request fuzzing (ClusterFuzzLite, about 25 minutes of runner time) now starts only when a change touches a
  module the fuzz harnesses can run, the harnesses or their builder, not for every change under `src/`. A test keeps
  the list equal to the harnesses' imports.
