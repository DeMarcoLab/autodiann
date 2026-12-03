#!/bin/bash
# Pin the server envs: writes envs/<name>.conda-lock.yml from envs/<name>.yml
# for the cluster (linux-64) and, for omics, the desktops that can run
# analyses locally. install.sh prefers a lock file over the .yml.
# Needs conda-lock (pip install conda-lock). Rerun after editing a .yml.
set -e
cd "$(dirname "$0")/envs"
conda-lock lock --micromamba -f omics.yml -p linux-64 -p osx-arm64 -p osx-64 \
    --lockfile omics.conda-lock.yml
conda-lock lock --micromamba -f alphaviz.yml -p linux-64 --lockfile alphaviz.conda-lock.yml
