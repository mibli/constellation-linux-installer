"""Terminal output, confirmations and private diagnostic logs."""

import datetime
import json
import logging
import os
import re
import sys
from pathlib import Path

from .utils import confirm, require


LOG = logging.getLogger('constellation')
LOG.setLevel(logging.DEBUG)
LOG.propagate = False
console = logging.StreamHandler(sys.stdout)
console.setLevel(logging.INFO)
console.setFormatter(logging.Formatter('%(message)s'))
LOG.addHandler(console)
LOG_PATH = None


class HomeRedactingFormatter(logging.Formatter):
    """Redact home paths from the fully formatted file record, including tracebacks.

    Leave the record itself untouched so terminal paths remain copyable.
    """

    def __init__(self):
        super().__init__('%(levelname)s: %(message)s')
        home = Path.home()
        paths = {str(home), str(home.resolve())}
        # Also cover paths escaped by JSON serialization in RPC diagnostics.
        paths |= {json.dumps(path, ensure_ascii=ascii_only)[1:-1]
                  for path in paths for ascii_only in (True, False)}
        paths = sorted((path for path in paths if path.startswith('/') and path != '/'),
                       key=len, reverse=True)
        self.pattern = re.compile('|'.join(re.escape(path)
                                  for path in paths)) if paths else None

    def format(self, record):
        rendered = super().format(record)
        return self.pattern.sub('~', rendered) if self.pattern else rendered


def setup_log(a, version, script_path):
    global LOG_PATH
    path = a.log
    if path is None:
        path = Path(os.environ.get('XDG_STATE_HOME', str(Path.home()/'.local/state'))) / \
            'constellation-installer' / \
            ('install-'+datetime.datetime.now().strftime('%Y%m%d-%H%M%S-%f')+'.log')
    path = path.expanduser().absolute()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    handler = logging.FileHandler(path, encoding='utf-8')
    handler.setLevel(logging.DEBUG)
    handler.setFormatter(HomeRedactingFormatter())
    LOG.addHandler(handler)
    LOG_PATH = path
    LOG.debug('Installer revision: v%s', version)
    LOG.debug('Installer script: %s', Path(script_path).resolve())


def finish_log():
    if LOG_PATH is not None:
        logging.shutdown()
        print(
            f"Installer log: {LOG_PATH}\n"
            "Home directory redacted in log; other local paths may remain. Review before sharing.")


def preview_group(title, paths):
    groups = {}
    for path in sorted(set(paths)):
        groups.setdefault(path.parent, []).append(path.name)
    if not groups:
        return
    LOG.info('\n%s:', title)
    for parent, names in groups.items():
        for name in names:
            LOG.info('  * %s', parent/name)
        if parent != list(groups)[-1]:
            LOG.info('')


def preview_plan(plan):
    LOG.info('\nPlanned actions (in execution order):')
    for line in plan.preview():
        LOG.info('%s', line)
    if not plan:
        LOG.info('  No actions required.')


def requirement_summary(report):
    LOG.debug('Amethyst requirement report: %s',
              json.dumps(report, ensure_ascii=False))
    counts = report.get('counts', {})
    missing = counts.get('missing', 0)
    LOG.info('  Amethyst requirements: %s (cached metadata)',
             f'{missing} missing' if missing else 'none reported missing')


def confirm_overridable(arg, prompt, destructive=False, default=False):
    required_flags = ("yes", "destructive") if destructive else ("yes",)
    if all((getattr(arg, flag) for flag in required_flags)):
        return True
    require(
        sys.stdin.isatty(),
        "Interactive confirmation required; use " + ", ".join(("--" + flag for flag in required_flags)) + " explicitly"
    )
    return confirm(prompt, default)


def authorize_plan(args, plan, prompt, destructive=False):
    """Preview once, optionally omit application backups, then authorize."""
    from .actions import ActionPlan, BackupFiles

    preview_plan(plan)
    if args.dry_run:
        LOG.info('Preview only; no installation changes made.')
        return None
    if args.backup is None and not args.yes and any(
        isinstance(action, BackupFiles) for action in plan
    ):
        if not confirm('Back up the listed files?', default=True):
            plan = ActionPlan(
                action for action in plan if not isinstance(action, BackupFiles)
            )
            preview_plan(plan)
    if not confirm_overridable(args, prompt, destructive=destructive):
        LOG.info('Cancelled. No installation changes made.')
        return None
    return plan
