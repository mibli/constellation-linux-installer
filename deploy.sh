#!/usr/bin/env bash
# Copy only the Linux overlay into an already extracted Constellation release.
set -euo pipefail

usage() {
    printf 'Usage: %s [--with-ncrypt] /path/to/extracted-release\n' "${0##*/}"
}
fail() { printf 'Error: %s\n' "$*" >&2; exit 1; }
legacy=0
if [[ ${1:-} == --help || ${1:-} == -h ]]; then usage; exit 0; fi
if [[ ${1:-} == --with-ncrypt ]]; then legacy=1; shift; fi
if [[ ${1:-} == -- ]]; then shift; fi
[[ $# == 1 ]] || { usage >&2; exit 2; }
repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
target=$(cd -- "$1" && pwd -P) || fail "Cannot open release directory: $1"
[[ "$repo" != "$target" ]] || fail 'The release must be separate from the overlay repository.'
[[ -f "$target/install.ps1" ]] || fail 'Missing install.ps1 in release directory.'
for folder in game launcher saves; do
    [[ -d "$target/$folder" ]] || fail "Missing release directory: $folder/"
done
# Copy the overlay as a tree, preserving modes and source links.
# Remove conflicting destination entries before retrying if necessary.
cp -a --remove-destination -- \
    "$repo/install-linux-rpc.py" \
    "$repo/README-LINUX.md" \
    "$repo/constellation_installer" \
    "$target/"

if (( legacy )); then
    cp -a --remove-destination -- "$repo/linux-compat" "$target/"
elif [[ -e "$target/linux-compat" || -L "$target/linux-compat" ]]; then
    printf 'Note: existing linux-compat/ retained; not needed by default.\n'
fi
printf 'Overlay deployed to: %s\n' "$target"
