"""Standalone and Amethyst installation and preflight workflows."""

import logging
import re
import shlex
import struct
from pathlib import Path

from .amethyst import (
    Amethyst, config_paths, manager_inventory, probe_lock
)
from .common import (
    backup_selection, common_plan,
    replacement_paths, steam_configuration_action, steam_options_plan
)
from .actions import (
    BackupFiles, DeployProfile, ExecutionContext, ImportMod, RestoreDeployment,
    SetModEnabled, SetPluginEnabled, VerifyDeployment, VerifyDeploymentState,
    VerifyLocalPlan, VerifyPluginInventory, VerifyStagedPayload, WriteFile, ownership,
    plan_execute
)
from .payload import make_archive, staged_payload_matches
from .prerequisites import dependency_check, dependency_paths
from .safety import closed_processes
from .steam import APP
from .terminal import confirm_overridable, install_preview, preview_group, requirement_summary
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


def standalone_client_plan(game, pfx, files, update, staging_roots):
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
        require(not dst.exists() or (update and dst.stat().st_nlink == 1),
                f'Existing client conflict: {dst}; use --update only for standalone files')
        client.append(WriteFile(dst, source, None, sha(dst) if dst.exists() else None, 'client'))
    return client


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
    actions.append(
        VerifyDeploymentState(APP, profile, g.get('deploy_active'),
                              g.get('last_deployed_profile'))
    )
    if g.get('deploy_active'):
        actions.append(RestoreDeployment(APP, g['last_deployed_profile']))
    if not same:
        client_zip = make_archive(files)
        actions.append(ImportMod(APP, profile, name, client_zip, replace))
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
    launcher, plan = common_plan(
        archive, game, pfx, files, a.update, a.with_ncrypt)
    client = standalone_client_plan(game, pfx, files, a.update, staging_roots)
    plan = client+plan
    install_preview(plan)
    if not a.install:
        LOG.info('\nPreflight passed. No installation changes made.')
        return 0
    require(a.manual_client, 'Standalone installation requires --manual-client')
    steam_action = steam_configuration_action(a, launcher, steam_options_plan(a, launcher))
    backup = prepare_install_backup(a, pfx, plan)
    if not confirm_overridable(a, 'Do you want to continue with manual installation?',
                               destructive=(bool(staging_roots) or bool(replacement_paths(plan)))):
        LOG.info('Cancelled. No installation changes made.')
        return 1
    closed_processes()
    fresh_roots, fresh_mods = manager_inventory(game, a.amethyst_config)
    require((fresh_roots, fresh_mods) == (staging_roots, manager_mods),
            'Amethyst ownership changed; rerun checks')
    context = ExecutionContext(
        game, pfx, ownership(game, pfx), staging_roots=tuple(sorted(staging_roots))
    )
    actions = []
    if a.backup and backup:
        actions.append(BackupFiles(tuple(backup), a.backup_dir))
    actions.extend(plan)
    actions.append(steam_action)
    if not plan_execute(actions, context):
        return 1
    LOG.info('\nACTION REQUIRED — Enable ConstellationMP.esm in Starfield Plugins.txt before launch; standalone plugin activation is manual.\n')
    return 0


def managed_installation(a, archive, game, pfx, files, version):
    staging = managed_staging(a, game, pfx)
    dependencies = [rel for _, rel in dependency_paths(version)]
    launcher, plan = common_plan(
        archive, game, pfx, files, a.update, a.with_ncrypt)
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
        steam_action = steam_configuration_action(a, launcher, steam_options_plan(a, launcher))
        if replace or bool(replacement_paths(plan)):
            LOG.warning(
                'Replacement is permanent. Amethyst mods are not included in the installer backup.')
        backup = prepare_install_backup(a, pfx, plan)
        if not confirm_overridable(a, 'Do you want to continue with the listed installation changes?',
                                   destructive=(replace or bool(replacement_paths(plan)))):
            LOG.info('Cancelled. No installation changes made.')
            return 1
        closed_processes()
        probe_lock(staging)
        context = ExecutionContext(
            game, pfx, ownership(game, pfx), rpc=rpc, staging=staging,
            staging_roots=(staging,)
        )
        actions = []
        if a.backup and backup:
            actions.append(BackupFiles(tuple(backup), a.backup_dir))
        actions.extend(managed_client_actions(
            a.profile, g, name, same, replace, files, dependencies, catalogue, game
        ))
        actions.append(VerifyLocalPlan(
            archive, tuple(files), a.update, a.with_ncrypt, launcher, tuple(plan)
        ))
        actions.extend(plan)
        actions.append(steam_action)
        if not plan_execute(actions, context):
            return 1
        LOG.info(
            'Installation completed. Amethyst owns client deployment; use it for updates/removal.')
    LOG.info('\nRemove launch options before single-player. Do not use launcher update/uninstall on Amethyst-owned files.\n')
    return 0
