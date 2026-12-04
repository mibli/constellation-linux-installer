#!/usr/bin/env python3
"""Experimental Constellation installer for Steam/Proton. Python 3.9+.
Default: interactive wizard on a terminal; otherwise checks (diagnostic log only).
No downloads or registry edits. Steam config edits are optional and offline only.
"""
import datetime
import json
import logging
import os
import re
import shlex
import shutil
import struct
import sys
import tempfile
import zipfile
from contextlib import ExitStack
from pathlib import Path

from constellation_installer import backup as backup_module
from constellation_installer import cli, compatibility, steam
from constellation_installer.amethyst import (
    Amethyst, config_paths, direct_manager_guard, manager_inventory, probe_lock
)
from constellation_installer.actions import plan_execute
from constellation_installer.managed_actions import (
    DeployProfile, ImportMod, ManagedContext, RemoveMod, RestoreDeployment,
    SetModEnabled, SetPluginEnabled
)
from constellation_installer.compatibility import compatibility_payload
from constellation_installer.exceptions import (
    AmethystConfigurationRequired, GameSelectionRequired, GameVersionRequired,
    PrefixSelectionRequired, ReplacementRequired, SteamConfigurationRequired
)
from constellation_installer.payload import (
    CLIENT, make_archive, payload, release_version, staged_payload_matches,
    verify_payload
)
from constellation_installer.safety import closed_processes
from constellation_installer.utils import confirm, require, sha


# Editable release policy: only exact archive-template saves are eligible.
# Character storage is not yet confirmed by the developers; preserve by default.
BACKUP_TEMPLATE_SAVES = False
PURGE_TEMPLATE_SAVES = True
BACKUP_CHARACTER_DATA = False
PURGE_CHARACTER_DATA = False
INSTALLER_VERSION = '14'
APP = '1716740'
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


def launch_options(launcher, with_ncrypt=False):
    code = ('args=("$@"); for i in "${!args[@]}"; do if [[ "${args[$i]}" == *Starfield.exe ]]; then '
            'args[$i]='+shlex.quote(str(launcher)) +
            '; exec "${args[@]}"; fi; done; '
            'echo "Starfield executable not found in Steam command" >&2; exit 1')
    override = 'WINEDLLOVERRIDES="ncrypt=n" ' if with_ncrypt else ''
    return override+'env -u DOTNET_ROOT -u DOTNET_BUNDLE_EXTRACT_BASE_DIR bash -c '+shlex.quote(code)+' -- %command%'


def steam_options_plan(a, launcher):
    if not a.install or not (a.wizard or a.set_steam_launch_options):
        return None
    if steam.steam_running():
        LOG.info('\nSteam is running. Launch options will need to be set manually.\n')
        return None
    try:
        path = steam.steam_config_path(a.steam_root, a.steam_account)
        snapshot = steam.steam_config_snapshot(path)
        options = launch_options(launcher, a.with_ncrypt)
        old, new = steam.steam_vdf_launch_options(snapshot[0], options)
    except SteamConfigurationRequired as exc:
        LOG.warning(
            "\n"
            "%s; use --steam-root / --steam-account ACCOUNT_ID or configure manually.\n",
            exc
        )
        return None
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
        if not sys.stdin.isatty() or not confirm("Replace Steam launch options automatically?", default=False):
            return None
    return (path, snapshot, old, new, options)


def backup_steam_options(path, old, options):
    destination = backup_module.backup_configuration(
        steam.launch_options_backup_data(path, old, options),
        'steam-launch-options.json',
        'steam-launch-options'
    )
    LOG.info(
        "\n"
        "Previous Steam launch options backed up to:\n"
        "  %s\n"
        "  Keep this private; launch arguments may contain sensitive values.\n",
        destination
    )
    return destination


