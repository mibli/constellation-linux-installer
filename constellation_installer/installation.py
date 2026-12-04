"""Standalone and Amethyst installation and preflight workflows."""

import logging
import re
import shlex
import struct
from pathlib import Path
from contextlib import ExitStack
from dataclasses import dataclass, replace as dataclass_replace
from typing import Optional, Tuple

from .amethyst import (
    Amethyst, config_paths, manager_inventory, probe_lock
)
from .common import (
    FileObservation, LocalEnvironment, inspect_local, local_actions, observe_file,
    SteamEnvironment, backup_paths, launch_options,
    replacement_paths, inspect_steam
)
from .actions import (
    ActionPlan, AlternativeAction, PrintManualLaunchOptions, SetSteamLaunchOptions,
    BackupFiles, DeployProfile, ExecutionContext, ImportMod, RestoreDeployment,
    SetModEnabled, SetPluginEnabled, VerifyDeployment,
    VerifyPluginInventory, VerifyStagedPayload, WriteFile, ownership,
    plan_execute
)
from .payload import staged_payload_matches
from .prerequisites import dependency_check, dependency_paths
from .safety import closed_processes
from .steam import APP
from .terminal import authorize_plan, requirement_summary
from .utils import require

LOG = logging.getLogger('constellation')


# ---- Standalone discovery and client planning ----

def verify_standalone_version(game, version):
    raw = (game/'Starfield.exe').read_bytes()
    versions = set()
    for m in re.finditer(rb'\xbd\x04\xef\xfe\x00\x00\x01\x00', raw):
        if m.start()+24 <= len(raw):
            _, _, ms, ls = struct.unpack_from('<IIII', raw, m.start())
            versions.add(f'{ms >> 16}.{ms & 65535}.{ls >> 16}')
    require(version in versions,
            f'Game version mismatch: {versions}; expected {version}')


@dataclass(frozen=True)
class ManagedEnvironment:
    profile: str
    name: str
    installed: bool
    matches: bool
    deployment_active: bool
    deployed_profile: Optional[str]
    shared_profiles: Tuple[str, ...] = ()
    inspect_requirements: bool = False
    read_only: bool = False
    other_enabled: bool = False


@dataclass(frozen=True)
class InstallationEnvironment:
    game: Path
    local: LocalEnvironment
    payload: tuple = ()
    dependencies: tuple = ()
    client_files: Tuple[FileObservation, ...] = ()
    obsolete_client_files: Tuple[str, ...] = ()
    manager_configured: bool = False
    managed: Optional[ManagedEnvironment] = None
    steam: Optional[SteamEnvironment] = None


@dataclass(frozen=True)
class InstallationDecisions:
    update: bool = False
    with_ncrypt: bool = False
    allow_shared_update: bool = False
    backup: bool = True
    backup_dir: Optional[Path] = None
    configure_steam: bool = True


def inspect_standalone_client(game, pfx, files):
    expected_paths = {str(game/rel) for _, rel, _ in files}
    old = ownership(game, pfx)['files']
    obsolete = tuple(path for path, entry in old.items()
                     if entry['kind'] == 'client' and path not in expected_paths
                     and Path(path).exists())
    observed = []
    for source, rel, digest in files:
        item = observe_file(game/rel, source, 'client', digest)
        entry = old.get(str(item.destination), {})
        observed.append(dataclass_replace(
            item, owned=entry.get('kind') == 'client'
            and entry.get('sha256') == item.installed_digest
        ))
    return tuple(observed), obsolete


def standalone_client_actions(environment, decisions):
    require(not environment.obsolete_client_files,
            'Previous release has obsolete client files; uninstall first: '
            + ', '.join(environment.obsolete_client_files))
    actions = []
    for item in environment.client_files:
        exists = item.installed_digest is not None
        if environment.manager_configured:
            require(not item.linked, f'Linked client file: {item.destination}')
            require(not exists or item.owned,
                    f'Untracked client file with Amethyst configured: {item.destination}')
        if item.matches:
            continue
        require(not exists or decisions.update,
                f'Existing client conflict: {item.destination}; use --update only for standalone files')
        actions.append(WriteFile(
            item.destination, item.source, None, item.installed_digest, 'client'
        ))
    return actions


