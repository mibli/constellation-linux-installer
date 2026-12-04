"""Private, verified ZIP backups of explicitly selected installation files."""

import hashlib
import json
import logging
import os
import tempfile
import zipfile
from pathlib import Path

from .utils import require, sha

LOG = logging.getLogger("constellation")


def backup_selection(paths, include_template_saves=False, include_character_data=False):
    # Only files in the action's removal/replacement plan; no hidden additions.
    return sorted({p for p in paths if p.is_file()
                   and (p.suffix.casefold() != '.sfs' or include_template_saves)
                   and (p.name != 'characters.json' or include_character_data)})


def backup_files(game, pfx, paths, backup_dir=None):
    # Opt-in, private ZIP. No manager databases, unrelated saves or credentials
    # from other apps. May include Constellation login credentials.
    root = (backup_dir or Path(os.environ.get('XDG_STATE_HOME', str(Path.home() / '.local/state'))) / 'constellation-installer/backups').expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    manifest = []
    # Keep incomplete archives private and unpublished; verify their contents
    # before atomically publishing a uniquely named .zip in the same directory.
    with tempfile.NamedTemporaryFile(prefix='.constellation-', suffix='.tmp', dir=root, delete=False) as f:
        temp = Path(f.name)
    dest = root/(temp.name[1:-4]+'.zip')
    try:
        with zipfile.ZipFile(temp, 'w', zipfile.ZIP_DEFLATED, strict_timestamps=False) as z:
            for path in paths:
                require(path.resolve() == path and path.is_file(
                ) and not path.is_symlink(), f'Unsafe backup source: {path}')
                if path.is_relative_to(pfx):
                    rel = Path('prefix')/path.relative_to(pfx)
                elif path.is_relative_to(game):
                    rel = Path('game')/path.relative_to(game)
                else:
                    raise ValueError(
                        f'Backup source outside installation: {path}')
                name = rel.as_posix()
                expected = sha(path)
                info = zipfile.ZipInfo.from_file(
                    path, name, strict_timestamps=False)
                info.create_system = 3  # Unix file permissions
                info.external_attr = 0o100600 << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                digest = hashlib.sha256()
                with path.open('rb') as inp, z.open(info, 'w', force_zip64=True) as out:
                    for chunk in iter(lambda: inp.read(1024*1024), b''):
                        digest.update(chunk)
                        out.write(chunk)
                require(digest.hexdigest().upper() == expected and sha(
                    path) == expected, f'Backup source changed: {path}')
                manifest.append(
                    {'source': str(path), 'backup': name, 'sha256': expected})
            info = zipfile.ZipInfo('backup-manifest.json')
            info.create_system = 3
            info.external_attr = 0o100600 << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(
                info, (json.dumps({'files': manifest}, indent=2)+'\n').encode())
        with zipfile.ZipFile(temp) as z:
            require(len(z.namelist()) == len(manifest)+1 and set(z.namelist()) ==
                    {e['backup'] for e in manifest} | {'backup-manifest.json'}, 'Unexpected backup archive contents')
            require(json.loads(z.read('backup-manifest.json')) ==
                    {'files': manifest}, 'Backup manifest verification failed')
            for entry in manifest:
                digest = hashlib.sha256()
                with z.open(entry['backup']) as f:
                    for chunk in iter(lambda: f.read(1024*1024), b''):
                        digest.update(chunk)
                require(digest.hexdigest().upper(
                ) == entry['sha256'], f'Backup verification failed: {entry["backup"]}')
        os.chmod(temp, 0o600)
        with temp.open('rb') as f:
            os.fsync(f.fileno())
        require(not dest.exists() and not dest.is_symlink(),
                f'Backup destination exists: {dest}')
        os.replace(temp, dest)
    finally:
        temp.unlink(missing_ok=True)
    LOG.info('Backup complete: %s (may contain login credentials; do not share)', dest)
    return dest


def backup_configuration(data, filename, prefix):
    root = Path(os.environ.get('XDG_STATE_HOME', str(Path.home()/'.local/state'))
                ).expanduser().resolve()/'constellation-installer/backups'
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(prefix=f'.{prefix}-', suffix='.tmp', dir=root, delete=False) as f:
        temp = Path(f.name)
    dest = root/(temp.name[1:-4]+'.zip')
    try:
        with zipfile.ZipFile(temp, 'w', zipfile.ZIP_DEFLATED) as z:
            info = zipfile.ZipInfo(filename)
            info.create_system = 3
            info.external_attr = 0o100600 << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, (json.dumps(data, indent=2)+'\n').encode())
        with zipfile.ZipFile(temp) as z:
            require(z.testzip() is None and json.loads(z.read(
                filename)) == data, 'Configuration backup verification failed')
        with temp.open('rb') as f:
            os.fsync(f.fileno())
        require(not dest.exists() and not dest.is_symlink(),
                'Configuration backup destination already exists')
        os.replace(temp, dest)
    finally:
        temp.unlink(missing_ok=True)
    return dest
