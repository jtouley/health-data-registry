# ClusterFuzzLite build image: OSS-Fuzz's Python builder (Atheris and PyInstaller included), pinned by digest.
# Dependabot (docker ecosystem, /.clusterfuzzlite) bumps the digest. The image runs Python 3.11; see build.sh.
FROM gcr.io/oss-fuzz-base/base-builder-python@sha256:a7d264f69c3de7d5d82503d99e3007502c01fac2151c8e2b207d52375dd30136
COPY . $SRC/health-data-registry
WORKDIR $SRC/health-data-registry
COPY .clusterfuzzlite/build.sh $SRC/
