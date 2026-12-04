"""Backup and offline Steam configuration actions."""

from dataclasses import dataclass, field
import logging
import zipfile
from pathlib import Path
from typing import Optional, Tuple

from .. import backup, steam
from .base import Action, AlternativeRequired
from .context import Resource
from ..utils import require

LOG = logging.getLogger('constellation')


@dataclass(frozen=True)
class BackupFiles(Action):
    """Back up the explicitly selected paths, not their surrounding directories.

    >>> from tempfile import TemporaryDirectory
    >>> from .context import ExecutionContext
    >>> with TemporaryDirectory() as directory:
    ...     root = Path(directory)
    ...     game = root/'game'
    ...     game.mkdir()
    ...     source = game/'client.dll'
    ...     _ = source.write_bytes(b'client')
    ...     _ = (game/'unrelated.dll').write_bytes(b'unrelated')
    ...     action = BackupFiles((source,), root/'backups')
    ...     context = ExecutionContext(game, root/'prefix', {})
    ...     action.check(context)
    ...     action.execute(context)
    ...     with zipfile.ZipFile(next((root/'backups').glob('*.zip'))) as archive:
    ...         print(sorted(archive.namelist()))
    ...         print(archive.read('game/client.dll'))
    ['backup-manifest.json', 'game/client.dll']
    b'client'
    """

    needs = (Resource.LOCAL_FILES,)

    paths: Tuple[Path, ...]
    backup_dir: Optional[Path] = None

    @property
    def description(self):
        return f'Back up {len(self.paths)} selected file(s)'

    def preview(self):
        yield self.description
        for path in self.paths:
            yield str(path)

    def check(self, context):
        for path in self.paths:
            require(
                path.is_file()
                and not path.is_symlink()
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
        return f'Configure offline Steam launch options: {self.path}'

    def preview(self):
        yield self.description
        if self.updated != self.snapshot[0]:
            yield 'Back up previous options before replacement'
        yield f'Proposed: {self.options}'

    def check(self, context):
        try:
            require(not steam.steam_running(), 'Steam started after the preview')
            require(steam.steam_config_snapshot(self.path) == self.snapshot,
                    'Steam config changed after the preview')
        except (OSError, ValueError) as exc:
            raise AlternativeRequired(str(exc)) from exc

    def execute(self, context):
        if self.updated != self.snapshot[0]:
            try:
                destination = backup.backup_configuration(
                    steam.launch_options_backup_data(self.path, self.previous, self.options),
                    'steam-launch-options.json',
                    'steam-launch-options'
                )
            except (OSError, ValueError, zipfile.BadZipFile) as exc:
                # The Steam configuration has not been mutated.
                raise AlternativeRequired(f'Steam options backup failed: {exc}') from exc
            LOG.info(
                "\n"
                "Previous Steam launch options backed up to:\n"
                "  %s\n"
                "  Keep this private; launch arguments may contain sensitive values.\n",
                destination
            )
        # Revalidate after backup, before entering the mutation operation.
        self.check(context)
        steam.apply_launch_options(self.path, self.snapshot, self.updated)
        LOG.info('\nSteam launch options configured for account %s.\n',
                 self.path.parent.parent.name)


@dataclass(frozen=True)
class PrintManualLaunchOptions(Action):
    """Expose the complete manual command without changing Steam.

    >>> list(PrintManualLaunchOptions('launcher %command%').preview())
    ['Print manual Steam launch options', 'launcher %command%']
    """

    implicit = True

    options: str = field(repr=False)

    @property
    def description(self):
        return 'Print manual Steam launch options'

    def preview(self):
        yield self.description
        yield self.options

    def execute(self, context):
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
            '=' * 64, self.options, '=' * 64
        )
