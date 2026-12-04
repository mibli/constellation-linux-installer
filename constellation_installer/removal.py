"""Managed and standalone removal and purge workflows."""

import json
import logging
import re
import shlex
from contextlib import ExitStack
from dataclasses import dataclass
from typing import Optional
from pathlib import Path

from .amethyst import (
    Amethyst, config_paths, manager_inventory, probe_lock
)
from .common import (
    PURGE_CHARACTER_DATA, PURGE_TEMPLATE_SAVES, backup_selection
)
from .compatibility import compatibility_payload
from .actions import (
    ActionPlan, BackupFiles, DeployProfile, ExecutionContext, RemoveFile, RemoveMod,
    RestoreDeployment, SetModEnabled, SetPluginEnabled, VerifyClientRemoved,
    ownership, ownership_path, plan_execute, safe_file
)
from .payload import CLIENT, payload
from .safety import closed_processes
from .steam import APP
from .terminal import confirm_overridable, preview_group, preview_plan
from .utils import confirm, require, sha

LOG = logging.getLogger('constellation')


@dataclass(frozen=True)
class ManagedRemovalPlan:
    name: str
    path: Path
    enabled: bool
    plugin_to_disable: Optional[str]
    deployment_active: bool
    deployed_profile: Optional[str]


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
        self.scope = {'game': APP}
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
        self.args.profile = rpc.current_profile(game, profiles)
        self.scope['profile'] = self.args.profile
        LOG.info('Current Amethyst profile: %s', self.args.profile)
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
                    'Constellation exists outside the selected profile or is not in its RPC inventory; select its owning profile in Amethyst or inspect Amethyst')
            return None
        require(len(candidates) == 1,
                'Multiple Constellation mods found: ' + ', '.join(row['name'] for row in candidates) + '; specify --mod-name')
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
        return ManagedRemovalPlan(
            name=name,
            path=path,
            enabled=bool(row.get('enabled')),
            plugin_to_disable=matches[0][0] if matches and matches[0][1]['enabled'] else None,
            deployment_active=active,
            deployed_profile=deployed
        )

def managed_actions(plan, profile):
    actions = []
    if plan.plugin_to_disable:
        actions.append(SetPluginEnabled(APP, profile, plan.plugin_to_disable, False))
    if plan.deployment_active:
        actions.append(RestoreDeployment(APP, profile))
    if plan.enabled:
        actions.append(SetModEnabled(APP, profile, plan.name, False))
    actions.append(RemoveMod(APP, profile, plan.name, plan.path))
    if plan.deployment_active:
        actions.append(DeployProfile(APP, profile))
    actions.append(VerifyClientRemoved())
    return actions


@dataclass(frozen=True)
class RemovalFile:
    path: Path
    digest: str
    kind: str
    owned_digest: Optional[str] = None


@dataclass(frozen=True)
class RemovalEnvironment:
    files: tuple = ()
    managed: Optional[ManagedRemovalPlan] = None
    manager_configured: bool = False


@dataclass(frozen=True)
class RemovalDecisions:
    uninstall: bool = True
    purge: bool = False
    profile: str = 'Default'
    backup: bool = False
    backup_dir: Optional[Path] = None


