# Constellation Linux installer v14

For the updated Project Constellation launcher on Steam/Proton. The standard
installation requires neither the experimental NCrypt DLL nor the old
PowerShell compatibility wrapper. No custom NCrypt override is added.

## Installation

Use an initialized Starfield Proton prefix (launch the game once first) and
close Starfield, Constellation and the Amethyst GUI before installation or
removal. Extract the entire upstream mod archive before running the installer.
The normal Starfield/Constellation prerequisites remain:

- SFSE and Address Library matching the game version.
- Windows x64 .NET 10 in the Starfield prefix.
- Visual C++ runtime DLLs as appropriate for the release.
- Amethyst Mod Manager with JSON-RPC v1 support if using the managed backend.

Run from the extracted release root with Python 3.9 or later:

```bash
python3 install-linux-rpc.py
```

The interactive wizard previews actions before asking for confirmation. With
no terminal, the default is prerequisite checking. For explicit checks:

```bash
python3 install-linux-rpc.py --check --amethyst
python3 install-linux-rpc.py --check
```

For a managed installation, use `--install --amethyst`; for a standalone
installation, use `--install --manual-client`. Standalone plugin activation
is manual. Use `--profile NAME` for a non-default Amethyst profile.

### Steam launch options

If Steam is completely closed, the installation wizard offers an optional
replacement of Starfield's launch options. For explicit CLI installations,
opt in with `--set-steam-launch-options`, for example:

```bash
python3 install-linux-rpc.py --install --amethyst --set-steam-launch-options
```

If multiple Steam user configurations exist, select the numeric **userdata**
account directory ID with `--steam-account ID` (and `--steam-root PATH` if
needed). The installer only changes the `LaunchOptions` field in the existing
Starfield application entry; other Steam settings are not reserialized.

Every actual replacement creates a private `steam-launch-options-*.zip`
backup in `$XDG_STATE_HOME/constellation-installer/backups/` (default:
`~/.local/state/constellation-installer/backups/`), independently of the
optional application backup. `steam-launch-options.json` inside records the
previous value, whether the field existed, account ID and replacement value.
These backups may contain sensitive launch arguments. A matching existing
command is not rewritten or backed up again.

Keep Steam closed until the installer finishes. If Steam is running, its
account/configuration cannot be safely determined, the file changes after
preview, or the backup/edit fails, installation continues and a separate
**ACTION REQUIRED** block prints the command to copy into Steam > Starfield >
Properties > Launch Options. No debugging interface or additional dependency
is required. The installer never closes Steam automatically. The replacement
is of the entire launch-options string; merge any unrelated custom arguments
manually if you need to keep them active. The original options remain backed up.

Remove the old NCrypt override if migrating from a previous installer. The
installer does not edit the registry, install dependencies or download them
implicitly.

## Migrating from the experimental compatibility build

Uninstall the earlier installation using the latest installer before installing
an updated upstream release, or inspect the existing files manually:

```bash
python3 install-linux-rpc.py --uninstall --adopt-existing --dry-run
```

After reviewing the preview, omit `--dry-run` to perform the uninstall with
confirmation. An untracked NCrypt DLL can only be adopted with exact matching
legacy bundle evidence. The normal install refuses to proceed if an existing
application-local `ncrypt.dll` remains, rather than silently deleting or
loading it. Use the old complete bundle for adoption if necessary, or inspect
and remove the DLL manually. An already-installed PowerShell runtime and its
wrapper are left untouched; no PowerShell requirement is checked in v14.

## Uninstall, purge and backups

Preview removal before confirming:

```bash
python3 install-linux-rpc.py --uninstall --adopt-existing --dry-run
python3 install-linux-rpc.py --purge --dry-run
```

Uninstallation includes `Constellation Launcher.exe`, its `.new` file and
its `.bak-update` file in the dedicated launcher directory, even if changed
by self-update or untracked. Only regular, single-hardlink files with no
symlinked path components are eligible; their current hashes are checked again
before deletion. Other files retain ownership and checksum protections.
Amethyst-managed client files are removed through Amethyst, not by direct
filesystem deletion. The launcher directory is never recursively deleted.

The original release archive is not required for tracked files or an
independently identified Amethyst-managed client. Missing archive evidence
only prevents adoption of affected untracked files. Purge-only mode retains
installed launcher/client files; exact template-save identification needs the
original saves, and otherwise saves are preserved. Character data is
preserved by default. Dependencies and unrelated mods/saves are retained.
Restore your original Steam launch options manually after uninstalling. If
an automatic replacement was used, read `original.value` in the corresponding
`steam-launch-options.json` backup (clear the field if it was absent). The
installer does not automatically restore Steam options or edit them during
uninstallation or purge.

Optional backups are **private `.zip` archives** containing selected local
files under `prefix/` or `game/` with their original relative names, and a
`backup-manifest.json` mapping original paths to archive paths and SHA-256
checksums. ZIP contents are verified before publishing the archive. Backups
may contain login credentials; do not share them. No Amethyst-managed mod
payload, unrelated saves or character data is included by default. Older
installer backup directories remain valid and are not converted.

For example, after reviewing the removal preview:

```bash
python3 install-linux-rpc.py --uninstall --adopt-existing --backup
```

The default backup directory is
`$XDG_STATE_HOME/constellation-installer/backups` (or
`~/.local/state/constellation-installer/backups`). Use `--backup-dir PATH`
with `--backup` to select another parent directory. Restore individual files
manually after reviewing the manifest; there is no automatic restore command.

## Legacy launcher compatibility (advanced, optional)

Current releases do not need this. The NCrypt backport is available solely
through the explicit `--with-ncrypt` CLI flag, not as a wizard question.
A complete `linux-compat/` bundle containing the verified native-style
Windows x64 DLL, patch and `SHA256SUMS` is required only for legacy installation
or adoption of an untracked DLL. The default installation does not inspect
that bundle or require it. See `linux-compat/BUILD.md` when maintaining an
older release. The previous `--skip-ncrypt` flag is no longer needed or accepted.
The compatibility DLL, when explicitly enabled, is installed alongside the
launcher outside the managed mod payload and uses an explicit NCrypt override.

## Notes and validation scope

The default archive root is the directory containing the invoked script;
`--archive PATH` can select an alternate extracted release. A development
symlink to the installer or to the legacy bundle directory is supported.
The installer only backs up files selected for the requested action, never
silently broadens the backup scope. `--update` can still replace a newer
self-updated launcher with an older packaged executable; review the preview.
Use Amethyst for managed client deployment and updates, not the launcher's
own client update/uninstall actions. The installer has isolated fixture tests;
this revision still needs a live integration test with the patched launcher.
