"""Read-only verification actions used between installation mutations."""

from dataclasses import dataclass
from pathlib import Path

from .base import Action, ActionPlan
from .context import Resource
from .managed import ManagedAction
from ..payload import staged_payload_matches, verify_payload
from ..terminal import requirement_summary
from ..utils import require


@dataclass(frozen=True)
class VerifyDeploymentState(ManagedAction):
    active: bool
    deployed_profile: object

    @property
    def description(self):
        return 'Verify deployment state has not changed'

    def execute(self, context):
        game = context.rpc.get_game(self.game)
        require(
            (game.get('deploy_active'), game.get('last_deployed_profile'))
            == (self.active, self.deployed_profile),
            'Deployment changed after preflight; rerun checks'
        )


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
class VerifyLocalPlan(Action):
    archive: Path
    files: tuple
    update: bool
    with_ncrypt: bool
    launcher: Path
    actions: ActionPlan

    needs = (Resource.LOCAL_FILES,)

    @property
    def description(self):
        return 'Verify authorized local installation plan'

    def execute(self, context):
        # Local import avoids a dependency cycle with shared planning.
        from ..common import common_plan

        launcher, actions = common_plan(
            self.archive, context.game, context.prefix, self.files,
            self.update, self.with_ncrypt
        )
        require(
            launcher == self.launcher and ActionPlan(actions) == self.actions,
            'Local installation plan changed during deployment; rerun preview'
        )


@dataclass(frozen=True)
class VerifyClientRemoved(Action):
    @property
    def description(self):
        return 'Verify managed client removal'

    def execute(self, context):
        from ..payload import CLIENT

        require(not (context.game/CLIENT).exists(),
                'Client still exists in game directory after managed removal; inspect Amethyst before retrying')


@dataclass(frozen=True)
class VerifyRemovalPlan(Action):
    removal: object
    approved: object

    @property
    def description(self):
        return 'Verify authorized Amethyst removal plan'

    def preview(self):
        yield self.description
        yield f'Mod: {self.approved.name}'
        yield f'Path: {self.approved.path}'

    def execute(self, context):
        require(self.removal.plan() == self.approved,
                'Amethyst state changed since preview; rerun uninstall')
