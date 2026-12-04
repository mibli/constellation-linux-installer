"""Read-only verification actions used between installation mutations."""

from dataclasses import dataclass
from pathlib import Path

from .base import Action
from .managed import ManagedAction
from ..payload import staged_payload_matches, verify_payload
from ..terminal import requirement_summary
from ..utils import require


@dataclass(frozen=True)
class VerifyStagedPayload(ManagedAction):
    name: str
    files: tuple
    inspect_requirements: bool = False

    @property
    def description(self):
        return f'Verify staged payload of {self.name}'

    def execute(self, context):
        rows = context.rpc.list_mods(self.game, self.profile)
        matches = [
            row for row in rows
            if row.get('kind') == 'mod' and row['name'] == self.name
        ]
        require(len(matches) == 1 and matches[0].get('path'),
                'Amethyst did not report a unique expected installed mod')
        require(
            staged_payload_matches(self.files, Path(matches[0]['path'])),
            'Staged mod does not match expected Data-relative layout; inspect before deployment'
        )
        if self.inspect_requirements:
            requirement_summary(context.rpc.call('mods.requirements.get', {
                **self.scope, 'mods': [self.name]
            }))


@dataclass(frozen=True)
class VerifyPluginInventory(ManagedAction):
    """Request plugin inventory for the intended profile.

    >>> from unittest.mock import Mock
    >>> from types import SimpleNamespace
    >>> rpc = Mock()
    >>> VerifyPluginInventory('1716740', 'current').execute(SimpleNamespace(rpc=rpc))
    >>> rpc.list_plugins.assert_called_once_with({'game': '1716740', 'profile': 'current'})
    """

    @property
    def description(self):
        return 'Inspect plugin inventory before activation'

    def execute(self, context):
        context.rpc.list_plugins(self.scope)


@dataclass(frozen=True)
class VerifyDeployment(Action):
    game: Path
    files: tuple
    dependencies: tuple

    @property
    def description(self):
        return 'Verify deployed client and dependencies'

    def execute(self, context):
        missing = verify_payload(self.files, self.game)
        require(not missing, 'Deployment hash mismatch/missing: ' + ', '.join(missing))
        for rel in self.dependencies:
            require(
                (self.game/rel).is_file(),
                f'Dependency missing after target deployment: {rel}; enable in target profile and redeploy'
            )
        require(not (self.game/'Data/SFSE/Plugins/ConstellationPlugin.dll').exists(),
                'Legacy client appeared after deployment')


@dataclass(frozen=True)
class VerifyClientRemoved(Action):
    """Report a client that remains deployed after removal.

    >>> from tempfile import TemporaryDirectory
    >>> from types import SimpleNamespace
    >>> from ..payload import CLIENT
    >>> with TemporaryDirectory() as directory:
    ...     game = Path(directory)
    ...     context = SimpleNamespace(game=game)
    ...     VerifyClientRemoved().execute(context)
    ...     path = game/CLIENT
    ...     path.parent.mkdir(parents=True)
    ...     path.touch()
    ...     VerifyClientRemoved().execute(context)
    Traceback (most recent call last):
        ...
    ValueError: Client still exists in game directory after managed removal; inspect Amethyst before retrying
    """

    @property
    def description(self):
        return 'Verify managed client removal'

    def execute(self, context):
        from ..payload import CLIENT

        require(not (context.game/CLIENT).exists(),
                'Client still exists in game directory after managed removal; inspect Amethyst before retrying')
