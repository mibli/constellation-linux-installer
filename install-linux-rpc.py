#!/usr/bin/env python3
"""Experimental Constellation installer for Steam/Proton. Python 3.9+.
Default: install with confirmation; use --check for preflight only.
No downloads or registry edits. Steam config edits are optional and offline only.
"""
import sys
import zipfile
from pathlib import Path

from constellation_installer import cli, compatibility, steam
from constellation_installer.amethyst import manager_inventory
from constellation_installer.common import apply_common, backup_files, common_plan, launch_options
from constellation_installer.exceptions import (
    AmethystConfigurationRequired, GameSelectionRequired, GameVersionRequired,
    PrefixSelectionRequired, ReplacementRequired
)
from constellation_installer.installation import managed_installation, standalone
from constellation_installer.actions import ownership
from constellation_installer.payload import payload, release_version
from constellation_installer.prerequisites import dependency_check, dependency_paths
from constellation_installer.removal import uninstall
from constellation_installer.terminal import LOG, finish_log, setup_log as configure_log
from constellation_installer.utils import confirm, require, sha

# Keep existing entry-point imports available to the offline regression suite.
__all__ = [
    'apply_common', 'backup_files', 'common_plan', 'compatibility',
    'dependency_check', 'dependency_paths', 'launch_options', 'ownership', 'sha'
]

INSTALLER_VERSION = '14'


def setup_log(args):
    configure_log(args, INSTALLER_VERSION, __file__)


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
    if not a.manual_client:
        roots, _ = manager_inventory(game, a.amethyst_config)
        require(roots, 'No Amethyst configuration detected; use --manual-client for standalone installation')
        a.amethyst = True
    if not a.amethyst:
        return standalone(a, archive, game, pfx, files, version)
    return managed_installation(a, archive, game, pfx, files, version)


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
