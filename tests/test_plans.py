"""Planning scenarios: supplied observations, explicit decisions, ordered actions.

No filesystem discovery, RPC connection or process inventory is required.
"""
from dataclasses import replace
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from constellation_installer import installation, removal
from constellation_installer.actions import (
    ActionPlan, AlternativeAction, BackupFiles, DeployProfile, ImportMod,
    PrintManualLaunchOptions, RemoveFile, RemoveMod, RestoreDeployment,
    SetModEnabled, SetPluginEnabled, SetSteamLaunchOptions, VerifyClientRemoved,
    VerifyDeployment, VerifyPluginInventory, VerifyStagedPayload, WriteFile
)
from constellation_installer.common import FileObservation, LocalEnvironment, SteamEnvironment, launch_options
from constellation_installer.steam import APP

GAME = Path('/game')
LAUNCHER = Path('/prefix/launcher.exe')
SOURCE = Path('/release/launcher.exe')
CLIENT = GAME/'Data/client.dll'
PAYLOAD = ((Path('/release/client.dll'), Path('Data/client.dll'), 'new'),)
OPTIONS = launch_options(LAUNCHER)


class InstallationPlans(unittest.TestCase):
    def test_manual_install(self):
        """A fresh standalone installation writes client then launcher, and prints launch options."""
        environment = installation.InstallationEnvironment(
            GAME, LocalEnvironment(LAUNCHER, (FileObservation(LAUNCHER, SOURCE, kind='launcher'),)),
            client_files=(FileObservation(CLIENT, PAYLOAD[0][0], kind='client'),)
        )
        self.assertEqual(installation.make_plan(environment, installation.InstallationDecisions()), ActionPlan([
            WriteFile(CLIENT, PAYLOAD[0][0], None, None, 'client'),
            WriteFile(LAUNCHER, SOURCE, None, None, 'launcher'),
            PrintManualLaunchOptions(OPTIONS)
        ]))

    def test_update(self):
        """A differing launcher requires explicit update; default backup precedes replacement."""
        environment = installation.InstallationEnvironment(
            GAME, LocalEnvironment(LAUNCHER, (
                FileObservation(LAUNCHER, SOURCE, installed_digest='old', kind='launcher'),
            ))
        )
        with self.assertRaisesRegex(ValueError, '--update'):
            installation.make_plan(environment, installation.InstallationDecisions())
        decisions = installation.InstallationDecisions(update=True)
        actions = [
            WriteFile(LAUNCHER, SOURCE, None, 'old', 'launcher'),
            PrintManualLaunchOptions(OPTIONS)
        ]
        self.assertEqual(installation.make_plan(environment, decisions),
                         ActionPlan([BackupFiles((LAUNCHER,)), *actions]))
        self.assertEqual(installation.make_plan(environment, replace(decisions, backup=False)), ActionPlan(actions))

    def test_existing_settings_and_save(self):
        """Matching configuration and existing saves are preserved, even during update."""
        environment = installation.InstallationEnvironment(
            GAME, LocalEnvironment(LAUNCHER, (
                FileObservation(LAUNCHER, SOURCE, installed_digest='same', kind='launcher', matches=True),
                FileObservation(Path('/prefix/settings.json'), content={}, installed_digest='old',
                                kind='settings', matches=True),
                FileObservation(Path('/prefix/save.sfs'), Path('/release/save.sfs'),
                                installed_digest='played', kind='save'),
            ))
        )
        self.assertEqual(installation.make_plan(environment, installation.InstallationDecisions(update=True)),
                         ActionPlan([PrintManualLaunchOptions(OPTIONS)]))

    def test_managed_install(self):
        """Restore the previously deployed profile, then import and deploy the current profile."""
        environment = installation.InstallationEnvironment(
            GAME, LocalEnvironment(LAUNCHER, ()), payload=PAYLOAD,
            managed=installation.ManagedEnvironment('current', 'client', False, False, True, 'previous')
        )
        expected = [
            RestoreDeployment(APP, 'previous'),
            ImportMod(APP, 'current', 'client', PAYLOAD),
            VerifyStagedPayload(APP, 'current', 'client', PAYLOAD),
            SetModEnabled(APP, 'current', 'client', True),
            VerifyPluginInventory(APP, 'current'),
            SetPluginEnabled(APP, 'current', 'ConstellationMP.esm', True),
            DeployProfile(APP, 'current'),
            VerifyDeployment(GAME, PAYLOAD, ()),
            PrintManualLaunchOptions(OPTIONS)
        ]
        decisions = installation.InstallationDecisions()
        self.assertEqual(installation.make_plan(environment, decisions), ActionPlan(expected))
        matching = replace(environment, managed=replace(environment.managed, installed=True, matches=True))
        self.assertEqual(installation.make_plan(matching, decisions), ActionPlan([expected[0], *expected[2:]]))

    def test_shared_update(self):
        """Updating a shared mod requires separate authorization even when update is enabled."""
        environment = installation.InstallationEnvironment(
            GAME, LocalEnvironment(LAUNCHER, ()), payload=PAYLOAD,
            managed=installation.ManagedEnvironment('current', 'client', True, False, False, None, ('other',))
        )
        decisions = installation.InstallationDecisions(update=True)
        with self.assertRaisesRegex(ValueError, '--allow-shared-update'):
            installation.make_plan(environment, decisions)
        plan = installation.make_plan(environment, replace(decisions, allow_shared_update=True))
        self.assertEqual(plan.actions[0], ImportMod(APP, 'current', 'client', PAYLOAD, replace=True))

    def test_steam_alternative(self):
        """Automatic Steam configuration includes the already-authorized manual fallback."""
        path = Path('/steam/userdata/1/config/localconfig.vdf')
        snapshot = (b'old', ())
        environment = installation.InstallationEnvironment(
            GAME, LocalEnvironment(LAUNCHER, ()),
            steam=SteamEnvironment(path, snapshot, 'old', b'new', OPTIONS)
        )
        automatic = SetSteamLaunchOptions(path, snapshot, 'old', b'new', OPTIONS)
        manual = PrintManualLaunchOptions(OPTIONS)
        self.assertEqual(installation.make_plan(environment, installation.InstallationDecisions()),
                         ActionPlan([AlternativeAction((automatic,), (manual,))]))


