"""Release payload discovery, integrity verification and archive creation."""

import hashlib
import json
import os
import re
import tempfile
import zipfile
from pathlib import Path

from .safety import require

CLIENT = Path("Data/SFSE/Plugins/ConstellationClient.dll")


def sha(path):
    with path.open('rb') as f:
        h = hashlib.sha256()
        for chunk in iter(lambda: f.read(1024*1024), b''):
            h.update(chunk)
    return h.hexdigest().upper()


def payload(archive):
    source = archive/'game'
    require((source/CLIENT).is_file() and (source /
            'Data/ConstellationMP.esm').is_file(), 'Invalid Constellation client archive')
    files = []
    for f in sorted(source.rglob('*')):
        require(not f.is_symlink(), f'Archive contains symlink: {f}')
        if not f.is_file():
            continue
        rel = f.relative_to(source)
        require(rel.parts[0] == 'Data' and len(
            rel.parts) > 1, f'Unsupported game-root file {rel}; review routing for this release')
        require(not (rel.name.casefold().startswith('versionlib-') and rel.suffix.casefold() ==
                '.bin'), f'Archive contains Address Library dependency: {rel}; install it separately')
        files.append((f, rel, sha(f)))
    require(len({str(r).casefold() for _, r, _ in files}) ==
            len(files), 'Archive has case-colliding paths')
    return files


def verify_payload(files, root, strip_data=False):
    bad = []
    for _, rel, digest in files:
        p = root/(Path(*rel.parts[1:]) if strip_data else rel)
        if not p.is_file() or sha(p) != digest:
            bad.append(str(rel))
    return bad


def staged_payload_matches(files, root):
    if not root.is_dir() or verify_payload(files, root, True):
        return False
    expected = {Path(*r.parts[1:]).as_posix() for _, r, _ in files}
    actual = {f.relative_to(root).as_posix() for f in root.rglob(
        '*') if f.is_file() and f.relative_to(root).as_posix() != 'meta.ini'}
    return expected == actual


def make_archive(files):
    # Keep a reusable archive outside Amethyst's own configuration/staging.
    fingerprint = hashlib.sha256(json.dumps(
        [(str(r), h) for _, r, h in files]).encode()).hexdigest()
    root = Path(os.environ.get('XDG_CACHE_HOME', str(
        Path.home()/'.cache')))/'constellation-installer/archives'
    root.mkdir(parents=True, exist_ok=True)
    final = root/f'Constellation-client-{fingerprint[:20]}.zip'

    def verify(path):
        with zipfile.ZipFile(path) as z:
            expected = {r.as_posix(): h for _, r, h in files}
            require(set(z.namelist()) == set(expected) and len(z.namelist()) == len(
                expected), 'Cached archive has unexpected files')
            for name, h in expected.items():
                require(hashlib.sha256(z.read(name)).hexdigest().upper()
                        == h, 'Cached archive hash mismatch')
    if final.exists():
        verify(final)
        return final
    with tempfile.NamedTemporaryFile(dir=root, suffix='.zip', delete=False) as t:
        temp = Path(t.name)
    try:
        with zipfile.ZipFile(temp, 'w', zipfile.ZIP_DEFLATED) as z:
            for f, rel, _ in files:
                z.write(f, rel.as_posix())
        verify(temp)
        os.replace(temp, final)
    finally:
        temp.unlink(missing_ok=True)
    return final


def release_version(archive, override):
    if override:
        require(bool(re.fullmatch(r'\d+\.\d+\.\d+', override)),
                'Expected --game-version MAJOR.MINOR.BUILD')
        return override
    versions = set()
    for p in archive.glob('*.ps1'):
        text = p.read_text(encoding='utf-8-sig', errors='replace')
        versions.update(re.findall(r"\$ver\s+-eq\s+'(\d+\.\d+\.\d+)'", text))
    require(len(versions) == 1,
            'Cannot determine supported game version from Windows installer; supply --game-version')
    return versions.pop()
