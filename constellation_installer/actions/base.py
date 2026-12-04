"""Action contract and sequential execution for installer workflows.

Planning and whole-plan authorization belong to the caller. Actions must
not mutate installation state during prerequisite checks.
"""

from abc import ABC, abstractmethod
from contextlib import ExitStack
from dataclasses import dataclass
from typing import Tuple
import logging

from ..exceptions import InstallerError

LOG = logging.getLogger('constellation')


class PrerequisiteNotMet(InstallerError):
    """The action cannot safely proceed."""


class ConfirmationRequired(InstallerError):
    """An action needs authorization before making any changes."""


class ActionNotRequired(InstallerError):
    """The desired state already exists; skip before mutation."""


class AlternativeRequired(InstallerError):
    """Explicitly permit a pre-authorized fallback; never implies rollback."""


class Action(ABC):
    """An inspectable operation with a separate, non-mutating check phase."""

    needs = ()

    @property
    @abstractmethod
    def description(self):
        """Describe the intended operation without executing it."""

    def preview(self):
        """Describe this operation without inspecting or changing state."""
        return (self.description,)

    def check(self, context, *, confirmed=False):
        """Validate current prerequisites, raising before any mutation.

        Confirmation only authorizes the operation; safety checks must
        still be performed when confirmed is True.
        """

    @abstractmethod
    def execute(self, context):
        """Perform the operation and verify its relevant postconditions."""


@dataclass(frozen=True)
class ActionPlan:
    """An ordered, inspectable snapshot of intended operations."""

    actions: Tuple[Action, ...]

    def __post_init__(self):
        object.__setattr__(self, 'actions', tuple(self.actions))
        if not all(isinstance(action, Action) for action in self.actions):
            raise TypeError('An action plan may contain only actions')

    def __iter__(self):
        return iter(self.actions)

    def __len__(self):
        return len(self.actions)

    def preview(self):
        for number, action in enumerate(self.actions, 1):
            lines = iter(action.preview())
            yield f'{number}. {next(lines)}'
            for line in lines:
                yield f'   {line}'


@dataclass(frozen=True, init=False)
class AlternativeAction(Action):
    """Try ordered, authorized action subsets using the same executor.

    Only AlternativeRequired permits fallback. Completed side effects are
    retained; cancellation and all other exceptions stop execution.
    """

    alternatives: tuple

    def __init__(self, *alternatives):
        branches = tuple(ActionPlan(branch) for branch in alternatives)
        if not branches or any(not branch for branch in branches):
            raise ValueError('Expected nonempty alternative action subsets')
        object.__setattr__(self, 'alternatives', branches)

    @property
    def description(self):
        return 'Execute first viable authorized alternative'

    def preview(self):
        yield self.description
        for number, branch in enumerate(self.alternatives, 1):
            yield f'Alternative {number}:'
            for line in branch.preview():
                yield f'  {line}'

    def execute(self, context):
        return self.execute_alternatives(context)

    def execute_alternatives(self, context, confirm_action=None):
        for branch in self.alternatives:
            try:
                return plan_execute(branch, context, confirm_action)
            except AlternativeRequired as exc:
                LOG.warning('Alternative unavailable: %s', exc)
        raise PrerequisiteNotMet('No viable authorized alternative')


def plan_execute(plan, context, confirm_action=None):
    """Execute an already previewed and authorized plan in order.

    confirm_action receives the action and its ConfirmationRequired
    exception. Return False if authorization is declined. Other exceptions
    propagate; never automatically retry an execution that may have mutated
    state. Previously completed actions are not rolled back.
    """
    with ExitStack() as resources:
        held = ()
        for action in plan:
            required = tuple(action.needs)
            if required != held:
                resources.close()
                held = ()
                for resource in required:
                    context.before_acquire(resource)
                    resources.enter_context(context.resource(resource))
                held = required

            try:
                try:
                    action.check(context)
                except ConfirmationRequired as exc:
                    # Do not keep filesystem locks across an interactive prompt.
                    resources.close()
                    held = ()
                    if confirm_action is None or not confirm_action(action, exc):
                        LOG.info(
                            "Action declined: %s\n"
                            "Remaining actions will not be executed.",
                            action.description)
                        return False
                    for resource in required:
                        context.before_acquire(resource)
                        resources.enter_context(context.resource(resource))
                    held = required
                    action.check(context, confirmed=True)
            except ActionNotRequired as exc:
                LOG.debug('Skipping %s: %s', action.description, exc)
                continue

            LOG.info('%s', action.description)
            if isinstance(action, AlternativeAction):
                if not action.execute_alternatives(context, confirm_action):
                    return False
            else:
                action.execute(context)

    return True
