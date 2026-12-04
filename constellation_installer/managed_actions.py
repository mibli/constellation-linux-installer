"""Individual Amethyst workflow actions.

The caller supplies an open RPC connection and the validated staging path.
The workflow owns profile selection, ownership policy and plan authorization.
"""

from dataclasses import dataclass
from pathlib import Path

from .actions import Action
from .amethyst import Amethyst, probe_lock
from .safety import closed_processes
from .utils import require


@dataclass(frozen=True)
class ManagedContext:
    rpc: Amethyst
    staging: Path


@dataclass(frozen=True)
class ManagedAction(Action):
    game: str
    profile: str

    @property
    def scope(self):
        return {'game': self.game, 'profile': self.profile}

    def check(self, context, *, confirmed=False):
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