def finish_steam_options(a, launcher, plan):
    options = launch_options(launcher, a.with_ncrypt)
    if plan is not None:
        path, snapshot, old, new, desired = plan
        try:
            require(not steam.steam_running(), 'Steam started after the preview')
            require(steam.steam_config_snapshot(path) == snapshot,
                    'Steam config changed after the preview')
            require(desired == options, 'Launch options changed after the preview')
            if new != snapshot[0]:
                backup_steam_options(path, old, options)
            steam.apply_launch_options(path, snapshot, new)
            LOG.info('\nSteam launch options configured for account %s.\n',
                     path.parent.parent.name)
            return
        except (OSError, ValueError, zipfile.BadZipFile) as exc:
            LOG.warning('\nSteam configuration was not completed: %s\n', exc)
    LOG.info(
        "\n"
        "%s\n"
        "ACTION REQUIRED — Steam launch options\n"
        "\n"
        "Steam > Starfield > Properties > Launch Options\n"
        "Replace the existing options with:\n"
        "\n"
        "%s\n"
        "\n"
        "%s\n",
        '=' * 64, options, '=' * 64
    )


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
                'SfsePath': steam.winpath(pfx, game/'sfse_loader.exe'), 'DllPath': steam.winpath(pfx, game/CLIENT)}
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
    plan.extend(compatibility.compatibility_plan(
        archive, launcher, update, with_ncrypt,
        owned_files=ownership(game, pfx)['files'] if with_ncrypt else None
    ))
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
        game = rpc.get_game(APP)
        require(game['configured'] and Path(game['game_path']).resolve(
        ) == self.game, 'RPC game path does not match discovered Steam game')
        profiles = rpc.list_profiles(APP)
        byname = {profile['name']: profile for profile in profiles}
        require(self.args.profile in byname,
                'Target profile absent; select an existing --profile')
        require(not byname[self.args.profile].get(
            'is_group'), 'Profile groups are not supported')
        rows = {}
        for profile in byname:
            rows[profile] = rpc.list_mods(APP, profile)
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
        plugins = self.rpc.list_plugins(self.scope)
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
        name, _, enabled, plugin, active, _ = plan
        profile = self.args.profile
        context = ManagedContext(self.rpc, self.staging)
        actions = []
        if plugin:
            actions.append(SetPluginEnabled(APP, profile, plugin, False))
        if active:
            actions.append(RestoreDeployment(APP, profile))
        if enabled:
            actions.append(SetModEnabled(APP, profile, name, False))
        actions.append(RemoveMod(APP, profile, name))
        if active:
            actions.append(DeployProfile(APP, profile))
        # The complete removal plan has already been authorized. Unexpected
        # additional confirmation requirements must stop local removal too.
        require(
            plan_execute(actions, context, lambda action, exc: False),
            'Managed removal interrupted; local removal will not proceed'
        )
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
            rpc = stack.enter_context(Amethyst(command, job_timeout=a.job_timeout))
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
    return backup_module.backup_selection(
        paths,
        include_template_saves=BACKUP_TEMPLATE_SAVES,
        include_character_data=BACKUP_CHARACTER_DATA
    )


def backup_files(a, game, pfx, paths):
    return backup_module.backup_files(
        game, pfx, backup_selection(a, pfx, paths), backup_dir=a.backup_dir
    )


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
    a = cli.parse_args(Path(__file__).absolute().parent, INSTALLER_VERSION)
    setup_log(a)
    if not cli.select_action(a, INSTALLER_VERSION, confirm, require):
        return 0
    LOG.debug('Mode: %s', cli.action_name(a))
    cli.validate_args(a, require)

    game, pfx = steam.discover_installation(a.steam_root, a.game, a.prefix)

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
    with Amethyst(command, job_timeout=a.job_timeout) as rpc:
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
        g = rpc.get_game(APP)
        LOG.debug('Amethyst games.get reported game_path=%s; configured=%s', g.get(
            'game_path'), g.get('configured'))
        require(g['configured'] and Path(g['game_path']).resolve() ==
                game, 'RPC game path does not match discovered Steam game')
        profiles = rpc.list_profiles(APP)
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
            return rpc.list_mods(APP, profile)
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
        fresh = rpc.get_game(APP)
        require((fresh.get('deploy_active'), fresh.get('last_deployed_profile')) == (g.get(
            'deploy_active'), g.get('last_deployed_profile')), 'Deployment changed after preflight; rerun checks')
        context = ManagedContext(rpc, staging)
        actions = []
        if g.get('deploy_active'):
            actions.append(RestoreDeployment(APP, g['last_deployed_profile']))
        if not same:
            client_zip = make_archive(files)
            actions.append(ImportMod(APP, a.profile, name, client_zip, replace))
        # Authorization covers the previewed changes only.
        if not plan_execute(actions, context, lambda action, exc: False):
            return 1
        scope = {'game': APP, 'profile': a.profile}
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
        actions = []
        if not row.get('enabled'):
            actions.append(SetModEnabled(APP, a.profile, name, True))
        if not plan_execute(actions, context, lambda action, exc: False):
            return 1
        # Let the API validate the plugin name; inventory first for diagnosis.
        rpc.list_plugins(scope)
        actions = [
            SetPluginEnabled(APP, a.profile, 'ConstellationMP.esm', True),
            DeployProfile(APP, a.profile)
        ]
        if not plan_execute(actions, context, lambda action, exc: False):
            return 1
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
    except (ReplacementRequired, GameSelectionRequired, PrefixSelectionRequired,
            GameVersionRequired, AmethystConfigurationRequired) as exc:
        hints = {
            ReplacementRequired: 'Use --update to authorize replacement.',
            GameSelectionRequired: 'Specify --game.',
            PrefixSelectionRequired: 'Specify --prefix.',
            GameVersionRequired: 'Specify --game-version.',
            AmethystConfigurationRequired: 'Specify --amethyst-config.',
        }
        LOG.error('%s. %s', exc, hints[type(exc)])
        sys.exit(2)
    except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile, KeyboardInterrupt, EOFError) as e:
        LOG.error('%s', e)
        LOG.debug('Failure details', exc_info=True)
        LOG.debug(
            'If an Amethyst mutation was attempted, inspect its job history before retrying.')
        sys.exit(2)
    finally:
        finish_log()

