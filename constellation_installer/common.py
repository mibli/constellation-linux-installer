"""Shared installation planning and authorized local operations."""

import json
import logging
import shlex
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Optional, Tuple

from . import backup as backup_module
from . import compatibility, steam
from .actions import (
    ActionPlan, AlternativeAction, BackupFiles, ExecutionContext, PrintManualLaunchOptions,
    SetSteamLaunchOptions, WriteFile, ownership, plan_execute
)
from .exceptions import SteamConfigurationRequired
from .payload import CLIENT
from .utils import confirm, require, sha

LOG = logging.getLogger('constellation')


# Editable release policy: only exact archive-template saves are eligible.
# Character storage is not yet confirmed by the developers; preserve by default.
BACKUP_TEMPLATE_SAVES = False
PURGE_TEMPLATE_SAVES = True
BACKUP_CHARACTER_DATA = False
PURGE_CHARACTER_DATA = False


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
        return SetSteamLaunchOptions(path, snapshot, old, new, options)
    LOG.info('\nOptional Steam launch options change — account %s',
             path.parent.parent.name)
    # Old options may contain private values; don't write them to diagnostics.
    if sys.stdin.isatty():
        print('Current:  '+(repr(old) if old is not None else '(not set)'))
    LOG.info('Proposed: %s\nPrevious options will be backed up automatically. Keep Steam closed.\n', options)
    if not a.set_steam_launch_options:
        if not sys.stdin.isatty() or not confirm("Replace Steam launch options automatically?", default=False):
            return None
    return SetSteamLaunchOptions(path, snapshot, old, new, options)


def steam_configuration_action(a, launcher, automatic):
    options = launch_options(launcher, a.with_ncrypt)
    manual = PrintManualLaunchOptions(options)
    if automatic is None:
        return manual
    require(automatic.options == options, 'Launch options changed after the preview')
    return AlternativeAction((automatic,), (manual,))


@dataclass(frozen=True)
class FileObservation:
    destination: Path
    source: Optional[Path] = None
    content: Optional[dict] = None
    source_digest: Optional[str] = None
    installed_digest: Optional[str] = None
    kind: Optional[str] = None
    matches: bool = False
    linked: bool = False
    owned: bool = False


@dataclass(frozen=True)
class LocalEnvironment:
    launcher: Path
    files: Tuple[FileObservation, ...]
    ncrypt_present: bool = False
    ncrypt_case_conflict: bool = False


def observe_file(destination, source, kind=None, digest=None):
    installed = sha(destination) if destination.exists() else None
    digest = digest if digest is not None else sha(source)
    return FileObservation(
        destination, source=source, source_digest=digest,
        installed_digest=installed, kind=kind, matches=installed == digest,
        linked=destination.is_symlink() or (
            destination.exists() and destination.stat().st_nlink > 1
        )
    )


def inspect_local(archive, game, pfx, files, with_ncrypt=False):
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
                'SfsePath': steam.winpath(pfx, game/'sfse_loader.exe'),
                'DllPath': steam.winpath(pfx, game/CLIENT)}
    receipt = {'Files': [
        {'Path': str(r).replace('/', '\\'), 'Sha256': h, 'Preexisting': False}
        for _, r, h in files
    ]}
    observed = []
    for source in sorted((archive/'launcher').iterdir()):
        if source.is_file():
            require(source.name.casefold() != 'ncrypt.dll',
                    'Put NCrypt in linux-compat, not launcher/')
            observed.append(observe_file(launcher.parent/source.name, source, 'launcher'))
    dst = launcher.parent/'ncrypt.dll'
    case_conflict = launcher.parent.is_dir() and any(
        p.name.casefold() == 'ncrypt.dll' and p.name != 'ncrypt.dll'
        for p in launcher.parent.iterdir()
    )
    if with_ncrypt:
        source = compatibility.compatibility_payload(archive)
        item = observe_file(dst, source, 'launcher')
        entry = ownership(game, pfx)['files'].get(str(dst), {})
        observed.append(replace(
            item, kind='ncrypt',
            owned=entry.get('kind') == 'launcher' and entry.get('sha256') == item.installed_digest
        ))
    for source in shipped:
        observed.append(observe_file(saves/source.name, source, 'save'))
    for dst, content, kind in (
        (config/'launcher-settings.json', settings, 'settings'),
        (config/'install-receipt.json', receipt, 'receipt')
    ):
        installed = sha(dst) if dst.exists() else None
        matches = False
        if installed is not None:
            old = json.loads(dst.read_text(encoding='utf-8-sig'))
            if kind == 'settings':
                def canon(x):
                    return str(x).replace('\\', '/').casefold()
                matches = all(canon(old.get(k)) == canon(content[k]) for k in ('SfsePath', 'DllPath'))
            else:
                def norm(x):
                    return sorted(x.get('Files', []), key=lambda e: e['Path'].casefold())
                matches = norm(old) == norm(content)
        observed.append(FileObservation(
            dst, content=content, installed_digest=installed, kind=kind, matches=matches
        ))
    ncrypt = launcher.parent/'ncrypt.dll'
    return LocalEnvironment(
        launcher, tuple(observed), ncrypt.exists() or ncrypt.is_symlink(), case_conflict
    )


def local_actions(environment, update, with_ncrypt=False):
    """Apply local installation policy to observations, without filesystem access."""
    from .exceptions import ReplacementRequired

    require(not environment.ncrypt_case_conflict, 'Case-variant ncrypt.dll exists; resolve manually')
    require(with_ncrypt or not environment.ncrypt_present,
            'Existing application-local ncrypt.dll: uninstall/adopt it or remove it manually before normal installation')
    actions = []
    for item in environment.files:
        exists = item.installed_digest is not None
        if item.kind == 'ncrypt' and not with_ncrypt:
            continue
        if item.kind == 'settings' and exists:
            require(item.matches, 'Existing launcher settings reference another game; resolve manually')
            continue
        if item.matches or (item.kind == 'save' and exists):
            continue
        if item.kind == 'ncrypt' and exists:
            require(item.owned, 'Different unowned or modified ncrypt.dll: inspect/remove it manually before installing')
            if not update:
                raise ReplacementRequired('Bundled NCrypt differs')
        require(not exists or update, f'File differs: {item.destination}; use --update explicitly')
        kind = 'launcher' if item.kind == 'ncrypt' else item.kind
        actions.append(WriteFile(
            item.destination, item.source, item.content, item.installed_digest,
            kind if kind in ('launcher', 'receipt') else None
        ))
    return actions


def common_plan(archive, game, pfx, files, update, with_ncrypt=False):
    """Compatibility entry point for callers that have not separated discovery."""
    environment = inspect_local(archive, game, pfx, files, with_ncrypt)
    return environment.launcher, local_actions(environment, update, with_ncrypt)


def apply_common(plan, pfx, game):
    context = ExecutionContext(game, pfx, ownership(game, pfx))
    require(plan_execute(ActionPlan(plan), context), 'Local installation interrupted')


def replacement_paths(plan):
    """Return destinations that would replace existing files."""
    return [action.destination for action in plan if action.previous_sha256 is not None]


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


def execute_backup(a, game, pfx, paths):
    action = BackupFiles(tuple(paths), a.backup_dir)
    context = ExecutionContext(game, pfx, {})
    require(
        plan_execute(ActionPlan([action]), context),
        'Backup interrupted'
    )
