#!/usr/bin/env python3
"""Experimental Constellation installer for Steam/Proton. Python 3.9+.
Default: interactive wizard on a terminal; otherwise checks (diagnostic log only).
No downloads or registry edits. Steam config edits are optional and offline only.
"""
import argparse
import datetime
import fcntl
import hashlib
import json
import logging
import os
import re
import selectors
import shlex
import shutil
import subprocess
import struct
import sys
import tempfile
import threading
import time
import zipfile
from contextlib import ExitStack, contextmanager
from pathlib import Path

# Editable release policy: only exact archive-template saves are eligible.
# Character storage is not yet confirmed by the developers; preserve by default.
BACKUP_TEMPLATE_SAVES = False
PURGE_TEMPLATE_SAVES = True
BACKUP_CHARACTER_DATA = False
PURGE_CHARACTER_DATA = False
INSTALLER_VERSION = '14'
APP = '1716740'
CLIENT = Path('Data/SFSE/Plugins/ConstellationClient.dll')
# Release-independent dependency definition; Nexus identifiers are useful for
# manager integration. Actual game files are authoritative for compatibility.
DEPENDENCIES = (
    {'name': 'SFSE', 'nexus_mod_id': 106, 'url': 'https://www.nexusmods.com/starfield/mods/106',
     'files': ['sfse_loader.exe', 'sfse_{underscore}.dll']},
    {'name': 'Address Library', 'nexus_mod_id': 3256, 'url': 'https://www.nexusmods.com/starfield/mods/3256',
     'files': ['Data/SFSE/Plugins/versionlib-{dash}-0.bin']},
)


# ---- Package and Steam discovery ----

def dependency_paths(version):
    return [(entry, rel.format(underscore=version.replace('.', '_'), dash=version.replace('.', '-')))
            for entry in DEPENDENCIES for rel in entry['files']]


def vdf(path):
    """Parse quoted Steam KeyValues, including nested objects and comments."""
    tokens = re.findall(r'"(?:\\.|[^"\\])*"|//[^\n]*|[{}]|[^\s{}"]+',
                        path.read_text(encoding='utf-8-sig'))
    tokens = iter(t for t in tokens if not t.startswith('//'))

    def decode(t):
        return re.sub(r'\\([\\"])', r'\1', t[1:-1]) if t.startswith('"') else t

    def obj(nested=False):
        result = {}
        for k in tokens:
            if k == '}':
                if not nested:
                    raise ValueError('Unexpected closing brace')
                return result
            val = next(tokens, None)
            if val is None or val == '}':
                raise ValueError('Incomplete VDF')
            result[decode(k)] = obj(True) if val == '{' else decode(val)
        if nested:
            raise ValueError('Unclosed VDF object')
        return result
    return obj()


def discover(root_override):
    home = Path.home()
    roots = [root_override] if root_override else [home/'.steam/steam', home/'.steam/root',
                                                   Path(os.environ.get('XDG_DATA_HOME', str(
                                                       home/'.local/share')))/'Steam',
                                                   home/'.var/app/com.valvesoftware.Steam/data/Steam',
                                                   home/'.var/app/com.valvesoftware.Steam/.local/share/Steam']
    games, libraries, seen = {}, set(), set()
    for root in roots:
        LOG.debug("Steam root candidate (%s): %s",
                  "--steam-root" if root_override else "standard location", root)
        root = root.expanduser().resolve()
        if root in seen or not root.is_dir():
            LOG.debug("Steam root skipped (duplicate or missing): %s", root)
            continue
        LOG.debug("Steam root accepted: %s", root)
        seen.add(root)
        libs = {root}
        for cfg in (root/'steamapps/libraryfolders.vdf', root/'config/libraryfolders.vdf'):
            if not cfg.is_file():
                LOG.debug("Steam library configuration absent: %s", cfg)
                continue
            LOG.debug("Reading Steam library configuration: %s", cfg)
            data = vdf(cfg)
            data = data.get('libraryfolders', data.get('LibraryFolders', {}))
            for k, item in data.items():
                if not k.isdigit():
                    continue
                p = item.get('path') if isinstance(item, dict) else item
                if p:
                    lib_path = Path(p).expanduser().resolve()
                    LOG.debug(
                        "Steam library %s discovered from %s (entry %s)", lib_path, cfg, k)
                    libs.add(lib_path)
        libraries.update(libs)
        for lib in libs:
            manifest = lib/'steamapps'/f'appmanifest_{APP}.acf'
            if not manifest.is_file():
                LOG.debug("Starfield manifest absent: %s", manifest)
                continue
            LOG.debug("Reading Starfield manifest: %s", manifest)
            state = vdf(manifest).get('AppState', {})
            if state.get('appid') != APP or not state.get('installdir'):
                continue
            game = (lib/'steamapps/common'/state['installdir']).resolve()
            if (game/'Starfield.exe').is_file():
                games[game] = lib
                LOG.debug('Starfield path %s derived from %s (installdir=%s)',
                          game, manifest, state['installdir'])
            else:
                LOG.debug('Starfield executable absent: %s',
                          game/'Starfield.exe')
    return games, libraries


def sha(path):
    with path.open('rb') as f:
        h = hashlib.sha256()
        for chunk in iter(lambda: f.read(1024*1024), b''):
            h.update(chunk)
    return h.hexdigest().upper()


def winpath(pfx, path):
    path = path.resolve()
    try:
        return 'C:/' + path.relative_to((pfx/'drive_c').resolve()).as_posix()
    except ValueError:
        pass
    z = pfx/'dosdevices/z:'
    if not z.exists():
        raise ValueError(
            'No Z: drive mapping; configure it or use a custom mapping.')
    return 'Z:/' + path.relative_to(z.resolve()).as_posix()


