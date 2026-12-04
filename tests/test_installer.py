"""Offline regression tests; never use a real Steam prefix or Amethyst."""
import contextlib
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location('installer', ROOT/'install-linux-rpc.py')
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


def bundle(root):
    """Synthetic PE metadata only; never load or distribute this fixture."""
    folder = root/'linux-compat'
    folder.mkdir()
    raw = bytearray(256)
    raw[:2] = b'MZ'
    struct.pack_into('<I', raw, 60, 128)
    raw[128:132] = b'PE\0\0'
    struct.pack_into('<H', raw, 132, 0x8664)
    struct.pack_into('<H', raw, 150, 0x2000)
    struct.pack_into('<H', raw, 152, 0x20b)
    (folder/'ncrypt.dll').write_bytes(raw)
    (folder/'ncrypt-p256-backport.patch').write_text('synthetic patch fixture\n')
    names = ('ncrypt.dll', 'ncrypt-p256-backport.patch')
    (folder/'SHA256SUMS').write_text(''.join(f'{installer.sha(folder/n).lower()}  {n}\n' for n in names))
    for name in ('BUILD.md', 'ncrypt-regression.c', 'LGPL-2.1.txt'):
        (folder/name).write_text('fixture only\n')
    return folder


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.game = self.root/'game-install'
        self.game.mkdir()
        self.pfx = self.root/'prefix'
        user = self.pfx/'drive_c/users/steamuser'
        user.mkdir(parents=True)
        (self.pfx/'dosdevices').mkdir()
        (self.pfx/'dosdevices/z:').symlink_to('/')
        self.launcher = user/'AppData/Local/Programs/Constellation/Constellation Launcher.exe'
        self.archive = self.root/'release'
        (self.archive/'launcher').mkdir(parents=True)
        (self.archive/'launcher'/self.launcher.name).write_bytes(b'launcher fixture')
        (self.archive/'saves').mkdir()
        (self.archive/'saves/template.sfs').write_bytes(b'save fixture')

    def test_default_plan_does_not_read_compatibility_bundle(self):
        with mock.patch.object(installer.compatibility, 'compatibility_payload', side_effect=AssertionError('unexpected legacy bundle read')):
            launcher, plan = installer.common_plan(self.archive, self.game, self.pfx, [], False)
        self.assertEqual(launcher, self.launcher)
        self.assertNotIn('ncrypt.dll', [action.destination.name for action in plan])
        self.assertNotIn('WINEDLLOVERRIDES', installer.launch_options(launcher))
        self.assertIn('%command%', installer.launch_options(launcher))

    def test_default_preserves_and_blocks_leftover_dll(self):
        self.launcher.parent.mkdir(parents=True)
        dll = self.launcher.parent/'ncrypt.dll'
        dll.write_bytes(b'legacy')
        with self.assertRaisesRegex(ValueError, 'Existing application-local ncrypt.dll'):
            installer.common_plan(self.archive, self.game, self.pfx, [], False)
        self.assertEqual(dll.read_bytes(), b'legacy')

    def test_explicit_legacy_plan_and_apply(self):
        src = bundle(self.archive)/'ncrypt.dll'
        launcher, plan = installer.common_plan(self.archive, self.game, self.pfx, [], False, True)
        self.assertIn('WINEDLLOVERRIDES="ncrypt=n"', installer.launch_options(launcher, True))
        installer.apply_common(plan, self.pfx, self.game)
        dll = launcher.parent/'ncrypt.dll'
        self.assertEqual(dll.read_bytes(), src.read_bytes())
        self.assertEqual(installer.ownership(self.game, self.pfx)['files'][str(dll)]['sha256'], installer.sha(src))

    def test_legacy_requires_valid_bundle(self):
        with self.assertRaisesRegex(ValueError, 'Incomplete optional'):
            installer.common_plan(self.archive, self.game, self.pfx, [], False, True)
        src = bundle(self.archive)/'ncrypt.dll'
        src.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'checksum mismatch'):
            installer.common_plan(self.archive, self.game, self.pfx, [], False, True)

    def test_wizard_does_not_offer_ncrypt(self):
        out = io.StringIO()
        with mock.patch.object(sys, 'argv', ['install-linux-rpc.py']), mock.patch.object(sys.stdin, 'isatty', return_value=True), mock.patch.object(installer, 'setup_log'), mock.patch('builtins.input', return_value='0'), contextlib.redirect_stdout(out):
            self.assertEqual(installer.amethyst_main(), 0)
        self.assertNotIn('ncrypt', out.getvalue().lower())
        self.assertNotIn('powershell', out.getvalue().lower())

    def test_dependency_checks_without_powershell(self):
        version = '1.2.3'
        for _, name in installer.dependency_paths(version):
            path = self.game/name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        rt = self.pfx/'drive_c/Program Files/dotnet/shared/Microsoft.NETCore.App/10.0.0'
        rt.mkdir(parents=True)
        (rt/'coreclr.dll').touch()
        # No PowerShell files or registry are present.
        with self.assertLogs(installer.LOG, level='INFO') as logs:
            installer.dependency_check(self.game, self.pfx, version)
        self.assertNotIn('powershell', '\n'.join(logs.output).lower())

    def test_private_zip_backup_preserves_manifest_and_names(self):
        self.launcher.parent.mkdir(parents=True)
        self.launcher.write_bytes(b'old launcher')
        client = self.game/'client.dll'
        client.write_bytes(b'client')
        save = self.game/'template.sfs'
        save.write_bytes(b'save')
        character = self.game/'characters.json'
        character.write_text('{}')
        dest_dir = self.root/'backups'
        args = SimpleNamespace(backup_dir=dest_dir)
        dest = installer.backup_files(args, self.game, self.pfx, [self.launcher, client, save, character])
        self.assertEqual(dest.suffix, '.zip')
        self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o600)
        self.assertEqual(list(dest_dir.iterdir()), [dest])
        with zipfile.ZipFile(dest) as z:
            self.assertIsNone(z.testzip())
            manifest = json.loads(z.read('backup-manifest.json'))['files']
            self.assertEqual({e['source'] for e in manifest}, {str(client), str(self.launcher)})
            self.assertEqual(set(z.namelist()), {'backup-manifest.json', 'game/client.dll', 'prefix/'+self.launcher.relative_to(self.pfx).as_posix()})
            for entry in manifest:
                self.assertEqual(hashlib.sha256(z.read(entry['backup'])).hexdigest().upper(), entry['sha256'])
                self.assertEqual((z.getinfo(entry['backup']).external_attr >> 16) & 0o777, 0o600)
        self.assertEqual(self.launcher.read_bytes(), b'old launcher')

    def test_failed_backup_is_not_published(self):
        outside = self.root/'outside.txt'
        outside.write_text('outside')
        dest_dir = self.root/'backups'
        with self.assertRaisesRegex(ValueError, 'outside installation'):
            installer.backup_files(SimpleNamespace(backup_dir=dest_dir), self.game, self.pfx, [outside])
        self.assertEqual(list(dest_dir.iterdir()), [])


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.repo = base/'repo'
        self.repo.mkdir()
        for f in ('deploy.sh', 'install-linux-rpc.py', 'README-LINUX.md'):
            shutil.copy2(ROOT/f, self.repo/f)
        shutil.copytree(ROOT/'constellation_installer', self.repo/'constellation_installer',
                        ignore=shutil.ignore_patterns('__pycache__'))
        self.target = base/'release with spaces'
        self.target.mkdir()
        (self.target/'install.ps1').write_text('original windows installer')
        for folder in ('game', 'launcher', 'saves'):
            (self.target/folder).mkdir()
            (self.target/folder/'original').write_bytes(b'original')

    def deploy(self, *args):
        return subprocess.run(['bash', str(self.repo/'deploy.sh'), *args, str(self.target)], text=True, capture_output=True)

    def test_default_overlay_is_runnable_and_replaces_symlink(self):
        link = self.target/'install-linux-rpc.py'
        link.symlink_to(self.repo/'install-linux-rpc.py')
        original = (self.repo/'install-linux-rpc.py').read_bytes()
        for _ in range(2):
            result = self.deploy()
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(link.is_symlink())
        self.assertEqual(link.read_bytes(), original)
        self.assertEqual((self.repo/'install-linux-rpc.py').read_bytes(), original)
        self.assertEqual((self.target/'install.ps1').read_text(), 'original windows installer')
        self.assertEqual((self.target/'game/original').read_bytes(), b'original')
        self.assertFalse((self.target/'linux-compat').exists())
        result = subprocess.run([sys.executable, str(link), '--version'],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_invalid_archive_rejected_before_copy(self):
        (self.target/'install.ps1').unlink()
        result = self.deploy()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.target/'install-linux-rpc.py').exists())

    def test_optional_bundle_requires_explicit_deployment_and_validation(self):
        result = self.deploy('--with-ncrypt')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.target/'install-linux-rpc.py').exists())
        source = bundle(self.repo)
        self.assertEqual(self.deploy().returncode, 0)
        self.assertFalse((self.target/'linux-compat').exists())
        result = self.deploy('--with-ncrypt')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.target/'linux-compat/ncrypt.dll').read_bytes(), (source/'ncrypt.dll').read_bytes())


if __name__ == '__main__':
    unittest.main()