def make_plan(environment, decisions):
    """Select and order removal actions from facts, without inspecting the host."""
    from .common import BACKUP_TEMPLATE_SAVES, BACKUP_CHARACTER_DATA

    local = []
    for item in environment.files:
        if not decisions.uninstall or item.kind in ('purge', 'template'):
            continue
        if item.kind == 'client' and (environment.manager_configured or environment.managed):
            continue
        if item.kind != 'lifecycle' and item.digest != item.owned_digest:
            continue
        local.append(RemoveFile(item.path, item.digest))
    if decisions.purge:
        selected = {action.destination for action in local}
        for item in environment.files:
            if item.kind not in ('purge', 'template') or item.path in selected:
                continue
            if item.kind == 'template' and (
                not PURGE_TEMPLATE_SAVES or item.digest != item.owned_digest
            ):
                continue
            if item.path.name == 'characters.json' and not PURGE_CHARACTER_DATA:
                continue
            local.append(RemoveFile(item.path, item.digest, forget_ownership=False))
            selected.add(item.path)
    actions = []
    if decisions.backup:
        paths = tuple(sorted({
            action.destination for action in local
            if (action.destination.suffix.casefold() != '.sfs' or BACKUP_TEMPLATE_SAVES)
            and (action.destination.name != 'characters.json' or BACKUP_CHARACTER_DATA)
        }))
        if paths:
            actions.append(BackupFiles(paths, decisions.backup_dir))
    if decisions.uninstall and environment.managed:
        actions.extend(managed_actions(environment.managed, decisions.profile))
    actions.extend(local)
    return ActionPlan(actions)


# ---- Local ownership and removal planning ----

def adopt_existing_files(archive, game, entries, staging_roots, config, launcher, mutable_launcher):
    """Add verified legacy files to the in-memory ownership snapshot only."""
    # Adoption is optional. Only consult package files if an eligible local
    # candidate actually needs evidence; missing/bad evidence never blocks
    # removal of already-owned files or the independently identified RPC mod.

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


def inspect_installed_files(game, pfx, data, config, launcher, mutable_launcher):
    """Select only verified installed files and known launcher lifecycle files."""
    planned = []
    # Explicit uninstall authorizes the canonical launcher and its known
    # self-update artifacts, even if untracked or changed since install.
    # Snapshot current hashes and revalidate before deletion.
    for dst in sorted(mutable_launcher):
        if safe_file(dst):
            planned.append(RemovalFile(dst, sha(dst), 'lifecycle'))
            LOG.debug('Selected launcher lifecycle file: %s', dst)
        elif dst.exists() or dst.is_symlink():
            LOG.warning(
                'KEEP unsafe/linked launcher lifecycle file: %s', dst)
    for raw, entry in data['files'].items():
        dst = Path(raw)
        if dst in mutable_launcher:
            continue
        kind = entry['kind']
        allowed = (kind == 'client' and dst.is_relative_to(game/'Data')
                   or kind == 'launcher' and dst.parent == launcher.parent
                   or kind == 'receipt' and dst == config/'install-receipt.json')
        if not allowed or not safe_file(dst):
            LOG.debug(
                'KEEP (missing, modified, linked or manager-owned): %s', dst)
            continue
        planned.append(RemovalFile(dst, sha(dst), kind, entry['sha256']))
    dll = launcher.parent/'ncrypt.dll'
    if (dll.exists() or dll.is_symlink()) and not any(dll == item.path and item.digest == item.owned_digest for item in planned):
        LOG.info('Preserving unverified/modified NCrypt DLL: %s', dll)
    if not ownership_path(pfx).exists():
        LOG.debug('No ownership manifest found.')
    return planned


def inspect_purge_files(archive, config, session):
    """Select allowlisted data and exact template-save matches."""
    extra = []

    def add_extra(path, kind='purge', expected=None):
        require(safe_file(path), f'Unsafe purge target: {path}')
        if not any(item.path == path for item in extra):
            extra.append(RemovalFile(path, sha(path), kind, expected))
    # Allowlist only; unknown application files are retained for review.
    for name in ('launcher-settings.json', 'cst-launch.txt') + (('characters.json',) if PURGE_CHARACTER_DATA else ()):
        path = config/name
        if path.exists():
            add_extra(path)
    for folder in (config/'stubs', session):
        if folder.exists():
            require(not folder.is_symlink(), f'Unsafe purge directory: {folder}')
            for path in sorted(folder.rglob('*')):
                require(not path.is_symlink(),
                        f'Symlink in purge directory: {path}')
                if path.is_file():
                    add_extra(path)
    if PURGE_TEMPLATE_SAVES:
        templates = archive.expanduser().resolve()/'saves'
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
    return extra


# ---- Preview and authorization ----

