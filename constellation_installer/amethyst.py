"""Amethyst configuration discovery and protocol-level operations."""

import fcntl
import json
import logging
import os
from contextlib import ExitStack, contextmanager
from pathlib import Path

from .rpc import RPC
from .exceptions import AmethystConfigurationRequired
from .utils import require

LOG = logging.getLogger("constellation")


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
                  'explicit path' if override else 'standard location', file)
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
    if len(matches) != 1:
        raise AmethystConfigurationRequired('Cannot uniquely match Amethyst paths.json to discovered Steam game/prefix')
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

class Amethyst(RPC):
    """Expose individual manager operations without installation policy."""

    def get_game(self, game):
        return self.call('games.get', {
            'game': game, 'allow_cached': False
        })['game']

    @staticmethod
    def current_profile(game, profiles):
        profile = game.get('last_active_profile')
        matches = [row for row in profiles if row['name'] == profile]
        require(len(matches) == 1 and not matches[0].get('is_group'),
                'Cannot determine current Amethyst profile; select a regular profile in Amethyst')
        return profile

    def list_profiles(self, game):
        return self.call('profiles.list', {
            'game': game, 'allow_cached': False
        })['profiles']

    def list_mods(self, game, profile):
        return self.call('mods.list', {
            'game': game, 'profile': profile, 'allow_cached': False
        })['mods']

    def list_plugins(self, scope):
        return self.job('plugins.list.start', scope)

    def set_plugins_enabled(self, scope, changes):
        return self.job('plugins.set_enabled.start', {
            **scope, 'changes': changes
        })

    def set_mods_enabled(self, scope, changes):
        return self.job('mods.set_enabled.start', {
            **scope, 'changes': changes
        })

    def restore(self, scope):
        return self.job('restore.start', scope)

    def deploy(self, scope, options):
        return self.job('deploy.start', {
            **scope, 'options': options
        })
