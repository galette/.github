#!/usr/bin/env bash
#
# Print the release notes of a plugin: its ChangeLog section for the tag, then
# a link to the full comparison.
#
# Usage: release-notes.sh <tag> <owner/repo> < tags
#
# Run from a checkout holding the tag. ChangeLog is read in the tree of the tag,
# the worktree being the default branch. All the tags of the repository are
# expected on stdin, one per line: the checkout only has the one being released.
#
# Prints nothing when the plugin has no ChangeLog at all.

set -euo pipefail

tag="$1"
repo="$2"
url="${GITHUB_SERVER_URL:-https://github.com}/${repo}"

if ! git cat-file -e "${tag}:ChangeLog" 2>/dev/null; then
  echo "::notice::no ChangeLog at ${tag}" >&2
  exit 0
fi

# A section starts with "* <date> - <version>". Anything else starting with
# "* " is an item: old sections have some.
section=$(git show "${tag}:ChangeLog" | awk -v tag="$tag" '
  { sub(/\r$/, "") }
  /^\* [^ ]+ - [^ ]+$/ { inside = ($4 == tag); next }
  inside && NF { print }
')

# The closest lower version, and not the latest release: a maintenance release
# may follow a newer one. A stable release is compared to the previous stable
# one, when there is one. "~" makes sort -V put pre-releases first.
previous=$({ cat; echo "$tag"; } | sed -n 's/-/~/; /^[0-9]/p' | LC_ALL=C sort -Vu | awk -v tag="${tag/-/\~}" '
  $0 == tag { print (tag !~ /~/ && stable != "") ? stable : any }
  { any = $0 }
  !/~/ { stable = $0 }
' | tr '~' '-')

if [ -n "$section" ]; then
  printf '%s\n\n' "$section"
else
  echo "::warning::ChangeLog at ${tag} has no section for ${tag}, or an empty one: the release notes are only a link" >&2
fi

if [ -n "$previous" ]; then
  echo "**Full Changelog**: ${url}/compare/${previous}...${tag}"
else
  echo "**Full Changelog**: ${url}/commits/${tag}"
fi
