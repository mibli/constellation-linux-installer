"""Shared installation planning and authorized local operations."""

import json
import logging
import shlex
import sys
import zipfile

from . import backup as backup_module
from . import compatibility, steam
from .actions import plan_execute
from .config_actions import BackupFiles, SetSteamLaunchOptions
from .exceptions import SteamConfigurationRequired
from .local_actions import LocalContext, WriteFile, ownership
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


def finish_steam_options(a, launcher, plan):
    options = launch_options(launcher, a.with_ncrypt)
    if plan is not None:
        path, snapshot, old, new, desired = plan
        try:
            require(desired == options, 'Launch options changed after the preview')
            action = SetSteamLaunchOptions(path, snapshot, old, new, options)
            require(
                plan_execute([action], None, lambda action, exc: False),
                'Steam configuration interrupted'
            )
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


def apply_common(plan, pfx, game, manual=False):
    context = LocalContext(game, pfx, ownership(game, pfx))
    local = pfx/'drive_c/users/steamuser/AppData/Local'
    actions = []
    for dst, source, content, expected in plan:
        kind = (
            'client' if manual and dst.is_relative_to(game) else
            'launcher' if dst.parent == local/'Programs/Constellation' else
            'receipt' if dst == local/'Constellation/install-receipt.json' else
            None
        )
        actions.append(WriteFile(dst, source, content, expected, kind))
    require(
        plan_execute(actions, context, lambda action, exc: False),
        'Local installation interrupted'
    )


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
    context = LocalContext(game, pfx, {})
    require(
        plan_execute([action], context, lambda action, exc: False),
        'Backup interrupted'
    )
