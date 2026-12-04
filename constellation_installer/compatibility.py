"""Validation and planning for the optional legacy NCrypt backport."""

import logging
import re
import struct

from .exceptions import ReplacementRequired
from .utils import require, sha

LOG = logging.getLogger("constellation")


def compatibility_payload(archive):
    root = (archive/'linux-compat').resolve()
    dll = root/'ncrypt.dll'
    patch = root/'ncrypt-p256-backport.patch'
    manifest = root/'SHA256SUMS'
    require(all(p.is_file() and not p.is_symlink() and p.resolve() == p
                for p in (dll, patch, manifest)),
            'Incomplete optional linux-compat bundle (DLL, patch, SHA256SUMS required)')
    entries = {}
    for line in manifest.read_text(encoding='ascii').splitlines():
        m = re.fullmatch(
            r'([0-9a-fA-F]{64}) [ *](ncrypt\.dll|ncrypt-p256-backport\.patch)', line)
        require(m and m[2] not in entries, 'Invalid compatibility SHA256SUMS')
        entries[m[2]] = m[1].upper()
    require(set(entries) == {dll.name, patch.name},
            'Incomplete compatibility SHA256SUMS')
    for f in (dll, patch):
        require(sha(f) == entries[f.name],
                f'Compatibility checksum mismatch: {f}')
    raw = dll.read_bytes()
    require(len(raw) >= 64 and raw[:2] == b'MZ', 'Invalid NCrypt PE header')
    offset = struct.unpack_from('<I', raw, 60)[0]
    require(offset <= len(raw)-26 and raw[offset:offset+4] == b'PE\0\0'
            and struct.unpack_from('<H', raw, offset+4)[0] == 0x8664
            and struct.unpack_from('<H', raw, offset+22)[0] & 0x2000
            and struct.unpack_from('<H', raw, offset+24)[0] == 0x20b,
            'NCrypt must be a Windows x64 PE32+ DLL')
    require(b'Wine builtin DLL' not in raw,
            'NCrypt has a Wine builtin marker; use native relink')
    LOG.debug('Bundled NCrypt SHA256: %s', entries[dll.name])
    # Keep the archive-relative spelling so apply_common can revalidate the bundle.
    return archive/'linux-compat/ncrypt.dll'


def compatibility_plan(archive, launcher, allow_replacement, with_ncrypt=False, owned_files=None):
    dst = launcher.parent/'ncrypt.dll'
    if launcher.parent.is_dir():
        require(not any(p.name.casefold() == 'ncrypt.dll' and p.name != 'ncrypt.dll'
                        for p in launcher.parent.iterdir()),
                'Case-variant ncrypt.dll exists; resolve manually')
    if not with_ncrypt:
        require(not dst.exists() and not dst.is_symlink(),
                'Existing application-local ncrypt.dll: uninstall/adopt it or remove it manually before normal installation')
        return []
    dll = compatibility_payload(archive)
    require(not dst.is_symlink() and dst.resolve() ==
            dst, f'Unsafe NCrypt destination: {dst}')
    if dst.exists():
        require(dst.is_file() and dst.stat().st_nlink == 1,
                f'Unsafe/linked NCrypt destination: {dst}')
        old = sha(dst)
        if old == sha(dll):
            LOG.info('  [OK] Application-local NCrypt already matches bundle.')
            return []
        entry = (owned_files or {}).get(str(dst), {})
        require(entry.get('kind') == 'launcher' and entry.get('sha256') == old,
                'Different unowned or modified ncrypt.dll: inspect/remove it manually before installing')
        if not allow_replacement:
            raise ReplacementRequired('Bundled NCrypt differs')
    else:
        old = None
    LOG.info(
        '  [PLAN] Application-local NCrypt backport (tested on Proton 11.0-3 x64)')
    return [(dst, dll, None, old)]
