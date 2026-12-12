### Fixed

- The hosted server's image builds again from a release: `space/Dockerfile` copies `config/`, which the package has
  needed since #416 (the condition-matching synonyms and NNDSS label crosswalk). A test checks that the image
  copies everything the wheel packs.
