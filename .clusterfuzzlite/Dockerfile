# ClusterFuzzLite build image: OSS-Fuzz's Python builder (Atheris and PyInstaller included), pinned by digest.
# Dependabot (docker ecosystem, /.clusterfuzzlite) bumps the digest. The image runs Python 3.11; see build.sh.
FROM gcr.io/oss-fuzz-base/base-builder-python@sha256:febf673cdf02b4bce82d4fcc62e3fefcb3a8699e120f89ed65337a7c47782daa
COPY . $SRC/health-data-registry
WORKDIR $SRC/health-data-registry
COPY .clusterfuzzlite/build.sh $SRC/
