"""Private, verified ZIP backups of explicitly selected installation files."""

import hashlib
import json
import logging
import os
import tempfile
import zipfile
from pathlib import Path

from .payload import sha
from .safety import require

LOG = logging.getLogger("constellation")


# Preserve character data and template saves unless explicitly selected by policy.
BACKUP_TEMPLATE_SAVES = False
BACKUP_CHARACTER_DATA = False


def backup_selection(a, pfx, paths):
    # Only files in the action's removal/replacement plan; no hidden additions.
    return sorted({p for p in paths if p.is_file()
                   and (p.suffix.casefold() != '.sfs' or BACKUP_TEMPLATE_SAVES)
                   and (p.name != 'characters.json' or BACKUP_CHARACTER_DATA)})


def backup_files(a, game, pfx, paths):
    # Opt-in, private ZIP. No manager databases, unrelated saves or credentials
    # from other apps. May include Constellation login credentials.
    root = (a.backup_dir or Path(os.environ.get('XDG_STATE_HOME', str(Path.home(
    )/'.local/state')))/'constellation-installer/backups').expanduser().resolve()
    paths = backup_selection(a, pfx, paths)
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


def backup_steam_options(path, old, options, appid='1716740'):
    root = Path(os.environ.get('XDG_STATE_HOME', str(Path.home()/'.local/state'))
                ).expanduser().resolve()/'constellation-installer/backups'
    root.mkdir(parents=True, exist_ok=True)
    data = {'schema': 1, 'appid': appid, 'steam_account_id': path.parent.parent.name,
            'config': str(path), 'original': {'present': old is not None, 'value': old},
            'replacement': options}
    with tempfile.NamedTemporaryFile(prefix='.steam-launch-options-', suffix='.tmp', dir=root, delete=False) as f:
        temp = Path(f.name)
    dest = root/(temp.name[1:-4]+'.zip')
    try:
        with zipfile.ZipFile(temp, 'w', zipfile.ZIP_DEFLATED) as z:
            info = zipfile.ZipInfo('steam-launch-options.json')
            info.create_system = 3
            info.external_attr = 0o100600 << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, (json.dumps(data, indent=2)+'\n').encode())
        with zipfile.ZipFile(temp) as z:
            require(z.testzip() is None and json.loads(z.read(
                'steam-launch-options.json')) == data, 'Steam options backup verification failed')
        with temp.open('rb') as f:
            os.fsync(f.fileno())
        require(not dest.exists() and not dest.is_symlink(),
                'Steam backup destination already exists')
        os.replace(temp, dest)
    finally:
        temp.unlink(missing_ok=True)
    LOG.info('\nPrevious Steam launch options backed up to:\n  %s\n  Keep this private; launch arguments may contain sensitive values.\n', dest)
    return dest
