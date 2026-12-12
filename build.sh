#!/bin/sh
# Check, test and build the core (core/, written in Truss) for every machine Truss builds for.
# The programs go to programs/<target>/alabaster-core and are committed, so that using
# Alabaster needs no Truss. A shell script: it is the truss command from end to end.
set -eu
cd "$(dirname "$0")"
PATH="$HOME/.truss/bin:$PATH"; export PATH
TARGETS="aarch64-apple-darwin aarch64-unknown-linux-gnu x86_64-unknown-linux-gnu"
for target in $TARGETS; do
  truss lock --offline --target "$target" core
  truss lock --offline --target "$target" core/tests/reading
done
truss check core --locked
truss test core
for target in $TARGETS; do
  mkdir -p "programs/$target"
  truss build core --target "$target" --offline --locked -o "programs/$target/alabaster-core"
done
ls -l programs/*/alabaster-core
