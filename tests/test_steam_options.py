"""Offline Steam launch options fixtures. No live Steam configuration is used."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
import zipfile

from test_installer import installer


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
        self.args = SimpleNamespace(steam_root=self.root, steam_account=None, install=True,
                                    wizard=False, set_steam_launch_options=True, with_ncrypt=False)
        self.launcher = self.root/'Constellation Launcher.exe'
        self.opts = installer.launch_options(self.launcher)
        env = mock.patch.dict('os.environ', {'XDG_STATE_HOME':str(self.root/'state')})
        env.start(); self.addCleanup(env.stop)
        run = mock.patch.object(installer, 'steam_running', return_value=False)
        self.running = run.start(); self.addCleanup(run.stop)

    def backups(self):
        return list(self.root.glob('state/constellation-installer/backups/*.zip'))

    def test_exact_value_replacement(self):
        raw = fixture()
        old, new = installer.steam_vdf_launch_options(raw, self.opts)
        self.assertEqual(old, 'old "quoted" \\path')
        self.assertEqual(new, raw.replace(b'"old \\"quoted\\" \\\\path"', ('"'+self.opts.replace('\\','\\\\').replace('"','\\"')+'"').encode()))
        self.assertEqual(installer.steam_vdf_launch_options(new, self.opts), (self.opts, new))

    def test_missing_and_empty_distinguished(self):
        for value, expected in [(None, None), ('""', '')]:
            raw = fixture(value)
            old, new = installer.steam_vdf_launch_options(raw, self.opts)
            self.assertEqual(old, expected)
            self.assertEqual(installer.steam_vdf_launch_options(new, self.opts), (self.opts, new))

    def test_duplicate_and_unsupported_rejected(self):
        for raw in [fixture().replace(b'"Other"', b'"launchoptions"'), fixture()+b'unquoted', fixture().replace(b'1716740', b'1716741')]:
            with self.assertRaises(ValueError):
                installer.steam_vdf_launch_options(raw, self.opts)

    def test_optional_and_running(self):
        self.args.set_steam_launch_options = False
        self.assertIsNone(installer.steam_options_plan(self.args, self.launcher))
        self.args.set_steam_launch_options = True
        self.running.return_value = True
        self.assertIsNone(installer.steam_options_plan(self.args, self.launcher))
        with self.assertLogs(installer.LOG, 'INFO') as logs:
            installer.finish_steam_options(self.args, self.launcher, None)
        self.assertIn('\nACTION REQUIRED', '\n'.join(logs.output))
        self.assertEqual(self.config.read_bytes(), fixture())
        self.assertEqual(self.backups(), [])

    def test_ambiguous_account(self):
        other = self.root/'userdata/45678/config/localconfig.vdf'
        other.parent.mkdir(parents=True); other.write_bytes(fixture())
        self.assertIsNone(installer.steam_options_plan(self.args, self.launcher))
        self.args.steam_account = '12345'
        self.assertIsNotNone(installer.steam_options_plan(self.args, self.launcher))

    def test_backup_apply_and_repeat(self):
        plan = installer.steam_options_plan(self.args, self.launcher)
        self.assertEqual(self.backups(), [])
        installer.finish_steam_options(self.args, self.launcher, plan)
        [backup] = self.backups()
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o640)
        with zipfile.ZipFile(backup) as z:
            data = json.loads(z.read('steam-launch-options.json'))
        self.assertEqual(data['original'], {'present':True, 'value':'old "quoted" \\path'})
        self.assertEqual(data['replacement'], self.opts)
        self.assertEqual(installer.steam_vdf_launch_options(self.config.read_bytes(), self.opts)[0], self.opts)
        installer.finish_steam_options(self.args, self.launcher, installer.steam_options_plan(self.args, self.launcher))
        self.assertEqual(self.backups(), [backup])

    def test_change_after_preview(self):
        plan = installer.steam_options_plan(self.args, self.launcher)
        self.config.write_bytes(fixture('"different"'))
        installer.finish_steam_options(self.args, self.launcher, plan)
        self.assertEqual(self.config.read_bytes(), fixture('"different"'))
        self.assertEqual(self.backups(), [])

    def test_steam_starts_after_preview(self):
        plan = installer.steam_options_plan(self.args, self.launcher)
        self.running.return_value = True
        installer.finish_steam_options(self.args, self.launcher, plan)
        self.assertEqual(self.config.read_bytes(), fixture())
        self.assertEqual(self.backups(), [])

    def test_failed_backup_prevents_write(self):
        plan = installer.steam_options_plan(self.args, self.launcher)
        with mock.patch.object(installer, 'backup_steam_options', side_effect=OSError('test failure')):
            installer.finish_steam_options(self.args, self.launcher, plan)
        self.assertEqual(self.config.read_bytes(), fixture())

    def test_symlink_refused(self):
        real = self.config.with_suffix('.real')
        self.config.rename(real); self.config.symlink_to(real)
        self.assertIsNone(installer.steam_options_plan(self.args, self.launcher))
        self.assertEqual(real.read_bytes(), fixture())

    def test_check_does_not_read_config(self):
        self.args.install = False
        with mock.patch.object(installer, 'steam_config_path', side_effect=AssertionError('unexpected access')):
            self.assertIsNone(installer.steam_options_plan(self.args, self.launcher))