class RemovalPlans(unittest.TestCase):
    def test_manual_uninstall(self):
        """Uninstall removes owned files and launcher lifecycle files, but preserves modified files."""
        environment = removal.RemovalEnvironment((
            removal.RemovalFile(CLIENT, 'original', 'client', 'original'),
            removal.RemovalFile(GAME/'Data/modified.dll', 'changed', 'client', 'original'),
            removal.RemovalFile(LAUNCHER, 'updated', 'lifecycle'),
        ))
        self.assertEqual(removal.make_plan(environment, removal.RemovalDecisions()), ActionPlan([
            BackupFiles(tuple(sorted((CLIENT, LAUNCHER)))),
            RemoveFile(CLIENT, 'original'),
            RemoveFile(LAUNCHER, 'updated')
        ]))

    def test_purge_only(self):
        """Purge preserves installed binaries, modified saves and character data."""
        settings = Path('/prefix/settings.json')
        save = Path('/prefix/template.sfs')
        environment = removal.RemovalEnvironment((
            removal.RemovalFile(LAUNCHER, 'launcher', 'lifecycle'),
            removal.RemovalFile(settings, 'settings', 'purge'),
            removal.RemovalFile(save, 'template', 'template', 'template'),
            removal.RemovalFile(Path('/prefix/played.sfs'), 'played', 'template', 'template'),
            removal.RemovalFile(Path('/prefix/characters.json'), 'characters', 'purge')
        ))
        self.assertEqual(removal.make_plan(environment, removal.RemovalDecisions(uninstall=False, purge=True)),
                         ActionPlan([
                             BackupFiles((settings,)),
                             RemoveFile(settings, 'settings', forget_ownership=False),
                             RemoveFile(save, 'template', forget_ownership=False)
                         ]))

    def test_managed_uninstall(self):
        """Managed removal uses the current profile and never directly deletes managed client files."""
        staged = Path('/staging/client')
        environment = removal.RemovalEnvironment(
            (removal.RemovalFile(CLIENT, 'original', 'client', 'original'),),
            managed=removal.ManagedRemovalPlan(
                'current', 'client', staged, True, 'ConstellationMP.esm', True, 'current'
            )
        )
        self.assertEqual(removal.make_plan(environment, removal.RemovalDecisions()), ActionPlan([
            SetPluginEnabled(APP, 'current', 'ConstellationMP.esm', False),
            RestoreDeployment(APP, 'current'),
            SetModEnabled(APP, 'current', 'client', False),
            RemoveMod(APP, 'current', 'client', staged),
            DeployProfile(APP, 'current'),
            VerifyClientRemoved()
        ]))
