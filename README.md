# Constellation Linux compatibility overlay

Experimental Linux installer for Project Constellation (Starfield, Steam app
1716740), with optional Amethyst Mod Manager integration via JSON-RPC v1.
This repository is an **overlay**, not the mod itself. Obtain the Constellation
release separately, extract it, and deploy the overlay into that release.

## Current release

Installer v14 targets the updated upstream launcher, which no longer requires
our NCrypt backport or PowerShell updater compatibility. The standard path
ships no custom DLL, does not require PowerShell or Protontricks for updater
support, and does not add an NCrypt override. The updated upstream launcher
has not yet been integration-tested with v14; the legacy fix remains available
for older releases only.

## Deploy the overlay

Requires Bash, GNU coreutils and Python 3.9+ (the installer uses Python's
standard library). Extract the original Constellation archive first. Its root
must contain `install.ps1`, `game/`, `launcher/`, and `saves/`.

From the repository:

```bash
./deploy.sh "/path/to/extracted/Constellation-Setup-vNNN"
```

This copies `install-linux-rpc.py`, `constellation_installer/` and `README-LINUX.md` into the release
root, replacing previous copies (or development symlinks) without modifying
the upstream Windows installer or mod files. It does not install the mod.
Then, in the extracted release:

```bash
cd "/path/to/extracted/Constellation"
./install-linux-rpc.py
```

The wizard supports prerequisite checks, installation/update, uninstallation
and data purge. See [README-LINUX.md](README-LINUX.md) for player instructions,
required dependencies, CLI examples, and removal/backup policy.

For a managed preflight or a non-mutating removal preview:

```bash
./install-linux-rpc.py --check --amethyst
./install-linux-rpc.py --uninstall --adopt-existing --dry-run
```

The preview writes a diagnostic log but does not deploy or remove files.

## Repository layout

```text
README.md             Repository and maintainer instructions
README-LINUX.md       Player instructions (deployed into the release)
deploy.sh             Copy the Linux overlay to an extracted release
install-linux-rpc.py  Installer entry point and workflows
constellation_installer/  CLI, integrations and shared capabilities
linux-compat/         Historical, optional NCrypt backport and build materials
tests/                Isolated regression tests (not deployed)
```

Keep the original mod archives, local logs, credentials, backups and private
configuration outside the repository. Development entry-point symlinks require the package to be importable; deploy.sh copies it alongside the script.
when distributing an archive, use real files rather than symlinks. The
script does not remove any pre-existing `linux-compat/` directory; omit it
from new standard release archives.

## Legacy NCrypt experiment (explicit opt-in only)

The historical patch adds ECDSA P-256 public-key import to Wine NCrypt while
preserving genuine signature verification. The original implementation passed
25 cryptographic tests and enabled the v151 → v156 authenticated launcher
update under Proton 11.0-3. It is not required for the updated upstream
launcher. This legacy functionality is never selected by a wizard question.

If maintaining an older release, see `linux-compat/BUILD.md`. Add the exact
tested native-style Windows x64 DLL and create the bundle manifest:

```bash
(cd linux-compat && sha256sum ncrypt.dll ncrypt-p256-backport.patch > SHA256SUMS)
./deploy.sh --with-ncrypt "/path/to/extracted/legacy-release"
```

This optional deployment validates the bundle and copies its binary, patch,
regression source, license and build instructions. It does not enable the
override by itself. To enable it, invoke the deployed installer explicitly:

```bash
./install-linux-rpc.py --with-ncrypt
```

The old PowerShell-based updater required separate PowerShell compatibility;
that historical requirement is not checked or installed by v14. Do not use
the backport for the current upstream launcher unless independently needed.
When redistributing the Wine DLL, preserve copyright notices and LGPL terms
and provide access to the corresponding source as required by the license.

## Development checks

```bash
python3 tests/run.py
bash -n deploy.sh
```

The runner includes unit tests and doctests, buffering output and installer
logs so successful tests stay quiet and failures retain diagnostics.

These tests use temporary directories and do not touch Steam or Amethyst.
Full installation, update and removal still require integration testing on an
actual system. Steam launch options can optionally be replaced during
installation, only while Steam is closed. The wizard asks before replacement;
CLI installations require `--set-steam-launch-options`. Previous options are
saved in a private ZIP, and ambiguous/unsafe configurations fall back to
manual instructions. No CEF debugging is required. Uninstallation does not
edit Steam configuration; restoration is manual. See [README-LINUX.md](README-LINUX.md).
The installer does not modify the Wine registry or install dependencies
automatically. The deploy script updates
individual overlay files atomically, not the entire overlay as a transaction.
