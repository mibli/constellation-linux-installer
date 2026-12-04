"""Standalone and Amethyst installation and preflight workflows."""

import logging
import re
import shlex
import struct
from pathlib import Path
from dataclasses import dataclass, replace as dataclass_replace
from typing import Optional, Tuple

from .amethyst import (
    Amethyst, config_paths, manager_inventory, probe_lock
)
from .common import (
    FileObservation, LocalEnvironment, inspect_local, local_actions, observe_file,
    backup_selection, launch_options,
    replacement_paths, steam_options_plan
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
from .terminal import confirm_overridable, preview_plan, preview_group, requirement_summary
from .utils import confirm, require, sha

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
    name: str
    installed: bool
    matches: bool
    deployment_active: bool
    deployed_profile: Optional[str]
    shared_profiles: Tuple[str, ...] = ()
    inspect_requirements: bool = False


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
    steam: Optional[SetSteamLaunchOptions] = None


@dataclass(frozen=True)
class InstallationDecisions:
    profile: str = 'Default'
    update: bool = False
    with_ncrypt: bool = False
    allow_shared_update: bool = False
    backup: bool = False
    backup_dir: Optional[Path] = None
    configure_steam: bool = False
    install: bool = True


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
    """Build the complete action sequence from observations and user decisions."""
    local = local_actions(environment.local, decisions.update, decisions.with_ncrypt)
    if environment.managed is None:
        client = standalone_client_actions(environment, decisions)
        replacements = replacement_paths(client + local)
    else:
        managed = environment.managed
        require(not managed.installed or managed.matches or decisions.update,
                'Existing mod differs; use --update for explicit replacement')
        if not managed.installed:
            require(not managed.shared_profiles,
                    f'Mod name exists in other profiles {managed.shared_profiles}')
        if not managed.matches:
            require(not managed.shared_profiles or decisions.allow_shared_update,
                    'Replacement may affect other profiles; explicit --allow-shared-update required')
        client = managed_client_actions(
            decisions.profile,
            {'deploy_active': managed.deployment_active,
             'last_deployed_profile': managed.deployed_profile},
            managed.name, managed.matches, managed.installed and not managed.matches,
            environment.payload, environment.dependencies,
            {'mods.requirements.get'} if managed.inspect_requirements else set(),
            environment.game
        )
        replacements = replacement_paths(local)
    actions = []
    if decisions.install and decisions.backup and replacements:
        from .common import BACKUP_TEMPLATE_SAVES, BACKUP_CHARACTER_DATA
        paths = tuple(sorted({
            path for path in replacements
            if (path.suffix.casefold() != '.sfs' or BACKUP_TEMPLATE_SAVES)
            and (path.name != 'characters.json' or BACKUP_CHARACTER_DATA)
        }))
        if paths:
            actions.append(BackupFiles(paths, decisions.backup_dir))
    actions.extend(client)
    actions.extend(local)
    if decisions.install:
        options = launch_options(environment.local.launcher, decisions.with_ncrypt)
        manual = PrintManualLaunchOptions(options)
        automatic = environment.steam
        if decisions.configure_steam and automatic is not None:
            require(automatic.options == options, 'Launch options changed after preview')
            actions.append(AlternativeAction((automatic,), (manual,)))
        else:
            actions.append(manual)
    return ActionPlan(actions)


def installation_decisions(a):
    return InstallationDecisions(
        profile=a.profile, update=a.update, with_ncrypt=a.with_ncrypt,
        allow_shared_update=a.allow_shared_update, backup=a.backup,
        backup_dir=a.backup_dir, install=a.install
    )


# ---- Shared installation authorization ----

def prepare_install_backup(a, pfx, plan):
    backup = backup_selection(
        a, pfx, replacement_paths(plan))
    if backup:
        preview_group('Optional backup — files included', backup)
        if a.wizard and not a.backup:
            a.backup = confirm('Back up the listed files before replacement?', default=False)
    return backup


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
              game, pfx, config, staging, a.profile, 'INSTALL' if a.install else 'CHECK')
    LOG.info('\nInstallation detected\n  Starfield: %s\n  Profile: %s\n  Deployment: %s',
             game, a.profile, data['deploy_mode'])
    closed_processes()
    probe_lock(staging)
    return staging


def inspect_managed_profile(rpc, game, profile, version):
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
    exists = profile in byname
    require(
        exists, 'Target profile absent; create it in Amethyst or select an existing --profile')
    base = profile
    require(not byname[base].get('is_group'),
            'Profile groups are not supported by this installer')
    ver = rpc.job('games.version.get.start', {
                  'game': APP, 'profile': base})
    require(str(ver.get('version', '')).split('.')[:3] == version.split('.') and Path(ver.get(
        'game_path', '')).resolve() == game, f'Starfield version {ver.get("version")} is not supported (needs {version})')
    return catalogue, g, profiles, byname, ver


def select_managed_client(a, files, profiles, current, mods):
    base = a.profile
    exists = any(profile['name'] == base for profile in profiles)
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
    return name, selected, same, replace, affected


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

