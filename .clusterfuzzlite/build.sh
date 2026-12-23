#!/bin/bash -eu
# Builds every Atheris harness in fuzz/ into $OUT, with its seed corpus, dictionary and libFuzzer options.
#
# The OSS-Fuzz Python image runs Python 3.11 while the package needs 3.13, so the package isn't pip-installed:
# PyInstaller bundles src/ directly (--paths src). The modules the harnesses import run on 3.11 (query.py, which
# doesn't, is never imported by them). Dependencies come hash-pinned from fuzz/requirements.txt, so the build
# installs exactly the reviewed wheels and nothing else (--no-deps).

# Everything above rests on the image running Python 3.11 (fuzz/requirements.txt pins cp311 wheels). The image is
# pinned by a digest Dependabot moves, so check the interpreter first and fail in plain words if it moved (#305).
expected="3.11"
actual="$(python3 -c 'import sys; print(f"{sys.version_info[0]}.{sys.version_info[1]}")')"
echo "Fuzz build image runs Python $(python3 --version 2>&1 | cut -d' ' -f2); this build expects ${expected}."
if [ "$actual" != "$expected" ]; then
  echo "The ClusterFuzzLite image now runs Python ${actual}, not ${expected}: fuzz/requirements.txt (cp311 wheels) and" \
    "the PyInstaller bundling in this script assume ${expected}. Regenerate the requirements for ${actual}" \
    "(make fuzz-requirements) and update this check and the comments, or pin the earlier image." >&2
  exit 1
fi

pip3 install --require-hashes --no-deps -r fuzz/requirements.txt

for fuzzer in fuzz/fuzz_*.py; do
  name=$(basename -s .py "$fuzzer")
  # sqlglot loads its dialects by name at run time, which PyInstaller can't see.
  compile_python_fuzzer "$fuzzer" --paths src --collect-submodules sqlglot

  if [ -d "fuzz/corpus/$name" ]; then
    (cd "fuzz/corpus/$name" && zip -q -r "$OUT/${name}_seed_corpus.zip" .)
  fi
  if [ -f "fuzz/$name.dict" ]; then
    cp "fuzz/$name.dict" "$OUT/$name.dict"
  fi
  cp "fuzz/$name.options" "$OUT/$name.options"
done