def make_plan(environment, decisions):
    """Build the complete action sequence from observations and user decisions.

    >>> environment = InstallationEnvironment(Path('/game'), LocalEnvironment(Path('/launcher'), ()))
    >>> isinstance(make_plan(environment, InstallationDecisions()), ActionPlan)
    True
    """
    local = local_actions(environment.local, decisions.update, decisions.with_ncrypt)
    if environment.managed is None:
        client = standalone_client_actions(environment, decisions)
        replacements = replacement_paths(client + local)
    else:
        managed = environment.managed
        require(not managed.read_only, 'Selected mod is linked/read-only; update its owning profile instead')
        require(not managed.other_enabled, 'Another Constellation mod is enabled; disable it first')
        require(not managed.installed or managed.matches or decisions.update,
                'Existing mod differs; use --update for explicit replacement')
        if not managed.installed:
            require(not managed.shared_profiles,
                    f'Mod name exists in other profiles {managed.shared_profiles}')
        if not managed.matches:
            require(not managed.shared_profiles or decisions.allow_shared_update,
                    'Replacement may affect other profiles; explicit --allow-shared-update required')
        client = managed_client_actions(
            managed.profile,
            {'deploy_active': managed.deployment_active,
             'last_deployed_profile': managed.deployed_profile},
            managed.name, managed.matches, managed.installed and not managed.matches,
            environment.payload, environment.dependencies,
            {'mods.requirements.get'} if managed.inspect_requirements else set(),
            environment.game
        )
        replacements = replacement_paths(local)
    actions = []
    if decisions.backup:
        paths = backup_paths(replacements)
        if paths:
            actions.append(BackupFiles(paths, decisions.backup_dir))
    actions.extend(client)
    actions.extend(local)
    options = launch_options(environment.local.launcher, decisions.with_ncrypt)
    manual = PrintManualLaunchOptions(options)
    automatic = environment.steam
    if decisions.configure_steam and automatic is not None:
        require(automatic.options == options, 'Launch options changed after preview')
        actions.append(AlternativeAction((
            SetSteamLaunchOptions(
                automatic.path, automatic.snapshot, automatic.previous,
                automatic.updated, automatic.options
            ),
        ), (manual,)))
    else:
        actions.append(manual)
    return ActionPlan(actions)


def installation_decisions(a):
    return InstallationDecisions(
        update=a.update, with_ncrypt=a.with_ncrypt,
        allow_shared_update=a.allow_shared_update, backup=a.backup is not False,
        backup_dir=a.backup_dir, configure_steam=not a.manual_steam
    )


# ---- Amethyst discovery and client planning ----

def managed_staging(a, game, pfx):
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
              game, pfx, config, staging, '(current)', 'INSTALL' if a.install else 'CHECK')
    LOG.info('\nInstallation detected\n  Starfield: %s\n  Profile: %s\n  Deployment: %s',
             game, '(current)', data['deploy_mode'])
    probe_lock(staging)
    return staging


def inspect_managed_profile(rpc, game, version):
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
    base = rpc.current_profile(g, profiles)
    ver = rpc.job('games.version.get.start', {
                  'game': APP, 'profile': base})
    require(str(ver.get('version', '')).split('.')[:3] == version.split('.') and Path(ver.get(
        'game_path', '')).resolve() == game, f'Starfield version {ver.get("version")} is not supported (needs {version})')
    return catalogue, g, profiles, byname, ver, base


def inspect_managed_client(mod_name, base, files, profiles, current, mods):
    possible = [x for x in current if x.get(
        'kind') == 'mod' and x['name'].casefold().startswith('constellation multiplayer')]
    if mod_name:
        name = mod_name
    elif len(possible) == 1:
        name = possible[0]['name']
    elif len(possible) > 1:
        raise ValueError(
            'Multiple Constellation mods detected: ' + ', '.join(x['name'] for x in possible) + '; specify --mod-name and disable duplicates manually')
    else:
        name = 'Constellation Multiplayer'
    require(name not in ('', '.', '..') and Path(name).name ==
            name and '\\' not in name, 'Invalid mod name')
    other_enabled = any(x['name'] != name and x.get('enabled') for x in possible)
    selected = next((x for x in current if x.get('kind')
                    == 'mod' and x['name'] == name), None)
    if selected:
        LOG.debug('Selected mod %s path from Amethyst mods.list: %s',
                  name, selected.get('path'))
    read_only = bool(selected and (selected.get('link') or {}).get('read_only'))
    same = bool(selected and selected.get('path')
                and staged_payload_matches(files, Path(selected['path'])))
    replace = bool(selected and not same)
    affected = []
    if replace or not selected:
        for prof in profiles:
            if prof['name'] == base:
                continue
            for row in mods(prof['name']):
                if row.get('kind') == 'mod' and row['name'] == name:
                    # Conservative: a same-named entry may be shared or linked.
                    affected.append(prof['name'])
    return name, selected, same, tuple(affected), read_only, other_enabled


