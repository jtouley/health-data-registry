# ClusterFuzzLite build image: OSS-Fuzz's Python builder (Atheris and PyInstaller included), pinned by tag and digest:
# the ubuntu-24-04 channel, so a bump names what it tracks; the digest decides what is pulled. Dependabot (docker
# ecosystem, /.clusterfuzzlite) bumps the digest. The image runs Python 3.11; see build.sh.
FROM gcr.io/oss-fuzz-base/base-builder-python:ubuntu-24-04@sha256:a7d264f69c3de7d5d82503d99e3007502c01fac2151c8e2b207d52375dd30136
COPY . $SRC/health-data-registry
WORKDIR $SRC/health-data-registry
COPY .clusterfuzzlite/build.sh $SRC/
