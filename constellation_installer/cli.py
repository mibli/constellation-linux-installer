"""Argument parsing and validation."""

import argparse
from pathlib import Path


def parse_args(archive_root, version):
    parser = argparse.ArgumentParser(
        description='Experimental Constellation installer using Amethyst protocol v1')
    parser.add_argument('--version', action='version',
                   version=f'Constellation Linux Installer v{version}')
    parser.add_argument('--amethyst', action='store_true',
                   help='Require Amethyst (otherwise detected automatically)')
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
    parser.add_argument('--manual-steam', action='store_true',
                        help='Print Steam launch options instead of editing them')
    parser.add_argument('--set-steam-launch-options', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--game', type=Path)
    parser.add_argument('--prefix', type=Path)
    parser.add_argument('--archive', type=Path,
                   default=archive_root)
    parser.add_argument('--game-version',
                   help='Override required Starfield version if release cannot be detected')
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
    parser.add_argument('--purge', action='store_true',
                   help='Purge selected Constellation data and login settings; independent of --uninstall')
    backup = parser.add_mutually_exclusive_group()
    backup.add_argument('--backup', dest='backup', action='store_true',
                        help='Back up affected local files (default)')
    backup.add_argument('--no-backup', dest='backup', action='store_false',
                        help='Skip application file backups')
    parser.set_defaults(backup=None)
    parser.add_argument('--backup-dir', type=Path,
                   help='Parent directory for application backups')
    parser.add_argument('--destructive', action='store_true',
                   help='With --yes, explicitly authorize replacement/removal/purge without prompts')
    parser.add_argument('--yes', action='store_true')
    parser.add_argument('--job-timeout', type=int, default=900)
    return parser.parse_args()


def select_action(args, version, confirm, require):
    """Default to installation; no interactive mode-selection menu."""
    if not (args.check or args.install or args.uninstall or args.purge):
        args.install = True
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
    require(not args.set_steam_launch_options or (args.install and not args.manual_steam),
            '--set-steam-launch-options requires installation without --manual-steam')
    require(not args.purge or not (args.check or args.install),
            '--purge cannot be combined with --check or --install')
    require(not args.backup_dir or args.backup is not False, '--backup-dir conflicts with --no-backup')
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
