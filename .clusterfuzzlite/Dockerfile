# ClusterFuzzLite build image: OSS-Fuzz's Python builder (Atheris and PyInstaller included), pinned by tag and digest:
# the ubuntu-24-04 channel, so a bump names what it tracks; the digest decides what is pulled. Dependabot (docker
# ecosystem, /.clusterfuzzlite) bumps the digest. The image runs Python 3.11; see build.sh.
FROM gcr.io/oss-fuzz-base/base-builder-python:ubuntu-24-04@sha256:a90e015e403ee65634d35172325978698c2547af67d04d1dc2fd92b621da8059
COPY . $SRC/health-data-registry
WORKDIR $SRC/health-data-registry
COPY .clusterfuzzlite/build.sh $SRC/