def standalone(a, archive, game, pfx, files, version):
    closed_processes()
    staging_roots, manager_mods = manager_inventory(game, a.amethyst_config)
    require(not manager_mods, 'Constellation is still managed by Amethyst: ' +
            ', '.join(sorted(manager_mods))+'; remove it from the GUI first or use --amethyst')
    if staging_roots:
        LOG.warning("Amethyst is configured for Starfield, but no staged Constellation client was found.\n"
                    "Manual installation is possible; later Amethyst deployments or restores may move\n"
                    "these files. Amethyst integration is recommended for regular use.")
    verify_standalone_version(game, version)
    dependency_check(game, pfx, version)
    local = inspect_local(archive, game, pfx, files, a.with_ncrypt)
    client_files, obsolete = inspect_standalone_client(game, pfx, files)
    environment = InstallationEnvironment(
        game, local, client_files=client_files, obsolete_client_files=obsolete,
        manager_configured=bool(staging_roots)
    )
    decisions = installation_decisions(a)
    plan = make_plan(environment, dataclass_replace(decisions, install=False))
    if not a.install:
        preview_plan(plan)
        LOG.info('\nPreflight passed. No installation changes made.')
        return 0
    require(a.manual_client, 'Standalone installation requires --manual-client')
    automatic = steam_options_plan(a, local.launcher)
    prepare_install_backup(a, pfx, plan)
    execution = make_plan(
        dataclass_replace(environment, steam=automatic),
        dataclass_replace(decisions, backup=a.backup, configure_steam=automatic is not None)
    )
    preview_plan(execution)
    if not confirm_overridable(a, 'Do you want to continue with manual installation?',
                               destructive=(bool(staging_roots) or bool(replacement_paths(plan)))):
        LOG.info('Cancelled. No installation changes made.')
        return 1
    closed_processes()
    context = ExecutionContext(
        game, pfx, ownership(game, pfx), staging_roots=tuple(sorted(staging_roots))
    )
    if not plan_execute(execution, context):
        return 1
    LOG.info('\nACTION REQUIRED — Enable ConstellationMP.esm in Starfield Plugins.txt before launch; standalone plugin activation is manual.\n')
    return 0


def managed_installation(a, archive, game, pfx, files, version):
    staging = managed_staging(a, game, pfx)
    dependencies = [rel for _, rel in dependency_paths(version)]
    local = inspect_local(archive, game, pfx, files, a.with_ncrypt)
    command = shlex.split(a.amethyst_cli)
    require(bool(command), 'Empty CLI command')
    with Amethyst(command, job_timeout=a.job_timeout) as rpc:
        catalogue, g, profiles, byname, ver = inspect_managed_profile(rpc, game, a.profile, version)
        base = a.profile
        def mods(profile):
            return rpc.list_mods(APP, profile)
        current = mods(base)
        dependency_check(game, pfx, version, current)
        name, selected, same, replace, affected = select_managed_client(
            a, files, profiles, current, mods
        )
        LOG.info('  [OK] Starfield %s', ver['version'])
        LOG.info('  Client: %s %s', name,
                 '(already matches)' if same else '(replace)' if replace else '(import)')
        if affected:
            LOG.warning('WARNING shared profiles: %s', affected)
        if g.get('deploy_active'):
            require(g.get('last_deployed_profile') in byname,
                    'Unknown currently deployed profile; restore manually first')
        if selected and 'mods.requirements.get' in catalogue:
            report = rpc.call('mods.requirements.get', {
                              'game': APP, 'profile': base, 'mods': [name]})
            requirement_summary(report)
        environment = InstallationEnvironment(
            game, local, tuple(files), tuple(dependencies),
            managed=ManagedEnvironment(
                name, bool(selected), same, bool(g.get('deploy_active')),
                g.get('last_deployed_profile'), tuple(affected),
                'mods.requirements.get' in catalogue
            )
        )
        decisions = installation_decisions(a)
        plan = make_plan(environment, dataclass_replace(decisions, install=False))
        if not a.install:
            preview_plan(plan)
            LOG.info('\nPreflight passed. No installation changes made.')
            LOG.debug('Amethyst may maintain its own job history.')
            return 0
        automatic = steam_options_plan(a, local.launcher)
        local_plan = local_actions(local, a.update, a.with_ncrypt)
        if replace or bool(replacement_paths(local_plan)):
            LOG.warning(
                'Replacement is permanent. Amethyst mods are not included in the installer backup.')
        prepare_install_backup(a, pfx, local_plan)
        execution = make_plan(
            dataclass_replace(environment, steam=automatic),
            dataclass_replace(decisions, backup=a.backup, configure_steam=automatic is not None)
        )
        preview_plan(execution)
        if not confirm_overridable(a, 'Do you want to continue with the listed installation changes?',
                                   destructive=(replace or bool(replacement_paths(local_plan)))):
            LOG.info('Cancelled. No installation changes made.')
            return 1
        closed_processes()
        probe_lock(staging)
        context = ExecutionContext(
            game, pfx, ownership(game, pfx), rpc=rpc, staging=staging,
            staging_roots=(staging,)
        )
        if not plan_execute(execution, context):
            return 1
        LOG.info(
            'Installation completed. Amethyst owns client deployment; use it for updates/removal.')
    LOG.info('\nRemove launch options before single-player. Do not use launcher update/uninstall on Amethyst-owned files.\n')
    return 0
