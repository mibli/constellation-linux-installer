"""Executor scenarios exercising resource lifetimes and exception boundaries."""
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from constellation_installer.actions import (
    Action, ActionNotRequired, ActionPlan, AlternativeAction, AlternativeRequired,
    PrerequisiteNotMet, plan_execute
)


class RecordingContext:
    def __init__(self):
        self.events = []

    def before_acquire(self, resource):
        pass

    @contextmanager
    def resource(self, resource):
        self.events.append(('acquire', resource))
        try:
            yield
        finally:
            self.events.append(('release', resource))


@dataclass(frozen=True)
class Record(Action):
    name: str
    needs: tuple = ()
    check_error: Exception = None
    execution_error: Exception = None

    @property
    def description(self):
        return self.name

    def check(self, context):
        if self.check_error:
            raise self.check_error

    def execute(self, context):
        context.events.append(self.name)
        if self.execution_error:
            raise self.execution_error


class ExecutionTests(unittest.TestCase):
    def test_contiguous_resources(self):
        """Consecutive local operations share a lock, released before an RPC operation."""
        context = RecordingContext()
        plan = ActionPlan([Record('copy', ('local',)), Record('remove', ('local',)), Record('rpc')])
        self.assertTrue(plan_execute(plan, context))
        self.assertEqual(context.events, [
            ('acquire', 'local'), 'copy', 'remove', ('release', 'local'), 'rpc'
        ])

    def test_skip(self):
        """An already satisfied prerequisite skips mutation without stopping later actions."""
        context = RecordingContext()
        plan = ActionPlan([Record('skip', check_error=ActionNotRequired('already done')), Record('next')])
        plan_execute(plan, context)
        self.assertEqual(context.events, ['next'])

    def test_fallback(self):
        """A declared alternative releases its resources before the fallback executes."""
        context = RecordingContext()
        plan = ActionPlan([AlternativeAction(
            (Record('automatic', ('local',), AlternativeRequired('unavailable')),),
            (Record('manual'),)
        )])
        plan_execute(plan, context)
        self.assertEqual(context.events, [('acquire', 'local'), ('release', 'local'), 'manual'])

    def test_unexpected_failure(self):
        """An unexpected mutation failure releases resources and stops without fallback."""
        context = RecordingContext()
        plan = ActionPlan([
            AlternativeAction(
                (Record('automatic', ('local',), execution_error=OSError('failure')),),
                (Record('manual'),)
            ),
            Record('next')
        ])
        with self.assertRaisesRegex(OSError, 'failure'):
            plan_execute(plan, context)
        self.assertEqual(context.events, [('acquire', 'local'), 'automatic', ('release', 'local')])

    def test_no_viable_alternative(self):
        """Exhausted alternatives report failure rather than pretending execution succeeded."""
        context = RecordingContext()
        plan = ActionPlan([AlternativeAction(
            (Record('first', check_error=AlternativeRequired('unavailable')),),
            (Record('second', check_error=AlternativeRequired('unavailable')),)
        )])
        with self.assertRaises(PrerequisiteNotMet):
            plan_execute(plan, context)
        self.assertEqual(context.events, [])