def managed_client_actions(profile, g, name, same, replace, files, dependencies, catalogue, game):
    actions = []
    if g.get('deploy_active'):
        actions.append(RestoreDeployment(APP, g['last_deployed_profile']))
    if not same:
        actions.append(ImportMod(APP, profile, name, tuple(files), replace))
    actions.extend([
        VerifyStagedPayload(APP, profile, name, tuple(files),
                            'mods.requirements.get' in catalogue),
        SetModEnabled(APP, profile, name, True),
        VerifyPluginInventory(APP, profile),
        SetPluginEnabled(APP, profile, 'ConstellationMP.esm', True),
        DeployProfile(APP, profile),
        VerifyDeployment(game, tuple(files), tuple(dependencies))
    ])
    return actions


# ---- Workflow orchestration ----

def inspect_manual(a, game, pfx, files, version, local, roots, names):
    require(not names, 'Constellation is still managed by Amethyst: ' + ', '.join(sorted(names)))
    if roots:
        LOG.warning('Amethyst is configured; later deployments may move standalone client files.')
    verify_standalone_version(game, version)
    dependency_check(game, pfx, version)
    client_files, obsolete = inspect_standalone_client(game, pfx, files)
    return InstallationEnvironment(
        game, local, client_files=client_files, obsolete_client_files=obsolete,
        manager_configured=bool(roots)
    )


def inspect_managed(a, rpc, game, pfx, files, version, local):
    catalogue, g, profiles, byname, ver, base = inspect_managed_profile(rpc, game, version)
    LOG.info('Current profile: %s', base)

    def mods(profile):
        return rpc.list_mods(APP, profile)

    current = mods(base)
    dependency_check(game, pfx, version, current)
    name, selected, same, affected, read_only, other_enabled = inspect_managed_client(
        a.mod_name, base, files, profiles, current, mods
    )
    if affected:
        LOG.warning('Shared profiles: %s', affected)
    if g.get('deploy_active'):
        require(g.get('last_deployed_profile') in byname,
                'Unknown currently deployed profile; restore manually first')
    if selected and 'mods.requirements.get' in catalogue:
        requirement_summary(rpc.call('mods.requirements.get', {
            'game': APP, 'profile': base, 'mods': [name]
        }))
    return InstallationEnvironment(
        game, local, tuple(files), tuple(rel for _, rel in dependency_paths(version)),
        managed=ManagedEnvironment(
            base, name, bool(selected), same, bool(g.get('deploy_active')),
            g.get('last_deployed_profile'), affected,
            'mods.requirements.get' in catalogue, read_only, other_enabled
        )
    )


def install(a, archive, game, pfx, files, version):
    closed_processes()
    local = inspect_local(archive, game, pfx, files, a.with_ncrypt)
    with ExitStack() as stack:
        rpc = staging = None
        if a.manual_client:
            roots, names = manager_inventory(game, a.amethyst_config)
            environment = inspect_manual(a, game, pfx, files, version, local, roots, names)
        else:
            staging = managed_staging(a, game, pfx)
            roots = (staging,)
            command = shlex.split(a.amethyst_cli)
            require(command, 'Empty CLI command')
            rpc = stack.enter_context(Amethyst(command, job_timeout=a.job_timeout))
            environment = inspect_managed(a, rpc, game, pfx, files, version, local)
        environment = dataclass_replace(environment, steam=inspect_steam(a, local.launcher))
        plan = make_plan(environment, installation_decisions(a))
        destructive = (
            (a.manual_client and bool(roots))
            or any(isinstance(action, ImportMod) and action.replace for action in plan)
            or any(isinstance(action, WriteFile) and action.previous_sha256 is not None
                   for action in plan)
        )
        if destructive and not a.manual_client:
            LOG.warning('Amethyst mods are not included in the application backup.')
        plan = authorize_plan(a, plan, 'Proceed with installation?', destructive=destructive)
        if plan is None:
            return 0 if a.dry_run else 1
        context = ExecutionContext(
            game, pfx, ownership(game, pfx), rpc=rpc, staging=staging,
            staging_roots=tuple(sorted(roots))
        )
        closed_processes()
        plan_execute(plan, context)
        if a.manual_client:
            LOG.info('ACTION REQUIRED — Enable ConstellationMP.esm in Starfield Plugins.txt.')
        else:
            LOG.info('Installation completed. Amethyst owns client deployment.')
        return 0
