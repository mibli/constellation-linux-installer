"""Individual Amethyst workflow actions.

The caller supplies an open RPC connection and the validated staging path.
The workflow owns profile selection, ownership policy and plan authorization.
"""

from dataclasses import dataclass
from pathlib import Path

from .base import Action, ActionNotRequired
from ..amethyst import probe_lock
from ..safety import closed_processes
from ..payload import make_archive
from ..utils import require


@dataclass(frozen=True)
class ManagedAction(Action):
    game: str
    profile: str

    @property
    def scope(self):
        return {'game': self.game, 'profile': self.profile}

    def check(self, context, *, confirmed=False):
        require(context.rpc is not None and context.staging is not None,
                'Managed action requires an open RPC session and staging path')
        closed_processes()
        probe_lock(context.staging)
        require(
            not context.rpc.call('jobs.list', {'active_only': True})['jobs'],
            'RPC jobs already active'
        )
        require(
            not context.rpc.call('launch.active.list', {'game': self.game})['launches'],
            'Amethyst managed game launch active'
        )


@dataclass(frozen=True)
class SetModEnabled(ManagedAction):
    name: str
    enabled: bool

    @property
    def description(self):
        state = 'Enable' if self.enabled else 'Disable'
        return f'{state} mod {self.name} in profile {self.profile}'

    def check(self, context, *, confirmed=False):
        super().check(context, confirmed=confirmed)
        matches = [
            row for row in context.rpc.list_mods(self.game, self.profile)
            if row.get('kind') == 'mod' and row['name'] == self.name
        ]
        require(len(matches) == 1, f'Mod missing or ambiguous: {self.name}')
        enabled = matches[0].get('enabled')
        require(isinstance(enabled, bool), f'Unknown mod activation state: {self.name}')
        if enabled == self.enabled:
            raise ActionNotRequired('Mod already has the desired activation state')

    def execute(self, context):
        context.rpc.set_mods_enabled(
            self.scope, [{'name': self.name, 'enabled': self.enabled}]
        )


@dataclass(frozen=True)
class SetPluginEnabled(ManagedAction):
    name: str
    enabled: bool

    @property
    def description(self):
        state = 'Enable' if self.enabled else 'Disable'
        return f'{state} plugin {self.name} in profile {self.profile}'

    def execute(self, context):
        context.rpc.set_plugins_enabled(
            self.scope, [{'name': self.name, 'enabled': self.enabled}]
        )


@dataclass(frozen=True)
class RestoreDeployment(ManagedAction):
    @property
    def description(self):
        return f'Restore deployment of profile {self.profile}'

    def check(self, context, *, confirmed=False):
        super().check(context, confirmed=confirmed)
        game = context.rpc.get_game(self.game)
        require(
            game.get('deploy_active')
            and game.get('last_deployed_profile') == self.profile,
            'Deployment changed before restore; rerun checks'
        )

    def execute(self, context):
        context.rpc.restore(self.scope)


@dataclass(frozen=True)
class DeployProfile(ManagedAction):
    @property
    def description(self):
        return f'Deploy profile {self.profile}'

    def execute(self, context):
        context.rpc.deploy(
            self.scope, {'backup': False, 'root_folder_enabled': True}
        )


@dataclass(frozen=True)
class ImportMod(ManagedAction):
    name: str
    files: tuple
    replace: bool = False

    @property
    def description(self):
        operation = 'Replace' if self.replace else 'Import'
        return f'{operation} mod {self.name} in profile {self.profile}'

    def check(self, context, *, confirmed=False):
        super().check(context, confirmed=confirmed)
        require(bool(self.files), 'Client payload is empty')

    def execute(self, context):
        archive = make_archive(self.files)
        context.rpc.job('downloads.install.start', {
            **self.scope,
            'archive_path': str(archive),
            'name': self.name,
            'if_exists': 'replace' if self.replace else 'fail',
            'installer_policy': 'reject',
            'interactive': False
        })


@dataclass(frozen=True)
class RemoveMod(ManagedAction):
    name: str

    @property
    def description(self):
        return f'Remove mod {self.name} from profile {self.profile}'

    def execute(self, context):
        context.rpc.job('mods.remove.start', {
            **self.scope, 'mods': [self.name], 'confirm': True
        })
        remaining = context.rpc.list_mods(self.game, self.profile)
        require(
            not any(
                row.get('kind') == 'mod' and row['name'] == self.name
                for row in remaining
            ),
            'Amethyst still lists the removed mod; inspect its job history'
        )
