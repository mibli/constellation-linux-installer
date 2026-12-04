"""Argument parsing, interactive action selection and validation."""

import argparse
import sys
from pathlib import Path


def parse_args(archive_root, version):
    parser = argparse.ArgumentParser(
        description='Experimental Constellation installer using Amethyst protocol v1')
    parser.add_argument('--version', action='version',
                   version=f'Constellation Linux Installer v{version}')
    parser.add_argument('--amethyst', action='store_true',
                   help='Use Amethyst backend (managed uninstall is detected automatically)')
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--check', action='store_true')
    group.add_argument('--install', action='store_true')
    group.add_argument('--uninstall', action='store_true')
    parser.add_argument('--manual-client', action='store_true',
                   help='Standalone client installation; no Amethyst-owned Constellation files')
    parser.add_argument('--dry-run', action='store_true',
                   help='Preview uninstall or purge without removing files')
    parser.add_argument('--adopt-existing', action='store_true',
                   help='Uninstall: additionally include untracked files verified against available archive files')
    parser.add_argument('--log', type=Path,
                   help='Write diagnostics to this path instead of the default log directory')
    parser.add_argument('--steam-root', type=Path)
    parser.add_argument('--steam-account',
                   help='Steam userdata account directory ID (for optional offline launch options edit)')
    parser.add_argument('--set-steam-launch-options', action='store_true',
                   help='Opt in to offline Steam launch options replacement with automatic backup; fallback to manual if unavailable')
    parser.add_argument('--game', type=Path)
    parser.add_argument('--prefix', type=Path)
    parser.add_argument('--archive', type=Path,
                   default=archive_root)
    parser.add_argument('--game-version',
                   help='Override required Starfield version if release cannot be detected')
    parser.add_argument('--profile', default='default')
    parser.add_argument('--mod-name',
                   help='Explicit existing mod name or name for a new mod')
    parser.add_argument('--amethyst-config', type=Path,
                   help='Amethyst config root, containing games/Starfield/paths.json')
    parser.add_argument('--amethyst-cli', default='amethyst-mod-manager-cli',
                   help='CLI command, shell-style quoted arguments permitted')
    parser.add_argument('--with-ncrypt', action='store_true',
                   help='Explicitly install the legacy NCrypt backport and print its override (optional bundle required)')
    parser.add_argument('--update', action='store_true',
                   help='Permit replacement of the selected existing mod and launcher/receipt')
    parser.add_argument('--allow-shared-update', action='store_true',
                   help='Permit replacement of a mod also referenced by another profile')
    parser.add_argument('--wizard', action='store_true',
                   help='Interactive action selection if no action is supplied')
    parser.add_argument('--purge', action='store_true',
                   help='Purge selected Constellation data and login settings; independent of --uninstall')
    parser.add_argument('--backup', action='store_true',
                   help='Opt-in private ZIP backup of application files before changes (not Amethyst mods)')
    parser.add_argument('--backup-dir', type=Path,
                   help='Parent directory for opt-in backups')
    parser.add_argument('--destructive', action='store_true',
                   help='With --yes, explicitly authorize replacement/removal/purge without prompts')
    parser.add_argument('--yes', action='store_true')
    parser.add_argument('--job-timeout', type=int, default=900)
    return parser.parse_args()


def select_action(args, version, confirm, require):
    """Select a default action or return False when the wizard is cancelled."""
    if not (args.check or args.install or args.uninstall or args.purge):
        if sys.stdin.isatty() and not args.yes:
            args.wizard = True
            print(
                f"Constellation Linux Installer — experimental v{version}\n"
                "\n"
                "Selecting an action does not install or remove anything.\n"
                "Planned changes will always be listed before confirmation.\n"
                "\n"
                "1. Check prerequisites\n"
                "2. Install / update\n"
                "3. Uninstall Constellation\n"
                "4. Purge Constellation data (keep installed mod and launcher)\n"
                "0. Exit")
            choice = input('Select [1]: ').strip() or '1'
            require(choice in ('0', '1', '2', '3', '4'), 'Invalid selection')
            if choice == '0':
                return False
            args.check = choice == '1'
            args.install = choice == '2'
            args.uninstall = choice == '3'
            args.purge = choice == '4'

            if args.uninstall or args.purge:
                if args.uninstall and not args.adopt_existing:
                    print(
                        "The launcher and its known self-update artifacts are included automatically.\n"
                        "Other untracked files require exact archive matches.\n"
                        "Managed mods are removed separately through Amethyst.")
                    args.adopt_existing = confirm("Include previously installed, untracked Constellation files?",
                                               default=False)
            else:
                if not (args.amethyst or args.manual_client):
                    args.amethyst = confirm('Use Amethyst?', default=True)
                    args.manual_client = not args.amethyst and args.install
                if args.install and not args.update:
                    args.update = confirm('Allow replacement if files differ (separate confirmation follows)?',
                                       default=True)

        else:
            args.check = True
    return True


def action_name(args):
    return (
        'INSTALL' if args.install else
        'UNINSTALL + PURGE' if args.uninstall and args.purge else
        'UNINSTALL' if args.uninstall else
        'PURGE' if args.purge else
        'CHECK'
    )


def validate_args(args, require):
    require(not args.set_steam_launch_options or args.install,
            '--set-steam-launch-options requires installation')
    require(
        not args.steam_account or (
            args.steam_account.isascii()
            and args.steam_account.isdecimal()
        ),
        'Expected numeric Steam userdata account ID'
    )
    require(not args.purge or not (args.check or args.install),
            '--purge cannot be combined with --check or --install')
    require(not args.backup_dir or args.backup, '--backup-dir requires --backup')
    require(not args.destructive or args.yes,
            '--destructive requires --yes')
    require(not (args.amethyst and args.manual_client), 'Choose one backend')
    require(not args.dry_run or args.uninstall or args.purge,
            '--dry-run requires --uninstall or --purge')
    require(not args.adopt_existing or args.uninstall,
            '--adopt-existing requires --uninstall')
    require(not args.with_ncrypt or not (args.uninstall or args.purge),
            '--with-ncrypt is only for installation or checks')
    require(not (args.uninstall or args.purge) or not args.update,
            'Removal cannot be combined with --update')
    require(args.job_timeout > 0, 'Job timeout must be positive')
    require(not args.allow_shared_update or args.update,
            '--allow-shared-update requires --update')
