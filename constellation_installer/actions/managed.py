"""Individual Amethyst workflow actions.

The caller supplies an open RPC connection and the validated staging path.
The workflow owns profile selection, ownership policy and plan authorization.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .base import Action, ActionNotRequired
from ..payload import make_archive
from ..utils import require


@dataclass(frozen=True)
class ManagedAction(Action):
    game: str
    profile: str

    @property
    def scope(self):
        return {'game': self.game, 'profile': self.profile}

    def check(self, context):
        require(context.rpc is not None and context.staging is not None,
                'Managed action requires an open RPC session and staging path')


@dataclass(frozen=True)
class SetModEnabled(ManagedAction):
    """Skip an already satisfied activation state.

    >>> from unittest.mock import Mock
    >>> from types import SimpleNamespace
    >>> rpc = Mock()
    >>> rpc.list_mods.return_value = [{'kind': 'mod', 'name': 'client', 'enabled': True}]
    >>> action = SetModEnabled('1716740', 'current', 'client', True)
    >>> action.check(SimpleNamespace(rpc=rpc, staging=Path('/staging')))
    Traceback (most recent call last):
        ...
    constellation_installer.actions.base.ActionNotRequired: Mod already has the desired activation state
    >>> rpc.set_mods_enabled.assert_not_called()
    """

    name: str
    enabled: bool

    @property
    def description(self):
        state = 'Enable' if self.enabled else 'Disable'
        return f'{state} mod {self.name} in profile {self.profile}'

    def check(self, context):
        super().check(context)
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
    """Send an explicit plugin activation state to the selected profile.

    >>> from unittest.mock import Mock
    >>> from types import SimpleNamespace
    >>> rpc = Mock()
    >>> action = SetPluginEnabled('1716740', 'current', 'ConstellationMP.esm', False)
    >>> action.execute(SimpleNamespace(rpc=rpc))
    >>> rpc.set_plugins_enabled.assert_called_once_with(
    ...     {'game': '1716740', 'profile': 'current'},
    ...     [{'name': 'ConstellationMP.esm', 'enabled': False}]
    ... )
    """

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
    """Restore the named deployment, not an implicitly selected profile.

    >>> from unittest.mock import Mock
    >>> from types import SimpleNamespace
    >>> rpc = Mock()
    >>> RestoreDeployment('1716740', 'previous').execute(SimpleNamespace(rpc=rpc))
    >>> rpc.restore.assert_called_once_with({'game': '1716740', 'profile': 'previous'})
    """

    @property
    def description(self):
        return f'Restore deployment of profile {self.profile}'

    def execute(self, context):
        context.rpc.restore(self.scope)


@dataclass(frozen=True)
class DeployProfile(ManagedAction):
    """Deploy the specified profile using physical root-folder support.

    >>> from unittest.mock import Mock
    >>> from types import SimpleNamespace
    >>> rpc = Mock()
    >>> DeployProfile('1716740', 'current').execute(SimpleNamespace(rpc=rpc))
    >>> rpc.deploy.assert_called_once_with(
    ...     {'game': '1716740', 'profile': 'current'},
    ...     {'backup': False, 'root_folder_enabled': True}
    ... )
    """

    @property
    def description(self):
        return f'Deploy profile {self.profile}'

    def execute(self, context):
        context.rpc.deploy(
            self.scope, {'backup': False, 'root_folder_enabled': True}
        )


@dataclass(frozen=True)
class ImportMod(ManagedAction):
    """Import an archive using the explicit replacement policy.

    >>> from unittest.mock import Mock, patch
    >>> from types import SimpleNamespace
    >>> rpc = Mock()
    >>> action = ImportMod('1716740', 'current', 'client', (('source', 'path', 'digest'),))
    >>> with patch(__name__ + '.make_archive', return_value=Path('/cache/client.zip')):
    ...     action.execute(SimpleNamespace(rpc=rpc))
    >>> rpc.job.assert_called_once_with('downloads.install.start', {
    ...     'game': '1716740', 'profile': 'current', 'archive_path': '/cache/client.zip',
    ...     'name': 'client', 'if_exists': 'fail', 'installer_policy': 'reject',
    ...     'interactive': False
    ... })
    """

    name: str
    files: tuple
    replace: bool = False

    @property
    def description(self):
        operation = 'Replace' if self.replace else 'Import'
        return f'{operation} mod {self.name} in profile {self.profile}'

    def check(self, context):
        super().check(context)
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
    """Remove only the named mod and check its disappearance from inventory.

    >>> from unittest.mock import Mock
    >>> from types import SimpleNamespace
    >>> rpc = Mock()
    >>> rpc.list_mods.return_value = []
    >>> RemoveMod('1716740', 'current', 'client').execute(SimpleNamespace(rpc=rpc))
    >>> rpc.job.assert_called_once_with('mods.remove.start', {
    ...     'game': '1716740', 'profile': 'current', 'mods': ['client'], 'confirm': True
    ... })
    """

    name: str
    path: Optional[Path] = None

    @property
    def description(self):
        return f'Remove mod {self.name} from profile {self.profile}'

    def preview(self):
        yield self.description
        if self.path is not None:
            yield str(self.path)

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
