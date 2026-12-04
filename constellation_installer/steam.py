"""Steam library, Proton prefix and offline configuration access."""

import logging
import os
import re
import tempfile
from pathlib import Path

from .exceptions import GameSelectionRequired, PrefixSelectionRequired, SteamConfigurationRequired
from .utils import require

LOG = logging.getLogger("constellation")
APP = "1716740"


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


def discover(root_override=None):
    home = Path.home()
    roots = [root_override] if root_override else [home/'.steam/steam', home/'.steam/root',
                                                   Path(os.environ.get('XDG_DATA_HOME', str(
                                                       home/'.local/share')))/'Steam',
                                                   home/'.var/app/com.valvesoftware.Steam/data/Steam',
                                                   home/'.var/app/com.valvesoftware.Steam/.local/share/Steam']
    games, libraries, seen = {}, set(), set()
    for root in roots:
        LOG.debug("Steam root candidate (%s): %s",
                  "explicit path" if root_override else "standard location", root)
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


def steam_config_path(steam_root=None):
    """Use the sole known account or the uniquely marked most recent login."""
    home = Path.home()
    roots = [steam_root] if steam_root else [
        home/'.steam/steam', home/'.steam/root',
        Path(os.environ.get('XDG_DATA_HOME', str(home/'.local/share')))/'Steam',
        home/'.var/app/com.valvesoftware.Steam/data/Steam',
        home/'.var/app/com.valvesoftware.Steam/.local/share/Steam'
    ]
    paths = set()
    for root in {p.expanduser().resolve() for p in roots}:
        login = root/'config/loginusers.vdf'
        if not login.is_file():
            continue
        users = next((value for key, value in vdf(login).items()
                      if key.casefold() == 'users'), {})
        accounts = {key: row for key, row in users.items()
                    if isinstance(row, dict)}
        current = list(accounts) if len(accounts) == 1 else [
            key for key, row in accounts.items()
            if any(k.casefold() == 'mostrecent' and v == '1'
                   for k, v in row.items())
        ]
        if len(current) != 1:
            continue
        steamid = current[0]
        if not steamid.isascii() or not steamid.isdecimal():
            continue
        account = int(steamid) - 76561197960265728
        if not 0 < account < 2**32:
            continue
        path = root/'userdata'/str(account)/'config/localconfig.vdf'
        if path.is_file():
            paths.add(path)
    if len(paths) != 1:
        raise SteamConfigurationRequired('Cannot uniquely determine current Steam account')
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


def discover_installation(steam_root=None, game_override=None, prefix_override=None):
    """Resolve the selected Starfield installation and initialized Proton prefix."""
    games, libs = discover(steam_root)
    game = (
        game_override.expanduser().resolve() if game_override else
        next(iter(games)) if len(games) == 1 else
        None
    )
    if game is None or not (game/'Starfield.exe').is_file():
        raise GameSelectionRequired('Cannot uniquely discover Starfield: ' + ', '.join(map(str, sorted(games))))
    LOG.debug('Selected Starfield path (%s): %s',
              'explicit path' if game_override else 'Steam app manifest', game)
    preferred = games.get(game, game.parent.parent.parent)
    LOG.debug('Preferred Steam library for prefix discovery: %s', preferred)

    # Discover Proton prefix
    candidates = sorted({(lib/'steamapps/compatdata'/APP/'pfx').resolve() for lib in libs |
                        {preferred} if (lib/'steamapps/compatdata'/APP/'pfx/system.reg').is_file()})
    for lib in sorted(libs | {preferred}):
        marker = lib/'steamapps/compatdata'/APP/'pfx/system.reg'
        LOG.debug('Proton prefix candidate from Steam library %s: %s (system.reg exists=%s)',
                  lib, marker.parent, marker.is_file())
    pfx = (
        prefix_override.expanduser().resolve() if prefix_override else
        candidates[0] if len(candidates) == 1 else
        None
    )
    if pfx is None or not (pfx/'system.reg').is_file():
        raise PrefixSelectionRequired('Cannot uniquely discover initialized Proton prefix: ' + ', '.join(map(str, candidates)))
    LOG.debug('Selected Proton prefix (%s): %s',
              'explicit path' if prefix_override else 'Steam library compatdata with system.reg', pfx)
    return game, pfx


def launch_options_backup_data(path, old, options, appid=APP):
    """Describe the original and proposed values without writing a backup."""
    return {
        'schema': 1,
        'appid': appid,
        'steam_account_id': path.parent.parent.name,
        'config': str(path),
        'original': {'present': old is not None, 'value': old},
        'replacement': options,
    }

def apply_launch_options(path, snapshot, updated):
    """Apply a prepared VDF edit only if Steam remains offline and unchanged.

    The caller must persist the original options before invoking this operation.
    """
    require(not steam_running(), 'Steam started after the preview')
    require(steam_config_snapshot(path) == snapshot,
            'Steam config changed after the preview')
    if updated == snapshot[0]:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(updated)
            os.fchown(output.fileno(), -1, snapshot[1][7])
            os.fchmod(output.fileno(), snapshot[1][5] & 0o777)
            output.flush()
            os.fsync(output.fileno())
            require(
                steam_config_snapshot(path) == snapshot
                and not steam_running(),
                'Steam or its config changed before replacement'
            )
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
