"""Backup and offline Steam configuration actions."""

from dataclasses import dataclass, field
import logging
from pathlib import Path
from typing import Optional, Tuple

from .. import backup, steam
from .base import Action
from .context import Resource
from ..utils import require

LOG = logging.getLogger('constellation')


@dataclass(frozen=True)
class BackupFiles(Action):
    needs = (Resource.LOCAL_FILES,)

    paths: Tuple[Path, ...]
    backup_dir: Optional[Path] = None

    @property
    def description(self):
        return f'Back up {len(self.paths)} selected file(s)'

    def check(self, context, *, confirmed=False):
        for path in self.paths:
            require(
                path.is_file()
                and not path.is_symlink()
                and path.resolve() == path
                and (path.is_relative_to(context.game) or path.is_relative_to(context.prefix)),
                f'Unsafe backup source: {path}'
            )

    def execute(self, context):
        backup.backup_files(
            context.game, context.prefix, self.paths, self.backup_dir
        )


@dataclass(frozen=True)
class SetSteamLaunchOptions(Action):
    path: Path
    snapshot: tuple = field(repr=False)
    previous: Optional[str] = field(repr=False)
    updated: bytes = field(repr=False)
    options: str = field(repr=False)

    @property
    def description(self):
        return 'Configure offline Steam launch options'

    def check(self, context, *, confirmed=False):
        require(not steam.steam_running(), 'Steam started after the preview')
        require(steam.steam_config_snapshot(self.path) == self.snapshot,
                'Steam config changed after the preview')

    def execute(self, context):
        if self.updated != self.snapshot[0]:
            destination = backup.backup_configuration(
                steam.launch_options_backup_data(self.path, self.previous, self.options),
                'steam-launch-options.json',
                'steam-launch-options'
            )
            LOG.info(
                "\n"
                "Previous Steam launch options backed up to:\n"
                "  %s\n"
                "  Keep this private; launch arguments may contain sensitive values.\n",
                destination
            )
        steam.apply_launch_options(self.path, self.snapshot, self.updated)
