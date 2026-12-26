#!/usr/bin/env bash
#
# Installs system packages on a GitHub hosted runner.
#
# usage: apt-install.sh <package>...
#
# The runner image ships the Microsoft package repository, which answers
# "403 Forbidden" now and then: "apt-get update" then fails, while nothing is
# installed from there. Its source files are set aside first, even when there
# is nothing to install, so that later "apt-get update" calls of the job do
# not read that repository either.

set -euo pipefail

if [ "$#" -eq 0 ]; then
  echo "usage: $(basename "$0") <package>..." >&2
  exit 2
fi

sudo=()
if [ "$(id -u)" -ne 0 ]; then
  sudo=(sudo)
fi

# apt silently ignores the files ending with ".disabled"
shopt -s nullglob
for source in /etc/apt/sources.list.d/*.list /etc/apt/sources.list.d/*.sources; do
  if grep -q 'packages\.microsoft\.com' "$source"; then
    echo "Setting $source aside"
    "${sudo[@]}" mv "$source" "$source.disabled"
  fi
done
shopt -u nullglob

missing=()
for package in "$@"; do
  status=$(dpkg-query -W -f='${db:Status-Status}' "$package" 2>/dev/null || true)
  if [ "$status" != "installed" ]; then
    missing+=("$package")
  fi
done

if [ "${#missing[@]}" -eq 0 ]; then
  echo "Already installed: $*"
  exit 0
fi

attempts=3
for attempt in $(seq 1 "$attempts"); do
  if "${sudo[@]}" apt-get update -o Acquire::Retries=3 \
    && "${sudo[@]}" env DEBIAN_FRONTEND=noninteractive apt-get install -y "${missing[@]}"; then
    exit 0
  fi
  if [ "$attempt" -lt "$attempts" ]; then
    delay=$((attempt * 15))
    echo "::warning::apt-get failed (attempt $attempt of $attempts), trying again in $delay seconds"
    sleep "$delay"
  fi
done

echo "::error::Could not install ${missing[*]}"
exit 1