# ---- Optional Amethyst RPC backend (experimental, protocol v1) ----
class RPC:
    def __init__(self, command, timeout=60, job_timeout=900):
        self.command = command
        self.timeout, self.job_timeout = timeout, job_timeout
        self.sequence = 0
        self.proc = None
        self.buffer = b''
        self.active_job = None

    def __enter__(self):
        self.proc = subprocess.Popen(self.command + ['headless', '--stdio'],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
        self.stderr_thread = threading.Thread(
            target=self._read_stderr, daemon=True)
        self.stderr_thread.start()
        self.selector = selectors.DefaultSelector()
        self.selector.register(self.proc.stdout, selectors.EVENT_READ)
        return self

    def _read_stderr(self):
        for line in self.proc.stderr:
            LOG.debug("Amethyst: %s", line.decode(
                "utf-8", errors="replace").rstrip())

    def __exit__(self, typ, val, tb):
        if self.active_job:
            LOG.warning(
                'RPC job may be unfinished. Inspect Amethyst job history before retrying: %s', self.active_job)
        self.selector.close()
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            # Do not silently kill a service with a potentially active mutation.
            LOG.warning(
                'Amethyst RPC service did not exit promptly; PID %s', self.proc.pid)
        self.proc.stdout.close()
        if self.proc.poll() is not None:
            self.stderr_thread.join(timeout=2)
            self.proc.stderr.close()

    def call(self, method, params=None):
        self.sequence += 1
        LOG.debug('RPC request: %s', method)
        req = {'jsonrpc': '2.0', 'id': self.sequence,
               'method': method, 'params': params or {}}
        self.proc.stdin.write((json.dumps(req)+'\n').encode())
        self.proc.stdin.flush()
        deadline = time.monotonic() + self.timeout
        while b'\n' not in self.buffer:
            left = deadline-time.monotonic()
            if left <= 0 or not self.selector.select(left):
                raise ValueError(
                    f'RPC timeout: {method}; do not blindly retry a mutation')
            chunk = os.read(self.proc.stdout.fileno(), 65536)
            if not chunk:
                raise ValueError(f'RPC service disconnected: {method}')
            self.buffer += chunk
            if len(self.buffer) > 64*1024*1024:
                raise ValueError('RPC response exceeds 64 MiB')
        line, self.buffer = self.buffer.split(b'\n', 1)
        res = json.loads(line)
        if res.get('jsonrpc') != '2.0' or res.get('id') != self.sequence:
            raise ValueError(f'Unexpected RPC response to {method}')
        if 'error' in res:
            raise ValueError(
                f'{method}: {json.dumps(res["error"], ensure_ascii=False)}')
        return res['result']

    def job(self, method, params):
        LOG.debug('RPC job: %s', method)
        labels = {
            'restore.start': 'Restoring current deployment...',
            'downloads.install.start': 'Importing Constellation...',
            'mods.set_enabled.start': 'Activating mod...',
            'plugins.set_enabled.start': 'Activating plugin...',
            'deploy.start': 'Deploying profile...'
        }
        if method == 'mods.remove.start':
            LOG.info('Removing Constellation through Amethyst...')
        elif method in ('mods.set_enabled.start', 'plugins.set_enabled.start') and all(
            not change['enabled'] for change in params['changes']
        ):
            LOG.info('Deactivating mod...' if method.startswith(
                'mods.') else 'Deactivating plugin...')
        elif method in labels:
            LOG.info(labels[method])
        job = self.call(method, params)['job']
        self.active_job = job['id']
        deadline = time.monotonic()+self.job_timeout
        while True:
            state = job['state']
            if state == 'succeeded':
                self.active_job = None
                return job.get('result') or {}
            if state in ('failed', 'cancelled', 'interrupted'):
                self.active_job = None
                LOG.debug('Failed RPC job: %s', json.dumps(
                    job, ensure_ascii=False))
                try:
                    events = self.call(
                        'jobs.events', {'job_id': job['id'], 'after': 0, 'wait_ms': 0})
                    LOG.debug('Failed RPC job events: %s',
                              json.dumps(events, ensure_ascii=False))
                except (ValueError, OSError, KeyError) as exc:
                    LOG.debug('Could not read job events: %s', exc)
                hint = ' Close Amethyst completely and inspect its job history before retrying.' if method == 'restore.start' else ''
                raise ValueError(
                    f'{method}: {state}: {job.get("error")}{hint}')
            if state == 'waiting_for_input' or time.monotonic() >= deadline:
                if job.get('cancellable'):
                    self.call('jobs.cancel', {'job_id': job['id']})
                raise ValueError(
                    f'{method}: {state} or timeout; inspect job {job["id"]} in Amethyst')
            if state not in ('queued', 'running'):
                raise ValueError(f'Unexpected job state {state}')
            time.sleep(.35)
            job = self.call('jobs.get', {'job_id': job['id']})['job']


# ---- Process, ownership and locking safeguards ----

def require(condition, message):
    if not condition:
        raise ValueError(message)


def closed_processes():
    found = []
    for proc in Path('/proc').glob('[0-9]*/cmdline'):
        if proc.parent.name == str(os.getpid()):
            continue
        try:
            args = proc.read_bytes().split(b'\0')
            names = [x.lower().replace(b'\\', b'/').rsplit(b'/', 1)[-1]
                     for x in args if x]
            # Match executable/script basenames and process comm; never exempt
            # a GUI merely because an unrelated argument contains "rpc".
            comm = (proc.parent/'comm').read_text().strip()
            def normalized(x): return re.sub(rb'[^a-z0-9]', b'', x.lower())
            known = {b'amethystmodmanager', b'amethystmodmanagerpy', b'amethystmodmanagergui',
                     b'amethystmodmanagerguipy', b'amethystmodmana', b'amethystmodmanagercli', b'amethystmodmanagerclipy'}
            gui = any(normalized(x) in known for x in names+[comm.encode()])
            cli = any(normalized(x) in (b'amethystmodmanagercli',
                      b'amethystmodmanagerclipy') for x in names)
            headless = cli and b'headless' in args and b'--stdio' in args
            game_running = any(x in (b'starfield.exe', b'sfse_loader.exe',
                               b'constellation launcher.exe') for x in names)
            if game_running or (gui and not headless):
                found.append(f'{proc.parent.name} ({comm})')
                LOG.debug('Blocking process PID=%s comm=%s executable/script names=%s',
                          proc.parent.name, comm, names)
        except OSError:
            pass
    require(
        not found, f'Close Starfield, Constellation and Amethyst GUI first (matching processes: {found})')


def probe_lock(staging):
    lock = staging/'.amethyst-operation.lock'
    if not lock.exists():
        return
    fd = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError(
                'Amethyst operation lock is held; close active operations')
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
    # This is only a preflight snapshot. Never hold the lock across RPC calls.


def config_paths(game, pfx, override):
    home = Path.home()
    roots = [override] if override else [Path(os.environ.get(
        'XDG_CONFIG_HOME', str(home/'.config')))/'AmethystModManager']
    if not override:
        roots += list((home/'.var/app').glob('*/config/AmethystModManager'))
    matches = []
    for root in roots:
        if not root:
            continue
        file = root.expanduser()/'games/Starfield/paths.json'
        LOG.debug('Amethyst configuration candidate (%s): %s',
                  '--amethyst-config' if override else 'standard location', file)
        if not file.is_file():
            LOG.debug('Amethyst configuration absent: %s', file)
            continue
        data = json.loads(file.read_text())
        LOG.debug('Amethyst paths from %s: game_path=%s; prefix_path=%s; staging_path=%s; deploy_mode=%s', file, data.get(
            'game_path'), data.get('prefix_path'), data.get('staging_path'), data.get('deploy_mode'))
        if Path(data.get('game_path', '')).resolve() == game and Path(data.get('prefix_path', '')).resolve() == pfx:
            matches.append((file, data))
            LOG.debug(
                "Amethyst configuration matched Steam game and prefix: %s", file)
        else:
            LOG.debug(
                "Amethyst configuration does not match selected game/prefix: %s", file)
    require(len(matches) == 1,
            'Cannot uniquely match Amethyst paths.json to discovered Steam game/prefix; use --amethyst-config')
    return matches[0]


def manager_inventory(game, override=None):
    """Read only: distinguish configured games from staged Constellation mods."""
    roots = [Path(os.environ.get('XDG_CONFIG_HOME', str(
        Path.home()/'.config')))/'AmethystModManager']
    roots += list((Path.home()/'.var/app').glob('*/config/AmethystModManager'))
    if override:
        roots.append(override.expanduser())
    staging_roots = set()
    names = set()
    for root in sorted(set(roots)):
        f = root/'games/Starfield/paths.json'
        LOG.debug('Checking Amethyst ownership configuration: %s', f)
        if not f.is_file():
            continue
        cfg = json.loads(f.read_text())
        if Path(cfg.get('game_path', '')).resolve() != game:
            continue
        require(bool(cfg.get('staging_path')),
                f'Amethyst staging path absent in {f}')
        staging = Path(cfg['staging_path']).resolve()
        require(staging.is_dir(),
                f'Amethyst staging directory unavailable: {staging}')
        staging_roots.add(staging)
        LOG.debug('Amethyst configuration matched %s; staging=%s', f, staging)
        probe_lock(staging)
        mods = staging/'mods'
        if mods.is_dir():
            for mod in mods.iterdir():
                if mod.is_dir() and any(x.is_file() and x.name.casefold() == 'constellationclient.dll' for x in mod.rglob('*')):
                    names.add(mod.name)
                    LOG.debug('Managed Constellation candidate: %s', mod)
    return staging_roots, names


@contextmanager
def direct_manager_guard(staging_roots):
    # Direct filesystem writes only. Never hold these locks across RPC calls.
    with ExitStack() as stack:
        for staging in sorted(staging_roots):
            lock = staging/'.amethyst-operation.lock'
            fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            stack.callback(os.close, fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError(
                    'Amethyst operation lock is held; close active operations')
            stack.callback(fcntl.flock, fd, fcntl.LOCK_UN)
            require(os.fstat(fd).st_ino == lock.lstat().st_ino and os.fstat(
                fd).st_dev == lock.lstat().st_dev, 'Amethyst operation lock changed')
        yield


# ---- Release archive and integrity verification ----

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


# ---- Linux-only launcher compatibility ----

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


def compatibility_plan(archive, game, pfx, launcher, update, with_ncrypt=False):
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
        entry = ownership(game, pfx)['files'].get(str(dst), {})
        require(entry.get('kind') == 'launcher' and entry.get('sha256') == old,
                'Different unowned or modified ncrypt.dll: inspect/remove it manually before installing')
        require(update, 'Bundled NCrypt differs; use --update explicitly')
    else:
        old = None
    LOG.info(
        '  [PLAN] Application-local NCrypt backport (tested on Proton 11.0-3 x64)')
    return [(dst, dll, None, old)]


def launch_options(launcher, with_ncrypt=False):
    code = ('args=("$@"); for i in "${!args[@]}"; do if [[ "${args[$i]}" == *Starfield.exe ]]; then '
            'args[$i]='+shlex.quote(str(launcher)) +
            '; exec "${args[@]}"; fi; done; '
            'echo "Starfield executable not found in Steam command" >&2; exit 1')
    override = 'WINEDLLOVERRIDES="ncrypt=n" ' if with_ncrypt else ''
    return override+'env -u DOTNET_ROOT -u DOTNET_BUNDLE_EXTRACT_BASE_DIR bash -c '+shlex.quote(code)+' -- %command%'


# ---- Optional offline Steam launch options ----

def steam_running():
    """Conservative process snapshot; Steam must stay closed during the edit."""
    names = {b'steam', b'steam.exe', b'steam.sh', b'steamwebhelper', b'steamwebhelper.exe',
             b'steam-runtime-launcher-service'}
    for proc in Path('/proc').glob('[0-9]*'):
        try:
            if proc.stat().st_uid != os.getuid():
                continue
            comm = (proc/'comm').read_bytes().strip().lower()
            args = (proc/'cmdline').read_bytes().split(b'\0')
            basenames = {arg.rsplit(b'/', 1)[-1].lower() for arg in args[:2]}
            if comm in names or comm == b'steam-runtime-l' or basenames & names:
                return True
        except FileNotFoundError:
            continue
        except OSError:
            # Unreadable same-user process: cannot establish safe offline state.
            return True
    return False


def steam_config_path(a):
    home = Path.home()
    roots = [a.steam_root] if a.steam_root else [home/'.steam/steam', home/'.steam/root',
                                                 Path(os.environ.get('XDG_DATA_HOME', str(
                                                     home/'.local/share')))/'Steam',
                                                 home/'.var/app/com.valvesoftware.Steam/data/Steam',
                                                 home/'.var/app/com.valvesoftware.Steam/.local/share/Steam']
    paths = set()
    for root in {p.expanduser().resolve() for p in roots}:
        for path in (root/'userdata').glob('*/config/localconfig.vdf'):
            account = path.parent.parent.name
            if not account.isascii() or not account.isdecimal() or account == '0':
                continue
            if a.steam_account and account != a.steam_account:
                continue
            if path.is_file():
                paths.add(path)
    require(len(paths) == 1, 'Cannot uniquely select Steam user config; use --steam-root / --steam-account ACCOUNT_ID or configure manually')
    return paths.pop()


def steam_config_snapshot(path):
    require(path.resolve() == path and not path.is_symlink(),
            'Unsafe Steam config path')
    with path.open('rb') as f:
        st = os.fstat(f.fileno())
        require(st.st_uid == os.getuid() and st.st_nlink == 1,
                'Steam config is not an exclusively owned file')
        raw = f.read()
        end = os.fstat(f.fileno())

    def identity(s): return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns,
                             s.st_ctime_ns, s.st_mode, s.st_uid, s.st_gid, s.st_nlink)
    require(identity(st) == identity(end) == identity(
        path.stat()), 'Steam config changed while reading')
    return raw, identity(st)


def steam_vdf_launch_options(raw, options):
    """Return old value (None=absent) and new bytes; edit only the exact app key.

    Reject unknown syntax, duplicate keys on the selected path and missing app
    sections instead of rewriting the document or inventing a Steam account.
    """
    text = raw.decode('utf-8-sig')
    bom = b'\xef\xbb\xbf' if raw.startswith(b'\xef\xbb\xbf') else b''
    pattern = re.compile(r'\s+|//[^\r\n]*|"(?:\\.|[^"\\])*"|[{}]')
    tokens = []
    pos = 0
    while pos < len(text):
        match = pattern.match(text, pos)
        require(match is not None,
                'Unsupported Steam VDF syntax; configure manually')
        s = match.group()
        if not s.isspace() and not s.startswith('//'):
            tokens.append((s, match.start(), match.end()))
        pos = match.end()
    index = 0

    def decode(s):
        return re.sub(r'\\([\\"])', r'\1', s[1:-1])

    def obj(nested=False):
        nonlocal index
        rows = []
        while index < len(tokens):
            key = tokens[index]
            index += 1
            if key[0] == '}':
                require(nested, 'Unexpected closing Steam VDF brace')
                return rows, key[1]
            require(key[0].startswith('"') and index <
                    len(tokens), 'Invalid Steam VDF key')
            val = tokens[index]
            index += 1
            if val[0] == '{':
                rows.append((decode(key[0]), obj(True), key, val))
            else:
                require(val[0].startswith('"'), 'Invalid Steam VDF value')
                rows.append((decode(key[0]), decode(val[0]), key, val))
        require(not nested, 'Unclosed Steam VDF object')
        return rows, len(text)
    rows, _ = obj()
    for name in ('UserLocalConfigStore', 'Software', 'Valve', 'Steam', 'apps', APP):
        found = [row for row in rows if row[0].casefold() == name.casefold()]
        require(len(found) == 1 and isinstance(
            found[0][1], tuple), f'Missing or ambiguous Steam VDF section: {name}')
        rows, close = found[0][1]
    found = [row for row in rows if row[0].casefold() == 'launchoptions']
    require(len(found) <= 1 and (not found or isinstance(
        found[0][1], str)), 'Ambiguous Steam LaunchOptions')
    quoted = '"' + options.replace('\\', '\\\\').replace('"', '\\"') + '"'
    old = found[0][1] if found else None
    if old == options:
        return old, raw
    if found:
        _, _, _, val = found[0]
        new = text[:val[1]] + quoted + text[val[2]:]
    else:
        # Insert before the closing brace, preserving every existing byte.
        newline = '\r\n' if '\r\n' in text else '\n'
        line_start = text.rfind('\n', 0, close) + 1
        indent = text[line_start:close]
        if indent.strip():
            new = text[:close] + newline + '\t"LaunchOptions"\t\t' + \
                quoted + newline + text[close:]
        else:
            new = text[:line_start] + indent + '\t"LaunchOptions"\t\t' + \
                quoted + newline + text[line_start:]
    return old, bom + new.encode('utf-8')


def steam_options_plan(a, launcher):
    if not a.install or not (a.wizard or a.set_steam_launch_options):
        return None
    if steam_running():
        LOG.info('\nSteam is running. Launch options will need to be set manually.\n')
        return None
    try:
        path = steam_config_path(a)
        snapshot = steam_config_snapshot(path)
        options = launch_options(launcher, a.with_ncrypt)
        old, new = steam_vdf_launch_options(snapshot[0], options)
    except (OSError, ValueError, RecursionError) as exc:
        LOG.warning('\nAutomatic Steam configuration unavailable: %s\n', exc)
        return None
    if new == snapshot[0]:
        LOG.info('\nSteam launch options already match for account %s.\n',
                 path.parent.parent.name)
        return (path, snapshot, old, new, options)
    LOG.info('\nOptional Steam launch options change — account %s',
             path.parent.parent.name)
    # Old options may contain private values; don't write them to diagnostics.
    if sys.stdin.isatty():
        print('Current:  '+(repr(old) if old is not None else '(not set)'))
    LOG.info('Proposed: %s\nPrevious options will be backed up automatically. Keep Steam closed.\n', options)
    if not a.set_steam_launch_options:
        if not sys.stdin.isatty() or confirm("Replace Steam launch options automatically?", default=False):
            return None
    return (path, snapshot, old, new, options)


def backup_steam_options(path, old, options):
    root = Path(os.environ.get('XDG_STATE_HOME', str(Path.home()/'.local/state'))
                ).expanduser().resolve()/'constellation-installer/backups'
    root.mkdir(parents=True, exist_ok=True)
    data = {'schema': 1, 'appid': APP, 'steam_account_id': path.parent.parent.name,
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


def finish_steam_options(a, launcher, plan):
    options = launch_options(launcher, a.with_ncrypt)
    if plan is not None:
        path, snapshot, old, new, desired = plan
        try:
            require(not steam_running(), 'Steam started after the preview')
            require(steam_config_snapshot(path) == snapshot,
                    'Steam config changed after the preview')
            require(desired == options,
                    'Launch options changed after the preview')
            if new != snapshot[0]:
                backup_steam_options(path, old, options)
                with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
                    temp = Path(f.name)
                    try:
                        f.write(new)
                        # Preserve original mode and group; refuse if not possible.
                        os.fchown(f.fileno(), -1, snapshot[1][7])
                        os.fchmod(f.fileno(), snapshot[1][5] & 0o777)
                        f.flush()
                        os.fsync(f.fileno())
                        require(steam_config_snapshot(path) == snapshot and not steam_running(
                        ), 'Steam or its config changed before replacement')
                        os.replace(temp, path)
                    finally:
                        temp.unlink(missing_ok=True)
            LOG.info('\nSteam launch options configured for account %s.\n',
                     path.parent.parent.name)
            return
        except (OSError, ValueError, zipfile.BadZipFile) as exc:
            LOG.warning('\nSteam configuration was not completed: %s\n', exc)
    LOG.info('\n%s\nACTION REQUIRED — Steam launch options\n\nSteam > Starfield > Properties > Launch Options\nReplace the existing options with:\n\n%s\n\n%s\n', '='*64, options, '='*64)


# ---- Local launcher, saves and ownership manifest ----

def common_plan(archive, game, pfx, files, update, with_ncrypt=False):
    user = pfx/'drive_c/users/steamuser'
    local = user/'AppData/Local'
    config = local/'Constellation'
    launcher = local/'Programs/Constellation/Constellation Launcher.exe'
    saves = user/'Documents/My Games/Starfield/Saves'
    require(user.is_dir(), 'Expected Proton steamuser account is absent')
    require((archive/'launcher/Constellation Launcher.exe').is_file(),
            'Launcher missing from archive')
    shipped = sorted((archive/'saves').glob('*.sfs'))
    require(bool(shipped), 'No starting save in archive')
    settings = {'MasterUrl': 'http://play.projectconstellations.com:5210',
                'SfsePath': winpath(pfx, game/'sfse_loader.exe'), 'DllPath': winpath(pfx, game/CLIENT)}
    receipt = {'Files': [{'Path': str(r).replace(
        '/', '\\'), 'Sha256': h, 'Preexisting': False} for _, r, h in files]}
    plan = []
    for f in sorted((archive/'launcher').iterdir()):
        if not f.is_file():
            continue
        require(f.name.casefold() != 'ncrypt.dll',
                'Put NCrypt in linux-compat, not launcher/')
        dst = launcher.parent/f.name
        if dst.exists() and sha(dst) == sha(f):
            continue
        require(not dst.exists() or update,
                f'Launcher differs: {dst}; use --update explicitly')
        plan.append((dst, f, None, sha(dst) if dst.exists() else None))
    plan.extend(compatibility_plan(archive, game,
                pfx, launcher, update, with_ncrypt))
    for f in shipped:
        dst = saves/f.name
        if not dst.exists():
            plan.append((dst, f, None, sha(dst) if dst.exists() else None))
        elif sha(dst) != sha(f):
            LOG.debug('Preserving existing save: %s', dst)
    for dst, data in ((config/'launcher-settings.json', settings), (config/'install-receipt.json', receipt)):
        if dst.exists():
            old = json.loads(dst.read_text(encoding='utf-8-sig'))
            if dst.name.startswith('launcher'):
                def canon(x): return str(x).replace('\\', '/').casefold()
                require(all(canon(old.get(k)) == canon(settings[k]) for k in (
                    'SfsePath', 'DllPath')), 'Existing launcher settings reference another game; resolve manually')
                continue  # Never replace existing credentials or preferences.

            def norm(x): return sorted(x.get('Files', []),
                                       key=lambda e: e['Path'].casefold())
            if norm(old) == norm(data):
                continue
            require(update, 'Existing receipt differs; use --update explicitly')
        plan.append((dst, None, data, sha(dst) if dst.exists() else None))
    return launcher, plan


def ownership_path(pfx):
    return pfx/'drive_c/users/steamuser/AppData/Local/Constellation/linux-install-ownership.json'


def atomic_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    require(not path.is_symlink(), f'Refusing symlink: {path}')
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write((json.dumps(data, indent=2)+'\n').encode())
            f.flush()
            os.fsync(f.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def ownership(game, pfx):
    path = ownership_path(pfx)
    data = json.loads(path.read_text()) if path.exists() else {
        'schema': 1, 'game': str(game), 'prefix': str(pfx), 'files': {}}
    require(data.get('schema') == 1 and data.get('game') == str(game) and data.get('prefix') == str(
        pfx) and isinstance(data.get('files'), dict), 'Ownership manifest belongs to another installation or is invalid')
    return data


def apply_common(plan, pfx, game, manual=False):
    # No automatic backups. Each replacement is atomic; previous successful writes
    # are tracked individually. No cross-operation transaction is promised.
    data = ownership(game, pfx)
    for dst, source, content, expected in plan:
        compat_digest = None
        if source and source.name == 'ncrypt.dll' and source.parent.name == 'linux-compat':
            require(compatibility_payload(source.parent.parent)
                    == source, 'Compatibility source changed')
            compat_digest = sha(source)
            require(dst.resolve() == dst and (not dst.exists() or dst.stat().st_nlink == 1),
                    f'Unsafe NCrypt destination: {dst}')
        dst.parent.mkdir(parents=True, exist_ok=True)
        require(not dst.is_symlink(), f'Refusing symlink: {dst}')
        require((sha(dst) if dst.exists() else None) ==
                expected, f'File changed since planning: {dst}')
        with tempfile.NamedTemporaryFile(dir=dst.parent, delete=False) as tmp:
            temp = Path(tmp.name)
            try:
                if source:
                    with source.open('rb') as f:
                        shutil.copyfileobj(f, tmp)
                else:
                    tmp.write((json.dumps(content, indent=2)+'\n').encode())
                tmp.flush()
                os.fsync(tmp.fileno())
                digest = sha(temp)
                require(compat_digest is None or digest ==
                        compat_digest, "NCrypt source changed during copy")
                if expected is None:
                    with dst.open('xb') as f, temp.open('rb') as inp:
                        shutil.copyfileobj(inp, f)
                else:
                    os.replace(temp, dst)
                # Preserve saves and settings even if created by us. Track only
                # removable client, launcher, and receipt files.
                local = pfx/'drive_c/users/steamuser/AppData/Local'
                kind = None
                if manual and dst.is_relative_to(game):
                    kind = 'client'
                elif dst.parent == local/'Programs/Constellation':
                    kind = 'launcher'
                elif dst == local/'Constellation/install-receipt.json':
                    kind = 'receipt'
                if kind:
                    data['files'][str(dst)] = {'sha256': digest, 'kind': kind}
                    atomic_json(ownership_path(pfx), data)
                LOG.debug('Wrote: %s', dst)
            finally:
                temp.unlink(missing_ok=True)


# ---- Managed and standalone removal ----

class ManagedRemoval:
    """Plan native removal without editing Amethyst's files or holding its locks.

    Shared/linked mods and ambiguous ownership require manual resolution. Never
    switch a user's currently deployed profile just to uninstall a mod.
    """

    REQUIRED = {
        'games.get', 'profiles.list', 'mods.list', 'mods.remove.start',
        'mods.set_enabled.start', 'plugins.list.start', 'plugins.set_enabled.start',
        'restore.start', 'deploy.start', 'jobs.get', 'jobs.list',
        'jobs.cancel', 'launch.active.list',
    }

    def __init__(self, rpc, game, staging, args, detected_names):
        self.rpc = rpc
        self.game = game
        self.staging = staging
        self.args = args
        self.detected_names = detected_names
        self.scope = {'game': APP, 'profile': args.profile}
        handshake = rpc.call('system.handshake', {'protocol_version': 1})
        require(handshake['protocol']['version'] ==
                1, 'Unsupported Amethyst protocol')
        catalogue = {item['name']
                     for item in rpc.call('system.schema.get')['methods']}
        require(self.REQUIRED <= catalogue, 'Amethyst removal API unavailable: ' +
                str(sorted(self.REQUIRED - catalogue)))

    def inventory(self):
        """Return a comparable snapshot, including other profiles' references."""
        rpc = self.rpc
        closed_processes()
        probe_lock(self.staging)
        require(not rpc.call('jobs.list', {'active_only': True})[
                'jobs'], 'RPC jobs already active')
        require(not rpc.call('launch.active.list', {'game': APP})[
                'launches'], 'Amethyst managed game launch active')
        game = rpc.call('games.get', {'game': APP, 'allow_cached': False})[
            'game']
        require(game['configured'] and Path(game['game_path']).resolve(
        ) == self.game, 'RPC game path does not match discovered Steam game')
        profiles = rpc.call('profiles.list', {'game': APP, 'allow_cached': False})[
            'profiles']
        byname = {profile['name']: profile for profile in profiles}
        require(self.args.profile in byname,
                'Target profile absent; select an existing --profile')
        require(not byname[self.args.profile].get(
            'is_group'), 'Profile groups are not supported')
        rows = {}
        for profile in byname:
            rows[profile] = rpc.call(
                'mods.list', {'game': APP, 'profile': profile, 'allow_cached': False})['mods']
        return game, rows

    @staticmethod
    def is_client(row):
        # Do not rely on a display name: inspect the expected client location.
        if row.get('kind') != 'mod' or not row.get('path'):
            return False
        root = Path(row['path'])
        return any((root / rel).is_file() for rel in (CLIENT, Path(*CLIENT.parts[1:])))

    def plan(self):
        game, rows = self.inventory()
        target = self.args.profile
        candidates = [row for row in rows[target] if self.is_client(row)]
        if self.args.mod_name:
            candidates = [row for row in candidates if row['name']
                          == self.args.mod_name]
            require(
                candidates, 'Specified mod is not a verified Constellation client in the selected profile')
        if not candidates:
            elsewhere = [(profile, row['name']) for profile, mods in rows.items()
                         for row in mods if self.is_client(row)]
            require(not elsewhere and not self.detected_names,
                    'Constellation exists outside the selected profile or is not in its RPC inventory; select its owning --profile or inspect Amethyst')
            return None
        require(len(candidates) == 1,
                'Multiple Constellation mods found; select one with --mod-name')
        row = candidates[0]
        name = row['name']
        path = Path(row['path']).resolve()
        require(any((path / rel).is_file() for rel in
                    (Path('ConstellationMP.esm'), Path('Data/ConstellationMP.esm'))),
                'Client folder has no ConstellationMP.esm; inspect the mod in Amethyst')
        # Do not delete a combined mod that also supplies a prerequisite.
        for file in path.rglob('*'):
            if file.is_file():
                filename = file.name.casefold()
                require(not (filename == 'sfse_loader.exe'
                             or re.fullmatch(r'sfse_.*\.dll', filename)
                             or re.fullmatch(r'versionlib-.*\.bin', filename)),
                        'Selected mod also contains a dependency; remove it manually in Amethyst')
        link = row.get('link') or {}
        require(not row.get('locked') and not link.get('read_only') and not link.get('source') and not link.get(
            'targets'), 'Mod is locked, shared or linked; remove it in Amethyst instead')
        for profile, mods in rows.items():
            for other in mods:
                if profile == target and other['name'] == name:
                    continue
                if other.get('kind') != 'mod':
                    continue
                other_path = other.get('path')
                require(not (other['name'] == name or (other_path and Path(other_path).resolve(
                ) == path)), f'Mod may be shared with {profile}; remove it in Amethyst instead')
                require(not (profile == target and other.get('enabled') and self.is_client(
                    other)), 'Another Constellation client is enabled; resolve duplicates in Amethyst first')
        active = bool(game.get('deploy_active'))
        deployed = game.get('last_deployed_profile')
        require(not active or deployed == target,
                'Another profile is deployed; restore it or select the correct --profile before removal')
        # Inventory resolution is intentionally allowed to fail on a busy filegraph.
        plugins = self.rpc.job('plugins.list.start', self.scope)
        LOG.debug('Plugin inventory for removal: %s',
                  json.dumps(plugins, ensure_ascii=False))
        require(isinstance(plugins.get('plugins'), list),
                'Unexpected plugin inventory; refusing to guess plugin state')
        # Plugin job results are less tightly specified than request schemas.
        # Accept a name or filename field, but never guess an activation state.
        matches = []
        for plugin in plugins['plugins']:
            require(isinstance(plugin, dict),
                    'Unexpected plugin inventory entry')
            plugin_name = plugin.get('name') or plugin.get('filename')
            if isinstance(plugin_name, str) and plugin_name.casefold() == 'constellationmp.esm':
                matches.append((plugin_name, plugin))
        require(len(matches) <= 1, 'Ambiguous Constellation plugin inventory')
        if matches:
            require(isinstance(matches[0][1].get(
                'enabled'), bool), 'Unknown plugin activation state')
        require(not row.get('enabled') or matches,
                'Enabled Constellation mod has no plugin inventory entry; inspect Amethyst')
        return (name, str(path), bool(row.get('enabled')),
                matches[0][0] if matches and matches[0][1]['enabled'] else None,
                active, deployed)

    def apply(self, plan):
        """Revalidate the preview, then delegate every mutation to the service."""
        require(self.plan() == plan,
                'Amethyst state changed since preview; rerun uninstall')
        name, path, enabled, plugin, active, _ = plan
        if plugin:
            self.rpc.job('plugins.set_enabled.start', {
                         **self.scope, 'changes': [{'name': plugin, 'enabled': False}]})
        if active:
            closed_processes()
            self.rpc.job('restore.start', self.scope)
        if enabled:
            self.rpc.job('mods.set_enabled.start', {
                         **self.scope, 'changes': [{'name': name, 'enabled': False}]})
        self.rpc.job('mods.remove.start', {
                     **self.scope, 'mods': [name], 'confirm': True})
        remaining = self.rpc.call(
            'mods.list', {**self.scope, 'allow_cached': False})['mods']
        require(not any(row.get('kind') == 'mod' and row['name'] == name for row in remaining),
                'Amethyst still lists the removed mod; inspect its job history')
        if active:
            closed_processes()
            self.rpc.job('deploy.start', {
                         **self.scope, 'options': {'backup': False, 'root_folder_enabled': True}})
        require(not (self.game / CLIENT).exists(),
                'Client still exists in game directory after managed removal; inspect Amethyst before retrying')
        LOG.info('Removed "%s" through Amethyst.', name)


def uninstall(game, pfx, a):
    """Keep the RPC session alive across the removal preview and confirmation."""
    closed_processes()
    roots, names = manager_inventory(game, a.amethyst_config)
    with ExitStack() as stack:
        removal = None
        managed_plan = None
        if a.uninstall and a.amethyst:
            require(roots, 'No Amethyst configuration matched the selected game')
        if a.uninstall and roots:
            require(len(
                roots) == 1, 'Multiple Amethyst staging roots; resolve ownership in Amethyst first')
            _, config = config_paths(game, pfx, a.amethyst_config)
            staging = Path(config['staging_path']).resolve()
            require(staging in roots, 'Amethyst configuration changed')
            # Manual installations are tracked separately; still inspect RPC to
            # catch profile-specific mods that the shared staging scan misses.
            command = shlex.split(a.amethyst_cli)
            require(command, 'Empty CLI command')
            rpc = stack.enter_context(RPC(command, job_timeout=a.job_timeout))
            removal = ManagedRemoval(rpc, game, staging, a, names)
            managed_plan = removal.plan()
            require(not (a.manual_client and managed_plan),
                    'Managed Constellation detected; omit --manual-client to remove it through Amethyst')
        return uninstall_files(game, pfx, a, removal, managed_plan)


def uninstall_files(game, pfx, a, removal, managed_plan):
    """Build the combined removal plan and apply only after confirmation."""
    closed_processes()
    data = ownership(game, pfx)
    local = pfx/'drive_c/users/steamuser/AppData/Local'
    staging_roots, manager_mods = manager_inventory(game, a.amethyst_config)
    manager = bool(manager_mods or managed_plan)
    config = local/'Constellation'
    session = pfx/'drive_c/users/steamuser/Documents/My Games/Starfield/Constellation'
    launcher = local/'Programs/Constellation/Constellation Launcher.exe'
    # These three exact paths belong to the launcher lifecycle, not to an
    # immutable release. Never recurse or accept arbitrary executable names.
    mutable_launcher = {launcher, launcher.with_name(launcher.name+'.new'),
                        launcher.with_name(launcher.name+'.bak-update')}

    def safe_file(path):
        return (not path.is_symlink() and path.resolve() == path
                and path.is_file() and path.stat().st_nlink == 1)

    # Adoption is optional. Only consult package files if an eligible local
    # candidate actually needs evidence; missing/bad evidence never blocks
    # removal of already-owned files or the independently identified RPC mod.
    if a.adopt_existing and a.uninstall:
        archive = a.archive.expanduser().resolve()
        entries = data['files']

        def untracked(path):
            return str(path) not in entries and safe_file(path)
        receipt = config/'install-receipt.json'
        if not staging_roots or untracked(receipt):
            try:
                package_files = payload(archive)
            except (OSError, ValueError) as exc:
                LOG.warning(
                    'Archive client evidence unavailable; skipping archive-based client/receipt adoption: %s', exc)
            else:
                if not staging_roots:
                    for source, rel, digest in package_files:
                        dst = game/rel
                        if untracked(dst) and sha(dst) == digest:
                            entries[str(dst)] = {
                                'sha256': digest, 'kind': 'client'}
                if untracked(receipt):
                    try:
                        old = json.loads(
                            receipt.read_text(encoding='utf-8-sig'))
                        expected = {str(r).replace(
                            '/', '\\').casefold(): h for _, r, h in package_files}
                        actual = {str(x['Path']).replace(
                            '/', '\\').casefold(): x['Sha256'].upper() for x in old.get('Files', [])}
                        if actual == expected:
                            entries[str(receipt)] = {'sha256': sha(
                                receipt), 'kind': 'receipt'}
                    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
                        LOG.warning(
                            'Cannot verify legacy receipt; preserving it: %s', exc)
        # Only exact matches for auxiliary launcher files, never unknown files.
        if launcher.parent.is_dir():
            for dst in sorted(launcher.parent.iterdir()):
                if dst in mutable_launcher or dst.name.casefold() == 'ncrypt.dll' or not untracked(dst):
                    continue
                source = archive/'launcher'/dst.name
                try:
                    if source.is_file() and not source.is_symlink() and sha(dst) == sha(source):
                        entries[str(dst)] = {'sha256': sha(
                            dst), 'kind': 'launcher'}
                except OSError as exc:
                    LOG.warning(
                        'Cannot verify legacy launcher file; preserving %s: %s', dst, exc)
        dst = launcher.parent/'ncrypt.dll'
        if untracked(dst):
            try:
                source = compatibility_payload(archive)
            except (OSError, ValueError) as exc:
                LOG.warning(
                    'NCrypt bundle unavailable or invalid; preserving untracked DLL: %s', exc)
            else:
                if sha(dst) == sha(source):
                    entries[str(dst)] = {'sha256': sha(
                        dst), 'kind': 'launcher'}
                else:
                    LOG.warning(
                        'Untracked NCrypt differs from bundle; preserving: %s', dst)
    planned = []
    if a.uninstall:
        # Explicit uninstall authorizes the canonical launcher and its known
        # self-update artifacts, even if untracked or changed since install.
        # Snapshot current hashes and revalidate before deletion.
        for dst in sorted(mutable_launcher):
            if safe_file(dst):
                planned.append((dst, {'sha256': sha(dst), 'kind': 'launcher'}))
                LOG.debug('Selected launcher lifecycle file: %s', dst)
            elif dst.exists() or dst.is_symlink():
                LOG.warning(
                    'KEEP unsafe/linked launcher lifecycle file: %s', dst)
        for raw, entry in data['files'].items():
            dst = Path(raw)
            if dst in mutable_launcher:
                continue
            kind = entry['kind']
            allowed = (kind == 'client' and dst.is_relative_to(game/'Data') and not manager
                       or kind == 'launcher' and dst.parent == launcher.parent
                       or kind == 'receipt' and dst == config/'install-receipt.json')
            if not allowed or not safe_file(dst) or sha(dst) != entry['sha256']:
                LOG.debug(
                    'KEEP (missing, modified, linked or manager-owned): %s', dst)
                continue
            planned.append((dst, entry))
        dll = launcher.parent/'ncrypt.dll'
        if (dll.exists() or dll.is_symlink()) and not any(dll == dst for dst, _ in planned):
            LOG.info('Preserving unverified/modified NCrypt DLL: %s', dll)
        if not ownership_path(pfx).exists():
            LOG.debug('No ownership manifest found.')
    extra = []

    def add_extra(path):
        require(path.resolve() == path and not path.is_symlink() and path.is_file(
        ) and path.stat().st_nlink == 1, f'Unsafe purge target: {path}')
        if not any(path == dst for dst, _ in planned) and not any(path == dst for dst, _ in extra):
            extra.append((path, sha(path)))
    if a.purge:
        # Allowlist only; unknown application files are retained for review.
        for name in ('launcher-settings.json', 'cst-launch.txt') + (('characters.json',) if PURGE_CHARACTER_DATA else ()):
            path = config/name
            if path.exists():
                add_extra(path)
        for folder in (config/'stubs', session):
            if folder.exists():
                require(folder.resolve() == folder and not folder.is_symlink(
                ), f'Unsafe purge directory: {folder}')
                for path in sorted(folder.rglob('*')):
                    require(not path.is_symlink(),
                            f'Symlink in purge directory: {path}')
                    if path.is_file():
                        add_extra(path)
        if PURGE_TEMPLATE_SAVES:
            templates = a.archive.expanduser().resolve()/'saves'
            if not templates.is_dir():
                LOG.warning(
                    'Archive save templates unavailable; preserving installed saves.')
            for source in sorted(templates.glob('*.sfs')):
                dst = session.parent/'Saves'/source.name
                try:
                    matches = safe_file(source) and safe_file(
                        dst) and sha(dst) == sha(source)
                except OSError as exc:
                    LOG.warning(
                        'Cannot verify template save; preserving %s: %s', dst, exc)
                    continue
                if matches:
                    add_extra(dst)
                elif dst.exists():
                    LOG.debug('KEEP modified or unsafe template save: %s', dst)
    selected = [dst for dst, _ in planned]+[dst for dst, _ in extra]
    LOG.info('\nPlanned changes — no installation files have been modified.')
    LOG.info('* selected for removal')
    preview_group('Launcher and self-update artifacts',
                  [dst for dst, _ in planned if dst in mutable_launcher])
    preview_group('Other installed Constellation files', [
                  dst for dst, _ in planned if dst not in mutable_launcher])
    preview_group('Constellation data', [dst for dst, _ in extra])
    retained = []
    for candidate in (launcher, config/'install-receipt.json', config/'launcher-settings.json', config/'characters.json', config/'cst-launch.txt', config/'stubs', session):
        if candidate.exists() and candidate not in selected and not any(candidate in x.parents for x in selected):
            retained.append(candidate)
            LOG.debug('Preserved: %s', candidate)
    if a.uninstall and not a.purge and any(x not in (launcher, config/'install-receipt.json') for x in retained):
        LOG.info(
            '\nApplication data remains. Use Purge Constellation data to review its removal.')
    if a.purge:
        if not PURGE_CHARACTER_DATA and (config/'characters.json').exists():
            LOG.info('\nCharacter data is preserved by the current policy.')
        if not a.uninstall:
            LOG.info(
                'Installed launcher, client and installation receipt are preserved.')
    LOG.info('Dependencies, unrelated saves and other Amethyst mods are preserved.')
    if a.uninstall:
        LOG.info('\nACTION REQUIRED — Restore or remove Steam launch options manually. Shared prefix dependencies are retained.\n')
        if managed_plan:
            name, path, enabled, plugin, active, _ = managed_plan
            LOG.info('\nAmethyst — profile: %s', a.profile)
            if plugin:
                LOG.info('  * Disable %s', plugin)
            if active:
                LOG.info('  * Restore current deployment')
            if enabled:
                LOG.info('  * Disable "%s"', name)
            LOG.info('  * Remove "%s"', name)
            LOG.info('    %s', path)
            if active:
                LOG.info('  * Redeploy profile: %s', a.profile)
            LOG.info(
                '  Amethyst mods are not included in the optional file backup.')
    if not selected and not managed_plan:
        LOG.info('Nothing eligible for removal.')
        return 0
    if a.dry_run:
        LOG.info('Preview only; no files or mods removed or backed up.')
        return 0
    backup = backup_selection(a, pfx, selected)
    if backup:
        LOG.info('\nOptional backup: %d of %d selected removal files.',
                 len(backup), len(selected))
        if set(backup) != set(selected):
            preview_group('Files excluded from backup by policy',
                          set(selected)-set(backup))
        if a.wizard and not a.backup:
            a.backup = confirm("Back up the selected removal files (excluding any listed exceptions)?", default=False)
    elif a.backup:
        LOG.info('No files eligible for backup under current policy.')
    action = 'uninstallation and data purge' if a.uninstall and a.purge else 'uninstallation' if a.uninstall else 'purging Constellation data'
    if not confirm_overridable(a, 'Do you want to continue with '+action+'?', destructive=True):
        LOG.info('Cancelled. No files or mods removed or backed up.')
        return 1
    closed_processes()
    fresh_roots, fresh_mods = manager_inventory(game, a.amethyst_config)
    require((fresh_roots, fresh_mods) == (staging_roots, manager_mods),
            "Amethyst ownership changed; rerun preview")
    # Back up local files before any mutations, but never hold the operation
    # lock while the native service is executing its own jobs.
    if a.backup and backup:
        with direct_manager_guard(staging_roots):
            backup_files(a, game, pfx, backup)
    if managed_plan:
        removal.apply(managed_plan)
    closed_processes()
    with direct_manager_guard(staging_roots):
        for dst, entry in planned:
            require(safe_file(dst) and sha(dst) ==
                    entry['sha256'], f'File changed: {dst}')
            dst.unlink()
            if data['files'].pop(str(dst), None) is not None:
                atomic_json(ownership_path(pfx), data)
            LOG.debug('Removed: %s', dst)
        for dst, digest in extra:
            require(dst.resolve() == dst and dst.is_file() and dst.stat(
            ).st_nlink == 1 and sha(dst) == digest, f'File changed: {dst}')
            dst.unlink()
            LOG.debug('Purged: %s', dst)
    LOG.info('Completed: %d local file(s) removed%s.', len(selected),
             ' and one Amethyst mod removed' if managed_plan else '')
    return 0


# ---- Confirmation and optional backups ----

def confirm(prompt, default=False):
    answer = input(prompt + (' [Y/n] ' if default else ' [y/N] ')).strip().lower()
    return (default and answer not in ('n', 'no')) or (not default and answer in ('y', 'yes'))


def confirm_overridable(arg, prompt, destructive=False, default=False):
    required_flags = ("yes", "destructive") if destructive else ("yes",)
    if all((getattr(arg, flag) for flag in required_flags)):
       return True
    require(
        sys.stdin.isatty(),
        "Interactive confirmation required; use " + ", ".join(("--" + flag for flag in required_flags)) + "explicitly"
    )
    return confirm(prompt, default)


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


# ---- Logging and terminal presentation ----

LOG = logging.getLogger('constellation')
LOG.setLevel(logging.DEBUG)
LOG.propagate = False
console = logging.StreamHandler(sys.stdout)
console.setLevel(logging.INFO)
console.setFormatter(logging.Formatter('%(message)s'))
LOG.addHandler(console)
LOG_PATH = None


class HomeRedactingFormatter(logging.Formatter):
    """Redact home paths from the fully formatted file record, including tracebacks.

    Leave the record itself untouched so terminal paths remain copyable.
    """

    def __init__(self):
        super().__init__('%(levelname)s: %(message)s')
        home = Path.home()
        paths = {str(home), str(home.resolve())}
        # Also cover paths escaped by JSON serialization in RPC diagnostics.
        paths |= {json.dumps(path, ensure_ascii=ascii_only)[1:-1]
                  for path in paths for ascii_only in (True, False)}
        paths = sorted((path for path in paths if path.startswith('/') and path != '/'),
                       key=len, reverse=True)
        self.pattern = re.compile('|'.join(re.escape(path)
                                  for path in paths)) if paths else None

    def format(self, record):
        rendered = super().format(record)
        return self.pattern.sub('~', rendered) if self.pattern else rendered


def setup_log(a):
    global LOG_PATH
    path = a.log
    if path is None:
        path = Path(os.environ.get('XDG_STATE_HOME', str(Path.home()/'.local/state'))) / \
            'constellation-installer' / \
            ('install-'+datetime.datetime.now().strftime('%Y%m%d-%H%M%S-%f')+'.log')
    path = path.expanduser().absolute()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    handler = logging.FileHandler(path, encoding='utf-8')
    handler.setLevel(logging.DEBUG)
    handler.setFormatter(HomeRedactingFormatter())
    LOG.addHandler(handler)
    LOG_PATH = path
    LOG.debug('Installer revision: v%s', INSTALLER_VERSION)
    LOG.debug('Installer script: %s', Path(__file__).resolve())


def finish_log():
    if LOG_PATH is not None:
        logging.shutdown()
        print(
            f"Installer log: {LOG_PATH}\n"
            "Home directory redacted in log; other local paths may remain. Review before sharing.")


def preview_group(title, paths):
    groups = {}
    for path in sorted(set(paths)):
        groups.setdefault(path.parent, []).append(path.name)
    if not groups:
        return
    LOG.info('\n%s:', title)
    for parent, names in groups.items():
        for name in names:
            LOG.info('  * %s', parent/name)
        if parent != list(groups)[-1]:
            LOG.info('')


def install_preview(plan):
    LOG.info('\nPlanned file changes (* selected):')
    preview_group('Create', [dst for dst, _, _, old in plan if old is None])
    preview_group('Replace', [dst for dst, _, _,
                  old in plan if old is not None])
    if not plan:
        LOG.info('  No application files need changing.')


def requirement_summary(report):
    LOG.debug('Amethyst requirement report: %s',
              json.dumps(report, ensure_ascii=False))
    counts = report.get('counts', {})
    missing = counts.get('missing', 0)
    LOG.info('  Amethyst requirements: %s (cached metadata)',
             f'{missing} missing' if missing else 'none reported missing')


# ---- Standalone installation and prerequisite checks ----

def standalone(a, archive, game, pfx, files, version):
    closed_processes()
    staging_roots, manager_mods = manager_inventory(game, a.amethyst_config)
    require(not manager_mods, 'Constellation is still managed by Amethyst: ' +
            ', '.join(sorted(manager_mods))+'; remove it from the GUI first or use --amethyst')
    if staging_roots:
        LOG.warning("Amethyst is configured for Starfield, but no staged Constellation client was found.\n"
                    "Manual installation is possible; later Amethyst deployments or restores may move\n"
                    "these files. Amethyst integration is recommended for regular use.")
    raw = (game/'Starfield.exe').read_bytes()
    versions = set()
    for m in re.finditer(rb'\xbd\x04\xef\xfe\x00\x00\x01\x00', raw):
        if m.start()+24 <= len(raw):
            _, _, ms, ls = struct.unpack_from('<IIII', raw, m.start())
            versions.add(f'{ms >> 16}.{ms & 65535}.{ls >> 16}')
    require(version in versions,
            f'Game version mismatch: {versions}; expected {version}')
    dependency_check(game, pfx, version)
    launcher, plan = common_plan(
        archive, game, pfx, files, a.update, a.with_ncrypt)
    client = []
    expected_paths = {str(game/rel) for _, rel, _ in files}
    old = ownership(game, pfx)['files']
    obsolete = [path for path, entry in old.items() if entry['kind'] ==
                'client' and path not in expected_paths and Path(path).exists()]
    require(not obsolete, 'Previous release has obsolete client files; uninstall first: '+', '.join(obsolete))
    for source, rel, digest in files:
        dst = game/rel
        require(not dst.is_symlink() and dst.resolve()
                == dst, f'Unsafe client path: {dst}')
        require(not dst.exists() or dst.stat().st_nlink == 1,
                f'Linked client file: {dst}; restore/remove managed files first')
        if dst.exists() and staging_roots:
            entry = old.get(str(dst), {})
            require(entry.get('kind') == 'client' and entry.get('sha256') == sha(
                dst), f'Untracked client file with Amethyst configured: {dst}; remove or inspect it manually first')
        if dst.exists() and sha(dst) == digest:
            continue
        require(not dst.exists() or (a.update and dst.stat().st_nlink == 1),
                f'Existing client conflict: {dst}; use --update only for standalone files')
        client.append((dst, source, None, sha(dst) if dst.exists() else None))
    plan = client+plan
    install_preview(plan)
    if not a.install:
        LOG.info('\nPreflight passed. No installation changes made.')
        return 0
    require(a.manual_client, 'Standalone installation requires --manual-client')
    steam_plan = steam_options_plan(a, launcher)
    backup = backup_selection(
        a, pfx, [dst for dst, _, _, old in plan if old is not None])
    if backup:
        preview_group('Optional backup — files included', backup)
        if a.wizard and not a.backup:
            a.backup = confirm('Back up the listed files before replacement?', default=False)
    if not confirm_overridable(a, 'Do you want to continue with manual installation?',
                               destructive=(bool(staging_roots) or any(old is not None for _, _, _, old in plan))):
        LOG.info('Cancelled. No installation changes made.')
        return 1
    closed_processes()
    fresh_roots, fresh_mods = manager_inventory(game, a.amethyst_config)
    require((fresh_roots, fresh_mods) == (staging_roots, manager_mods),
            'Amethyst ownership changed; rerun checks')
    with direct_manager_guard(staging_roots):
        if a.backup and backup:
            backup_files(a, game, pfx, backup)
        apply_common(plan, pfx, game, manual=True)
    LOG.info('\nACTION REQUIRED — Enable ConstellationMP.esm in Starfield Plugins.txt before launch; standalone plugin activation is manual.\n')
    finish_steam_options(a, launcher, steam_plan)
    return 0


def dependency_file_status(game, rel, mods=None):
    """Use target-profile RPC inventory; do not infer availability from mod names."""
    rel = Path(rel)
    deployed = (game/rel).is_file()
    enabled = []
    disabled = []
    for row in mods or []:
        if row.get('kind') != 'mod' or not row.get('path'):
            continue
        root = Path(row['path'])
        # Ordinary mods are Data-relative; root-folder mods retain Data/.
        # Only count root-level SFSE files in explicitly root-folder mods.
        import configparser
        meta = configparser.ConfigParser(interpolation=None)
        try:
            meta.read(root/'meta.ini', encoding='utf-8-sig')
            root_folder = meta.getboolean(
                'General', 'rootfolder', fallback=False)
        except (OSError, ValueError, configparser.Error):
            root_folder = False
        if root_folder:
            candidate = root/rel
        elif rel.parts[0] == 'Data':
            candidate = root.joinpath(*rel.parts[1:])
        else:
            continue
        if candidate.is_file():
            LOG.debug('Dependency candidate: %s (mod=%s, enabled=%s)',
                      candidate, row['name'], row.get('enabled'))
            (enabled if row.get('enabled') else disabled).append(row['name'])
    if enabled:
        return 'OK', 'enabled in Amethyst: '+', '.join(enabled)
    if disabled:
        return 'DISABLED', 'enable in selected profile: '+', '.join(disabled)
    if deployed:
        return 'OK', 'present in game directory'
    return 'MISSING', ''


def dependency_check(game, pfx, version, mods=None):
    LOG.info('\nPrerequisites')
    missing = []
    for entry in DEPENDENCIES:
        results = []
        for dep, rel in dependency_paths(version):
            if dep != entry:
                continue
            status, detail = dependency_file_status(game, rel, mods)
            LOG.debug('%s %s: %s (%s)', status,
                      entry['name'], game/rel, detail)
            results.append((rel, status, detail))
        status = 'MISSING' if any(r[1] == 'MISSING' for r in results) else 'DISABLED' if any(
            r[1] == 'DISABLED' for r in results) else 'OK'
        LOG.info('  [%s] %s', status, entry['name'])
        if status != 'OK':
            missing.append(entry['name'])
            LOG.info('       %s', entry['url'])
        for rel, state, detail in results:
            if state != 'OK':
                LOG.info('       %s: %s%s', state, rel,
                         (' — '+detail) if detail else '')
            elif mods is not None and detail.startswith('enabled'):
                LOG.info('       %s', detail)
    rt = pfx/'drive_c/Program Files/dotnet/shared/Microsoft.NETCore.App'
    ok = rt.is_dir() and any(x.name.startswith('10.') and (
        x/'coreclr.dll').is_file() for x in rt.iterdir())
    LOG.debug('Windows x64 .NET 10: %s (%s)', ok, rt)
    LOG.info('  [%s] Windows x64 .NET 10', 'OK' if ok else 'MISSING')
    if not ok:
        missing.append('.NET 10')
        LOG.info('       https://dotnet.microsoft.com/download/dotnet/10.0')
    vc = [name for name in ('vcruntime140.dll', 'msvcp140.dll', 'vcruntime140_1.dll') if not (
        pfx/'drive_c/windows/system32'/name).is_file()]
    LOG.info('  [%s] Visual C++ runtime DLLs', 'WARN' if vc else 'OK')
    if vc:
        LOG.info('       Missing: %s', ', '.join(vc))
    require(not (game/'Data/SFSE/Plugins/ConstellationPlugin.dll').exists(),
            'Legacy client present; remove or disable first')
    require(not missing, 'Missing prerequisites: '+', '.join(missing))


# ---- Command-line wizard and managed installation ----

def amethyst_main():
    p = argparse.ArgumentParser(
        description='Experimental Constellation installer using Amethyst protocol v1')
    p.add_argument('--version', action='version',
                   version=f'Constellation Linux Installer v{INSTALLER_VERSION}')
    p.add_argument('--amethyst', action='store_true',
                   help='Use Amethyst backend (managed uninstall is detected automatically)')
    group = p.add_mutually_exclusive_group()
    group.add_argument('--check', action='store_true')
    group.add_argument('--install', action='store_true')
    group.add_argument('--uninstall', action='store_true')
    p.add_argument('--manual-client', action='store_true',
                   help='Standalone client installation; no Amethyst-owned Constellation files')
    p.add_argument('--dry-run', action='store_true',
                   help='Preview uninstall or purge without removing files')
    p.add_argument('--adopt-existing', action='store_true',
                   help='Uninstall: additionally include untracked files verified against available archive files')
    p.add_argument('--log', type=Path,
                   help='Write diagnostics to this path instead of the default log directory')
    p.add_argument('--steam-root', type=Path)
    p.add_argument('--steam-account',
                   help='Steam userdata account directory ID (for optional offline launch options edit)')
    p.add_argument('--set-steam-launch-options', action='store_true',
                   help='Opt in to offline Steam launch options replacement with automatic backup; fallback to manual if unavailable')
    p.add_argument('--game', type=Path)
    p.add_argument('--prefix', type=Path)
    p.add_argument('--archive', type=Path,
                   default=Path(__file__).absolute().parent)
    p.add_argument('--game-version',
                   help='Override required Starfield version if release cannot be detected')
    p.add_argument('--profile', default='default')
    p.add_argument('--mod-name',
                   help='Explicit existing mod name or name for a new mod')
    p.add_argument('--amethyst-config', type=Path,
                   help='Amethyst config root, containing games/Starfield/paths.json')
    p.add_argument('--amethyst-cli', default='amethyst-mod-manager-cli',
                   help='CLI command, shell-style quoted arguments permitted')
    p.add_argument('--with-ncrypt', action='store_true',
                   help='Explicitly install the legacy NCrypt backport and print its override (optional bundle required)')
    p.add_argument('--update', action='store_true',
                   help='Permit replacement of the selected existing mod and launcher/receipt')
    p.add_argument('--allow-shared-update', action='store_true',
                   help='Permit replacement of a mod also referenced by another profile')
    p.add_argument('--wizard', action='store_true',
                   help='Interactive action selection if no action is supplied')
    p.add_argument('--purge', action='store_true',
                   help='Purge selected Constellation data and login settings; independent of --uninstall')
    p.add_argument('--backup', action='store_true',
                   help='Opt-in private ZIP backup of application files before changes (not Amethyst mods)')
    p.add_argument('--backup-dir', type=Path,
                   help='Parent directory for opt-in backups')
    p.add_argument('--destructive', action='store_true',
                   help='With --yes, explicitly authorize replacement/removal/purge without prompts')
    p.add_argument('--yes', action='store_true')
    p.add_argument('--job-timeout', type=int, default=900)
    a = p.parse_args()

    setup_log(a)
    if not (a.check or a.install or a.uninstall or a.purge):
        if sys.stdin.isatty() and not a.yes:
            a.wizard = True
            print(
                f"Constellation Linux Installer — experimental v{INSTALLER_VERSION}\n"
                "\n"
                "Selecting an action does not install or remove anything.\n"
                "Planned changes will always be listed before confirmation.\n"
                "\n"
                "1. Check prerequisites\n"
                "2. Install / update\n"
                "3. Uninstall Constellation\n"
                "4. Purge Constellation data (keep installed mod and launcher)\n"
                "0. Exit")
            choice = input('Select [1]: ').strip() or '1'
            require(choice in ('0', '1', '2', '3', '4'), 'Invalid selection')
            if choice == '0':
                return 0
            a.check = choice == '1'
            a.install = choice == '2'
            a.uninstall = choice == '3'
            a.purge = choice == '4'

            if a.uninstall or a.purge:
                if a.uninstall and not a.adopt_existing:
                    print(
                        "The launcher and its known self-update artifacts are included automatically.\n"
                        "Other untracked files require exact archive matches.\n"
                        "Managed mods are removed separately through Amethyst.")
                    a.adopt_existing = confirm("Include previously installed, untracked Constellation files?",
                                               default=False)
            else:
                if not (a.amethyst or a.manual_client):
                    a.amethyst = confirm('Use Amethyst?', default=True)
                    a.manual_client = not a.amethyst and a.install
                if a.install and not a.update:
                    a.update = confirm('Allow replacement if files differ (separate confirmation follows)?',
                                       default=True)

        else:
            a.check = True
    LOG.debug('Mode: %s', (
        'INSTALL' if a.install else
        'UNINSTALL + PURGE' if a.uninstall and a.purge else
        'UNINSTALL' if a.uninstall else
        'PURGE' if a.purge else
        'CHECK'
    ))

    # Check argument relationships
    require(not a.set_steam_launch_options or a.install,
            '--set-steam-launch-options requires installation')
    require(not a.steam_account or (a.steam_account.isascii(
    ) and a.steam_account.isdecimal()), 'Expected numeric Steam userdata account ID')
    require(not a.purge or not (a.check or a.install),
            '--purge cannot be combined with --check or --install')
    require(not a.backup_dir or a.backup, '--backup-dir requires --backup')
    require(not a.destructive or a.yes,
            '--destructive requires --yes')
    require(not (a.amethyst and a.manual_client), 'Choose one backend')
    require(not a.dry_run or a.uninstall or a.purge,
            '--dry-run requires --uninstall or --purge')
    require(not a.adopt_existing or a.uninstall,
            '--adopt-existing requires --uninstall')
    require(not a.with_ncrypt or not (a.uninstall or a.purge),
            '--with-ncrypt is only for installation or checks')
    require(not (a.uninstall or a.purge) or not a.update,
            'Removal cannot be combined with --update')
    require(a.job_timeout > 0, 'Job timeout must be positive')
    require(not a.allow_shared_update or a.update,
            '--allow-shared-update requires --update')

    # Discover Starfield path
    games, libs = discover(a.steam_root)
    game = a.game.expanduser().resolve() if a.game else next(
        iter(games)) if len(games) == 1 else None
    require(game is not None and (game/'Starfield.exe').is_file(),
            f'Cannot uniquely discover Starfield: {list(games)}; specify --game')
    LOG.debug('Selected Starfield path (%s): %s',
              '--game override' if a.game else 'Steam app manifest', game)
    preferred = games.get(game, game.parent.parent.parent)
    LOG.debug('Preferred Steam library for prefix discovery: %s', preferred)

    # Discover Proton prefix
    candidates = sorted({(lib/'steamapps/compatdata'/APP/'pfx').resolve() for lib in libs |
                        {preferred} if (lib/'steamapps/compatdata'/APP/'pfx/system.reg').is_file()})
    for lib in sorted(libs | {preferred}):
        marker = lib/'steamapps/compatdata'/APP/'pfx/system.reg'
        LOG.debug('Proton prefix candidate from Steam library %s: %s (system.reg exists=%s)',
                  lib, marker.parent, marker.is_file())
    pfx = a.prefix.expanduser().resolve() if a.prefix else candidates[0] if len(
        candidates) == 1 else None
    require(pfx is not None and (pfx/'system.reg').is_file(),
            'Cannot uniquely discover initialized Proton prefix; specify --prefix')
    LOG.debug('Selected Proton prefix (%s): %s',
              '--prefix override' if a.prefix else 'Steam library compatdata with system.reg', pfx)

    # We have all installation for uninstallation or manual installation
    if a.uninstall or a.purge:
        return uninstall(game, pfx, a)

    archive = a.archive.expanduser().resolve()
    files = payload(archive)
    version = release_version(archive, a.game_version)
    if not a.amethyst:
        return standalone(a, archive, game, pfx, files, version)

    # Amethyst discovery
    manual_owned = ownership(game, pfx)['files']
    require(not any(entry.get('kind') == 'client' and Path(path).exists() for path, entry in manual_owned.items(
    )), 'Manual client files remain; uninstall them before switching to Amethyst')
    config, data = config_paths(game, pfx, a.amethyst_config)
    require(data.get('deploy_mode') in ('hardlink', 'symlink', 'copy'),
            'Use a physical Amethyst deployment (hardlink/symlink/copy), not VFS')
    require(data.get('script_extender_swap') is False,
            'Disable Amethyst script extender swap before installing')
    require(not data.get('profile_saves') and not data.get('save_path_override'),
            'Profile-specific/custom save locations require manual installation; refusing to guess')
    staging = Path(data['staging_path']).resolve()
    require(staging.is_dir(), 'Amethyst staging path missing')
    LOG.debug('Game: %s\nPrefix: %s\nAmethyst: %s\nStaging: %s\nProfile: %s\nMode: %s',
              game, pfx, config, staging, a.profile, 'INSTALL' if a.install else 'CHECK')
    LOG.info('\nInstallation detected\n  Starfield: %s\n  Profile: %s\n  Deployment: %s',
             game, a.profile, data['deploy_mode'])
    closed_processes()
    probe_lock(staging)
    dependencies = [rel for _, rel in dependency_paths(version)]
    launcher, plan = common_plan(
        archive, game, pfx, files, a.update, a.with_ncrypt)
    command = shlex.split(a.amethyst_cli)
    require(bool(command), 'Empty CLI command')
    with RPC(command, job_timeout=a.job_timeout) as rpc:
        hs = rpc.call('system.handshake', {'protocol_version': 1, 'client': {
                      'name': 'Constellation Linux Installer'}})
        require(hs['protocol']['version'] == 1,
                'Unsupported Amethyst protocol')
        LOG.info('\nAmethyst\n  Version: %s', hs['application']['version'])
        needed = {'games.get', 'games.version.get.start', 'profiles.list', 'mods.list', 'downloads.install.start', 'mods.set_enabled.start',
                  'plugins.list.start', 'plugins.set_enabled.start', 'deploy.start', 'restore.start', 'jobs.get', 'jobs.cancel', 'launch.active.list', 'jobs.list'}
        catalogue = {x['name']: x for x in rpc.call(
            'system.schema.get')['methods']}
        require(needed <= catalogue.keys(), 'Missing RPC methods: ' +
                str(sorted(needed-catalogue.keys())))
        require(not rpc.call('jobs.list', {'active_only': True})[
                'jobs'], 'RPC jobs already active')
        require(not rpc.call('launch.active.list', {'game': APP})[
                'launches'], 'Amethyst managed game launch active')
        g = rpc.call('games.get', {'game': APP, 'allow_cached': False})['game']
        LOG.debug('Amethyst games.get reported game_path=%s; configured=%s', g.get(
            'game_path'), g.get('configured'))
        require(g['configured'] and Path(g['game_path']).resolve() ==
                game, 'RPC game path does not match discovered Steam game')
        profiles = rpc.call('profiles.list', {'game': APP, 'allow_cached': False})[
            'profiles']
        byname = {x['name']: x for x in profiles}
        exists = a.profile in byname
        require(
            exists, 'Target profile absent; create it in Amethyst or select an existing --profile')
        base = a.profile
        require(not byname[base].get('is_group'),
                'Profile groups are not supported by this installer')
        ver = rpc.job('games.version.get.start', {
                      'game': APP, 'profile': base})
        require(str(ver.get('version', '')).split('.')[:3] == version.split('.') and Path(ver.get(
            'game_path', '')).resolve() == game, f'Starfield version {ver.get("version")} is not supported (needs {version})')

        def mods(profile):
            return rpc.call('mods.list', {'game': APP, 'profile': profile, 'allow_cached': False})['mods']
        current = mods(base)
        dependency_check(game, pfx, version, current)
        possible = [x for x in current if x.get(
            'kind') == 'mod' and x['name'].casefold().startswith('constellation multiplayer')]
        if a.mod_name:
            name = a.mod_name
        elif len(possible) == 1:
            name = possible[0]['name']
        elif len(possible) > 1:
            raise ValueError(
                'Multiple Constellation mods detected; specify --mod-name and disable duplicates manually')
        else:
            name = 'Constellation Multiplayer'
        require(name not in ('', '.', '..') and Path(name).name ==
                name and '\\' not in name, 'Invalid mod name')
        require(not any(x['name'] != name and x.get('enabled') for x in possible),
                'Another Constellation mod is enabled; disable it first')
        selected = next((x for x in current if x.get('kind')
                        == 'mod' and x['name'] == name), None)
        if selected:
            LOG.debug('Selected mod %s path from Amethyst mods.list: %s',
                      name, selected.get('path'))
            require(not selected.get('link', {}).get(
                'read_only'), 'Selected mod is linked/read-only; update its owning profile instead')
        same = bool(selected and selected.get('path')
                    and staged_payload_matches(files, Path(selected['path'])))
        replace = bool(selected and not same)
        require(not replace or a.update,
                'Existing mod differs; use --update for explicit replacement')
        affected = []
        if replace or not selected:
            for prof in profiles:
                if prof['name'] == base:
                    continue
                for row in mods(prof['name']):
                    if row.get('kind') == 'mod' and row['name'] == name:
                        # Conservative: a same-named entry may be shared or linked.
                        affected.append(prof['name'])
            if not selected:
                require(
                    not affected, f'Mod name exists in other profiles {affected}; choose a different --mod-name or update the owner')
            if replace and not exists:
                affected.append(base)
            require(not affected or a.allow_shared_update,
                    f'Replacement may affect profiles {affected}; explicit --allow-shared-update required')
        LOG.info('  [OK] Starfield %s', ver['version'])
        LOG.info('  Client: %s %s', name,
                 '(already matches)' if same else '(replace)' if replace else '(import)')
        LOG.info(
            '\nPlanned Amethyst changes\n  Enable Constellation and its ESM plugin\n  Deploy profile: %s', a.profile)
        if affected:
            LOG.warning('WARNING shared profiles: %s', affected)
        if g.get('deploy_active'):
            require(g.get('last_deployed_profile') in byname,
                    'Unknown currently deployed profile; restore manually first')
            LOG.info('  Restore current deployment first: %s',
                     g['last_deployed_profile'])
        install_preview(plan)
        if selected and 'mods.requirements.get' in catalogue:
            report = rpc.call('mods.requirements.get', {
                              'game': APP, 'profile': base, 'mods': [name]})
            requirement_summary(report)
        if not a.install:
            LOG.info('\nPreflight passed. No installation changes made.')
            LOG.debug('Amethyst may maintain its own job history.')
            return 0
        steam_plan = steam_options_plan(a, launcher)
        if replace or any(old is not None for _, _, _, old in plan):
            LOG.warning(
                'Replacement is permanent. Amethyst mods are not included in the installer backup.')
        backup = backup_selection(
            a, pfx, [dst for dst, _, _, old in plan if old is not None])
        if backup:
            preview_group('Optional backup — files included', backup)
            if a.wizard and not a.backup:
                a.backup = confirm("Back up the listed files before replacement?", default=False)
        if not confirm_overridable(a, 'Do you want to continue with the listed installation changes?',
                                   destructive=(replace or any(old is not None for _, _, _, old in plan))):
            LOG.info('Cancelled. No installation changes made.')
            return 1
        closed_processes()
        probe_lock(staging)
        if a.backup and backup:
            backup_files(a, game, pfx, backup)
        # Do not acquire or hold the lock during RPC. The manager owns it.
        fresh = rpc.call('games.get', {'game': APP, 'allow_cached': False})[
            'game']
        require((fresh.get('deploy_active'), fresh.get('last_deployed_profile')) == (g.get(
            'deploy_active'), g.get('last_deployed_profile')), 'Deployment changed after preflight; rerun checks')
        if g.get('deploy_active'):
            closed_processes()
            probe_lock(staging)
            rpc.job('restore.start', {'game': APP,
                    'profile': g['last_deployed_profile']})
        scope = {'game': APP, 'profile': a.profile}
        if not same:
            client_zip = make_archive(files)
            rpc.job('downloads.install.start', {**scope, 'archive_path': str(client_zip), 'name': name,
                    'if_exists': 'replace' if replace else 'fail', 'installer_policy': 'reject', 'interactive': False})
        current = mods(a.profile)
        row = next((x for x in current if x.get('kind')
                   == 'mod' and x['name'] == name), None)
        require(row and row.get('path'),
                'Amethyst did not report expected installed mod; inspect manager')
        require(staged_payload_matches(files, Path(
            row['path'])), 'Staged mod does not match expected Data-relative layout; inspect before deployment')
        if 'mods.requirements.get' in catalogue:
            requirements = rpc.call('mods.requirements.get', {
                                    **scope, 'mods': [name]})
            requirement_summary(requirements)
        if not row.get('enabled'):
            rpc.job('mods.set_enabled.start', {
                    **scope, 'changes': [{'name': name, 'enabled': True}]})
        # Let the API validate the plugin name; inventory first for diagnosis.
        rpc.job('plugins.list.start', scope)
        rpc.job('plugins.set_enabled.start', {
                **scope, 'changes': [{'name': 'ConstellationMP.esm', 'enabled': True}]})
        closed_processes()
        rpc.job('deploy.start', {
                **scope, 'options': {'backup': False, 'root_folder_enabled': True}})
        missing = verify_payload(files, game)
        require(not missing, 'Deployment hash mismatch/missing: ' +
                ', '.join(missing))
        for rel in dependencies:
            require((game/rel).is_file(),
                    f'Dependency missing after target deployment: {rel}; enable in target profile and redeploy')
        require(not (game/'Data/SFSE/Plugins/ConstellationPlugin.dll').exists(),
                'Legacy client appeared after deployment')
        # Recheck common files after RPC operations. No cross-system transaction is claimed.
        launcher, plan = common_plan(
            archive, game, pfx, files, a.update, a.with_ncrypt)
        closed_processes()
        probe_lock(staging)
        apply_common(plan, pfx, game)
        LOG.info(
            'Installation completed. Amethyst owns client deployment; use it for updates/removal.')
    finish_steam_options(a, launcher, steam_plan)
    LOG.info('\nRemove launch options before single-player. Do not use launcher update/uninstall on Amethyst-owned files.\n')
    return 0


if __name__ == '__main__':
    try:
        sys.exit(amethyst_main())
    except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile, KeyboardInterrupt, EOFError) as e:
        LOG.error('%s', e)
        LOG.debug('Failure details', exc_info=True)
        LOG.debug(
            'If an Amethyst mutation was attempted, inspect its job history before retrying.')
        sys.exit(2)
    finally:
        finish_log()
