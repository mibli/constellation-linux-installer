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


class ActionNotRequired(InstallerError):
    """The desired state already exists; skip before mutation."""


class AlternativeRequired(InstallerError):
    """Explicitly permit a pre-authorized fallback; never implies rollback."""


class Action(ABC):
    """An inspectable operation with a separate, non-mutating check phase."""

    needs = ()
    implicit = False  # Executed normally, omitted from the user-facing plan.

    @property
    @abstractmethod
    def description(self):
        """Describe the intended operation without executing it."""

    def preview(self):
        """Describe this operation without inspecting or changing state."""
        return (self.description,)

    def check(self, context):
        """Validate prerequisites before mutation."""

    @abstractmethod
    def execute(self, context):
        """Perform the operation and verify its relevant postconditions."""


@dataclass(frozen=True)
class ActionPlan:
    """An ordered, inspectable snapshot of intended operations.

    Plans compare by their ordered actions, not their rendered descriptions.

    >>> from .configuration import PrintManualLaunchOptions
    >>> action = PrintManualLaunchOptions('%command%')
    >>> ActionPlan([action]) == ActionPlan((action,))
    True
    >>> from .managed import DeployProfile
    >>> list(ActionPlan([action, DeployProfile('1716740', 'current')]).preview())
    ['1. Deploy profile current']
    >>> list(ActionPlan([action])) == [action]
    True
    >>> ActionPlan(['not an action'])
    Traceback (most recent call last):
        ...
    TypeError: An action plan may contain only actions
    """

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
        visible = (action for action in self.actions if not action.implicit)
        for number, action in enumerate(visible, 1):
            lines = iter(action.preview())
            yield f'{number}. {next(lines)}'
            for line in lines:
                yield f'   {line}'


@dataclass(frozen=True, init=False)
class AlternativeAction(Action):
    """Try ordered, authorized action subsets using the same executor.

    Only AlternativeRequired permits fallback. Completed side effects are
    retained; all other exceptions stop execution.

    >>> from .configuration import PrintManualLaunchOptions
    >>> action = PrintManualLaunchOptions('%command%')
    >>> AlternativeAction((action,)).alternatives == (ActionPlan([action]),)
    True
    >>> AlternativeAction(())
    Traceback (most recent call last):
        ...
    ValueError: Expected nonempty alternative action subsets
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
            lines = tuple(branch.preview())
            if not lines:
                continue
            yield f'Alternative {number}:'
            for line in lines:
                yield f'  {line}'

    def execute(self, context):
        # The outer executor holds no resources for this composite action.
        for branch in self.alternatives:
            try:
                return plan_execute(branch, context)
            except AlternativeRequired as exc:
                LOG.warning('Alternative unavailable: %s', exc)
        raise PrerequisiteNotMet('No viable authorized alternative')


def plan_execute(plan, context):
    """Execute an authorized plan; release resources on success or failure."""
    with ExitStack() as resources:
        held = ()
        for action in plan:
            required = tuple(action.needs)
            if required != held:
                resources.close()
                for resource in required:
                    context.before_acquire(resource)
                    resources.enter_context(context.resource(resource))
                held = required
            try:
                action.check(context)
            except ActionNotRequired as exc:
                LOG.debug('Skipping %s: %s', action.description, exc)
                continue
            LOG.info('%s', action.description)
            action.execute(context)
    return True
