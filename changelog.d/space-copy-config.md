### Fixed

- The hosted server's image builds again from a release: `space/Dockerfile` copies `config/condition_matching.yaml`
  (the condition-matching rules), which the package has needed since #416. A test checks that the image copies every
  file and folder the wheel build reads, to the same place.
