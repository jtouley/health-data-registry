# ClusterFuzzLite build image: OSS-Fuzz's Python builder (Atheris and PyInstaller included), pinned by tag and digest:
# the ubuntu-24-04 channel, so a bump names what it tracks; the digest decides what is pulled. Dependabot (docker
# ecosystem, /.clusterfuzzlite) bumps the digest. The image runs Python 3.11; see build.sh.
FROM gcr.io/oss-fuzz-base/base-builder-python:ubuntu-24-04@sha256:63ec2069b22b836288c00fca89029c41e14d08590f022fe3386d091c25d79c98
COPY . $SRC/health-data-registry
WORKDIR $SRC/health-data-registry
COPY .clusterfuzzlite/build.sh $SRC/
