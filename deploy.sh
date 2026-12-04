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
for f in install-linux-rpc.py README-LINUX.md; do
    [[ -f "$repo/$f" ]] || fail "Missing overlay source: $f"
    [[ ! -d "$target/$f" ]] || fail "Destination is a directory: $f"
done

# Deploy the Python package alongside the entry point.
package=constellation_installer
[[ ! -L "$target/$package" ]] || fail 'Remove the existing package directory symlink before deployment.'
[[ ! -e "$target/$package" || -d "$target/$package" ]] || fail "$package is not a directory."
module_files=(
    __init__.py amethyst.py backup.py cli.py common.py
    compatibility.py exceptions.py installation.py payload.py prerequisites.py
    removal.py rpc.py safety.py steam.py terminal.py utils.py
    actions/__init__.py actions/base.py actions/context.py actions/local.py actions/managed.py
    actions/configuration.py actions/verification.py
)
[[ ! -L "$target/$package/actions" ]] || fail 'Remove the existing actions directory symlink before deployment.'
[[ ! -e "$target/$package/actions" || -d "$target/$package/actions" ]] || fail 'actions is not a directory.'
[[ ! -L "$repo/$package/actions" ]] || fail 'Linked action source directory.'
for f in "${module_files[@]}"; do
    [[ -f "$repo/$package/$f" && ! -L "$repo/$package/$f" ]] || fail "Missing or linked module: $f"
    [[ ! -d "$target/$package/$f" ]] || fail "Destination is a directory: $package/$f"
done

# Validate optional inputs before writing any overlay files.
legacy_files=(ncrypt.dll ncrypt-p256-backport.patch SHA256SUMS ncrypt-regression.c BUILD.md LGPL-2.1.txt)
if (( legacy )); then
    [[ ! -L "$target/linux-compat" ]] || fail 'Remove the existing linux-compat directory symlink before copying the optional bundle.'
    [[ ! -e "$target/linux-compat" || -d "$target/linux-compat" ]] || fail 'linux-compat is not a directory.'
    for f in "${legacy_files[@]}"; do
        [[ -f "$repo/linux-compat/$f" && ! -L "$repo/linux-compat/$f" ]] || fail "Missing or linked optional bundle file: $f"
        [[ ! -d "$target/linux-compat/$f" ]] || fail "Destination is a directory: linux-compat/$f"
    done
    # Reuse the installer's exact bundle validator rather than accepting an
    # arbitrary SHA256SUMS file or an untested native/builtin binary format.
    python3 - "$repo" <<'PY'
import sys
from pathlib import Path
repo = Path(sys.argv[1])
sys.dont_write_bytecode = True
sys.path.insert(0, str(repo))
from constellation_installer.compatibility import compatibility_payload

try:
    compatibility_payload(repo)
except (OSError, ValueError) as exc:
    sys.exit(f'Invalid optional NCrypt bundle: {exc}')
PY
fi

# Replace each destination atomically, not the file a destination symlink
# points to. This also converts existing development symlinks into copies.
tmp=''
trap 'if [[ -n "$tmp" ]]; then rm -f -- "$tmp"; fi' EXIT
copy_file() {
    local src=$1 dst=$2 mode=$3
    tmp=$(mktemp -- "$(dirname -- "$dst")/.overlay-XXXXXXXX")
    install -m "$mode" -- "$src" "$tmp"
    mv -T -- "$tmp" "$dst"
    tmp=''
    printf 'Deployed: %s\n' "${dst#"$target/"}"
}
mkdir -p -- "$target/$package/actions"
for f in "${module_files[@]}"; do
    copy_file "$repo/$package/$f" "$target/$package/$f" 644
done
copy_file "$repo/install-linux-rpc.py" "$target/install-linux-rpc.py" 755
copy_file "$repo/README-LINUX.md" "$target/README-LINUX.md" 644
if (( legacy )); then
    mkdir -p -- "$target/linux-compat"
    for f in "${legacy_files[@]}"; do
        copy_file "$repo/linux-compat/$f" "$target/linux-compat/$f" 644
    done
elif [[ -e "$target/linux-compat" || -L "$target/linux-compat" ]]; then
    printf 'Note: existing linux-compat/ retained; not needed by the default installer. Omit it from new distribution archives.\n'
fi
printf 'Overlay deployed to: %s\n' "$target"
printf 'No game files, Windows installer, prefix, or Steam settings were changed.\n'
