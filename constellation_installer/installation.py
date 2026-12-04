"""Standalone and Amethyst installation and preflight workflows."""

import logging
import re
import shlex
import struct
from pathlib import Path

from .actions import plan_execute
from .amethyst import (
    Amethyst, config_paths, direct_manager_guard, manager_inventory, probe_lock
)
from .common import (
    apply_common, backup_selection, common_plan, execute_backup,
    finish_steam_options, steam_options_plan
)
from .local_actions import ownership
from .managed_actions import (
    DeployProfile, ImportMod, ManagedContext, RestoreDeployment,
    SetModEnabled, SetPluginEnabled
)
from .payload import make_archive, staged_payload_matches, verify_payload
from .prerequisites import dependency_check, dependency_paths
from .safety import closed_processes
from .steam import APP
from .terminal import confirm_overridable, install_preview, preview_group, requirement_summary
from .utils import confirm, require, sha

LOG = logging.getLogger('constellation')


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
            execute_backup(a, game, pfx, backup)
        apply_common(plan, pfx, game, manual=True)
    LOG.info('\nACTION REQUIRED — Enable ConstellationMP.esm in Starfield Plugins.txt before launch; standalone plugin activation is manual.\n')
    finish_steam_options(a, launcher, steam_plan)
    return 0


def managed_installation(a, archive, game, pfx, files, version):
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
            execute_backup(a, game, pfx, backup)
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
