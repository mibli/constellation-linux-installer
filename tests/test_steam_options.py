"""Offline Steam launch options fixtures. No live Steam configuration is used."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
import zipfile

from constellation_installer import steam
from constellation_installer.actions import (
    ActionPlan, PrintManualLaunchOptions, SetSteamLaunchOptions, plan_execute
)
from constellation_installer.common import launch_options, inspect_steam
from constellation_installer.terminal import LOG
from constellation_installer.actions import configuration


def fixture(value='"old \\"quoted\\" \\\\path"'):
    field = '' if value is None else '  "LaunchOptions"  '+value+'\r\n'
    return ('\ufeff"UserLocalConfigStore"\r\n{\r\n"Software" { "Valve" { "Steam" { "apps" {\r\n'
            ' "1716740"\r\n {\r\n'+field+'  "Other" "keep" // retain comment\r\n }\r\n'
            ' "123" { "LaunchOptions" "unrelated" }\r\n } } } }\r\n}\r\n').encode('utf-8')


class SteamOptionsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.config = self.root/'userdata/12345/config/localconfig.vdf'
        self.config.parent.mkdir(parents=True)
        self.config.write_bytes(fixture())
        self.config.chmod(0o640)
        self.args = SimpleNamespace(steam_root=self.root, manual_steam=False, with_ncrypt=False)
        login = self.root/'config/loginusers.vdf'
        login.parent.mkdir()
        login.write_text('"users" { "76561197960278073" { "MostRecent" "1" } }')
        self.launcher = self.root/'Constellation Launcher.exe'
        self.opts = launch_options(self.launcher)
        env = mock.patch.dict('os.environ', {'XDG_STATE_HOME':str(self.root/'state')})
        env.start(); self.addCleanup(env.stop)
        run = mock.patch.object(steam, 'steam_running', return_value=False)
        self.running = run.start(); self.addCleanup(run.stop)

    def execute(self, observation):
        manual = PrintManualLaunchOptions(self.opts)
        action = manual
        if observation is not None:
            action = SetSteamLaunchOptions(
                observation.path, observation.snapshot, observation.previous,
                observation.updated, observation.options
            )
        plan_execute(ActionPlan([action]), None)

    def backups(self):
        return list(self.root.glob('state/constellation-installer/backups/*.zip'))

    def test_exact_value_replacement(self):
        raw = fixture()
        old, new = steam.steam_vdf_launch_options(raw, self.opts)
        self.assertEqual(old, 'old "quoted" \\path')
        self.assertEqual(new, raw.replace(b'"old \\"quoted\\" \\\\path"', ('"'+self.opts.replace('\\','\\\\').replace('"','\\"')+'"').encode()))
        self.assertEqual(steam.steam_vdf_launch_options(new, self.opts), (self.opts, new))

    def test_missing_and_empty_distinguished(self):
        for value, expected in [(None, None), ('""', '')]:
            raw = fixture(value)
            old, new = steam.steam_vdf_launch_options(raw, self.opts)
            self.assertEqual(old, expected)
            self.assertEqual(steam.steam_vdf_launch_options(new, self.opts), (self.opts, new))

    def test_duplicate_and_unsupported_rejected(self):
        for raw in [fixture().replace(b'"Other"', b'"launchoptions"'), fixture()+b'unquoted', fixture().replace(b'1716740', b'1716741')]:
            with self.assertRaises(ValueError):
                steam.steam_vdf_launch_options(raw, self.opts)

    def test_optional_and_running(self):
        self.args.manual_steam = True
        self.assertIsNone(inspect_steam(self.args, self.launcher))
        self.args.manual_steam = False
        self.running.return_value = True
        self.assertIsNone(inspect_steam(self.args, self.launcher))
        with self.assertLogs(LOG, 'INFO') as logs:
            self.execute(None)
        self.assertIn('\nACTION REQUIRED', '\n'.join(logs.output))
        self.assertEqual(self.config.read_bytes(), fixture())
        self.assertEqual(self.backups(), [])

    def test_single_login_without_most_recent(self):
        """A sole known login needs no MostRecent marker to identify its userdata."""
        login = self.root/'config/loginusers.vdf'
        login.write_text('"users" { "76561197960278073" { } }')
        self.assertEqual(steam.steam_config_path(self.root), self.config)

    def test_multiple_logins_without_most_recent(self):
        """Multiple known logins without an active marker remain ambiguous."""
        login = self.root/'config/loginusers.vdf'
        login.write_text(
            '"users" { "76561197960278073" { } "76561197960311406" { } }'
        )
        self.assertIsNone(inspect_steam(self.args, self.launcher))

    def test_current_account(self):
        """Other userdata directories do not override the most recent login."""
        other = self.root/'userdata/45678/config/localconfig.vdf'
        other.parent.mkdir(parents=True)
        other.write_bytes(fixture())
        self.assertEqual(inspect_steam(self.args, self.launcher).path, self.config)
        (self.root/'config/loginusers.vdf').write_text(
            '"users" { "76561197960278073" { "MostRecent" "1" } '
            '"76561197960311406" { "MostRecent" "1" } }'
        )
        self.assertIsNone(inspect_steam(self.args, self.launcher))

    def test_backup_apply_and_repeat(self):
        """The first edit backs up the old value; repeating it does not create another backup."""
        plan = inspect_steam(self.args, self.launcher)
        self.assertEqual(self.backups(), [])
        self.execute(plan)
        [backup] = self.backups()
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o640)
        with zipfile.ZipFile(backup) as z:
            data = json.loads(z.read('steam-launch-options.json'))
        self.assertEqual(data['original'], {'present':True, 'value':'old "quoted" \\path'})
        self.assertEqual(data['replacement'], self.opts)
        self.assertEqual(steam.steam_vdf_launch_options(self.config.read_bytes(), self.opts)[0], self.opts)
        self.execute(inspect_steam(self.args, self.launcher))
        self.assertEqual(self.backups(), [backup])

    def test_change_after_preview(self):
        """A changed configuration falls back without overwriting the user's edit."""
        plan = inspect_steam(self.args, self.launcher)
        self.config.write_bytes(fixture('"different"'))
        with self.assertLogs(LOG, 'INFO') as logs:
            self.execute(plan)
        self.assertIn('ACTION REQUIRED', '\n'.join(logs.output))
        self.assertEqual(self.config.read_bytes(), fixture('"different"'))
        self.assertEqual(self.backups(), [])

    def test_steam_starts_after_preview(self):
        """Starting Steam after planning leaves its configuration untouched."""
        plan = inspect_steam(self.args, self.launcher)
        self.running.return_value = True
        self.execute(plan)
        self.assertEqual(self.config.read_bytes(), fixture())
        self.assertEqual(self.backups(), [])

    def test_failed_backup_prevents_write(self):
        """A failed backup selects manual configuration before any write."""
        plan = inspect_steam(self.args, self.launcher)
        with mock.patch.object(configuration.backup, 'backup_configuration', side_effect=OSError('test failure')):
            self.execute(plan)
        self.assertEqual(self.config.read_bytes(), fixture())

    def test_mutation_failure_propagates(self):
        """A failure during mutation is not treated as a safe manual fallback."""
        plan = inspect_steam(self.args, self.launcher)
        with mock.patch.object(steam, 'apply_launch_options', side_effect=OSError('mutation failed')):
            with self.assertRaisesRegex(OSError, 'mutation failed'):
                self.execute(plan)

    def test_symlink_refused(self):
        real = self.config.with_suffix('.real')
        self.config.rename(real); self.config.symlink_to(real)
        self.assertIsNone(inspect_steam(self.args, self.launcher))
        self.assertEqual(real.read_bytes(), fixture())