def report_removal_policy(a, config, session, launcher, selected, managed_plan):
    retained = []
    for candidate in (
        launcher, config/'install-receipt.json', config/'launcher-settings.json',
        config/'characters.json', config/'cst-launch.txt', config/'stubs', session
    ):
        if (
            candidate.exists()
            and candidate not in selected
            and not any(candidate in path.parents for path in selected)
        ):
            retained.append(candidate)
            LOG.debug('Preserved: %s', candidate)
    if a.uninstall and not a.purge and any(
        path not in (launcher, config/'install-receipt.json') for path in retained
    ):
        LOG.info(
            "\n"
            "Application data remains. Use Purge Constellation data to review its removal.")
    if a.purge:
        if not PURGE_CHARACTER_DATA and (config/'characters.json').exists():
            LOG.info('\nCharacter data is preserved by the current policy.')
        if not a.uninstall:
            LOG.info('Installed launcher, client and installation receipt are preserved.')
    LOG.info('Dependencies, unrelated saves and other Amethyst mods are preserved.')
    if a.uninstall:
        LOG.info(
            "\n"
            "ACTION REQUIRED — Restore or remove Steam launch options manually. Shared prefix dependencies are retained.\n")
    if managed_plan:
        LOG.info('Amethyst mods are not included in the optional file backup.')


def prepare_removal_backup(a, pfx, selected):
    backup = backup_selection(a, pfx, selected)
    if backup:
        LOG.info('\nOptional backup: %d of %d selected removal files.',
                 len(backup), len(selected))
        if set(backup) != set(selected):
            preview_group('Files excluded from backup by policy',
                          set(selected)-set(backup))
        if a.backup is None:
            a.backup = True if a.yes else confirm("Back up the selected removal files (excluding any listed exceptions)?", default=True)
    elif a.backup:
        LOG.info('No files eligible for backup under current policy.')
    return backup


# ---- Workflow orchestration ----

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

    if a.adopt_existing and a.uninstall:
        adopt_existing_files(
            a.archive.expanduser().resolve(), game, data['files'],
            staging_roots, config, launcher, mutable_launcher
        )

    installed = inspect_installed_files(
        game, pfx, data, config, launcher, mutable_launcher
    ) if a.uninstall else []
    purge = inspect_purge_files(a.archive, config, session) if a.purge else []
    environment = RemovalEnvironment(tuple(installed + purge), managed_plan, manager)
    decisions = RemovalDecisions(a.uninstall, a.purge, getattr(a, 'profile', None), backup_dir=a.backup_dir)
    changes = make_plan(environment, decisions)
    selected = [action.destination for action in changes if isinstance(action, RemoveFile)]
    report_removal_policy(a, config, session, launcher, selected, managed_plan)
    if not selected and not managed_plan:
        LOG.info('Nothing eligible for removal.')
        return 0
    if a.dry_run:
        preview_plan(changes)
        LOG.info('Preview only; no files or mods removed or backed up.')
        return 0
    prepare_removal_backup(a, pfx, selected)
    plan = make_plan(environment, RemovalDecisions(
        a.uninstall, a.purge, getattr(a, 'profile', None), a.backup, a.backup_dir
    ))
    preview_plan(plan)
    action = (
        'uninstallation and data purge' if a.uninstall and a.purge else
        'uninstallation' if a.uninstall else
        'purging Constellation data'
    )
    if not confirm_overridable(a, 'Do you want to continue with '+action+'?', destructive=True):
        LOG.info('Cancelled. No files or mods removed or backed up.')
        return 1
    closed_processes()
    context = ExecutionContext(
        game, pfx, data,
        rpc=removal.rpc if removal else None,
        staging=removal.staging if removal else None,
        staging_roots=tuple(sorted(staging_roots))
    )
    if not plan_execute(plan, context):
        return 1
    LOG.info('Completed: %d local file(s) removed%s.', len(selected),
             ' and one Amethyst mod removed' if managed_plan else '')
    return 0
