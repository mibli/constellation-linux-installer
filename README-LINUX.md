# Constellation Linux installer v11

This is an overlay for the existing extracted Constellation release archive,
not a complete mod release. Merge it into the directory that already contains
`game/`, `launcher/`, `saves/`, and the Windows installer script(s).

## Release maintainer: assemble the archive

1. Replace the old Linux installer with `install-linux-rpc.py`.
2. Include the `linux-compat/` directory, including the Wine patch,
   regression source, build notes, and license.
3. Copy the exact tested native-style x64 `ncrypt.dll` into `linux-compat/`.
   Do not copy the default builtin build or the diagnostic-only build.
4. Generate the checksums after the final binary is selected:

   ```bash
   cd linux-compat
   sha256sum ncrypt.dll ncrypt-p256-backport.patch > SHA256SUMS
   sha256sum -c SHA256SUMS
   ```

5. Provide the corresponding Wine source as described in `linux-compat/BUILD.md`.
   Package the entire release, preserving the existing archive layout.

Expected layout:

```
<release root>/
    game/
    launcher/
        Constellation Launcher.exe
    saves/
    install-linux-rpc.py
    README-LINUX.md
    linux-compat/
        ncrypt.dll                    # add the tested binary
        ncrypt-p256-backport.patch
        ncrypt-regression.c
        SHA256SUMS                   # generate after adding binary
        BUILD.md
        LGPL-2.1.txt
```

The checksum manifest checks internal package consistency and accidental
corruption; it is not an independent signature or proof of authenticity.

## Players

Use an initialized Starfield prefix under the tested Proton 11.0-3 (x64).
Install the normal Constellation prerequisites as before, and install
PowerShell support for automatic launcher self-updates:

```bash
protontricks 1716740 --unattended powershell
```

Use the same Steam installation/prefix as the installer; custom Steam
libraries or Flatpak installations may require their corresponding
Protontricks invocation. This command installs Microsoft PowerShell Core
and the PowerShell wrapper into the prefix. It is not executed automatically
by the Linux installer.

Run the installer as before:

```bash
python3 install-linux-rpc.py
```

For a read-only preflight (Amethyst backend):

```bash
python3 install-linux-rpc.py --check --amethyst
```

The installer validates the compatibility bundle and installs `ncrypt.dll`
beside `Constellation Launcher.exe`, outside the Amethyst-managed client
payload. It prints Steam launch options using `WINEDLLOVERRIDES="ncrypt=n"`.
Copy those options manually. If you already use other DLL overrides, merge
them rather than unintentionally replacing them. The NCrypt override applies
to the launched Windows process tree; remove it from ordinary single-player
launch options.

PowerShell detection is a file/registry heuristic, not a runtime test. A
warning does not block the rest of the install. Existing user settings and
other game files follow the original installer rules.

`--skip-ncrypt` is an explicit opt-out for a Proton version whose native NCrypt
support you have independently verified. It requires the application-local
DLL to be absent and omits the NCrypt launch override. There is no automatic
Proton version or native cryptographic feature detection.

## Existing installations and uninstall

An identical existing local DLL is preserved; an unrelated or modified DLL
is not overwritten, even with `--update`. A differing installer-owned DLL
requires explicit update permission. Newly installed compatibility DLLs are
tracked in the existing Linux ownership manifest; uninstall removes them
only if they still match their recorded hash and are not linked. Explicit
`--adopt-existing` can include an untracked DLL if it exactly matches the
bundle. The shared prefix PowerShell installation is deliberately retained.
Remove Steam launch options manually.

The original installer launcher-replacement policy remains unchanged:
`--update` can replace a newer self-updated launcher with the older packaged
one. Review the preview before confirming, particularly when testing against
an existing v156 installation. A modified/self-updated launcher may also
remain on uninstall if its recorded hash no longer matches.

Launcher self-update is supported in the tested setup. Continue to let
Amethyst manage game-client files and updates; do not use launcher-driven
updates/uninstall on Amethyst-managed files.

## Validation scope

The NCrypt DLL was tested under Proton 11.0-3 in the original experiment.
Other Proton builds, distributions, and future launcher versions have not
been certified. The installer changes were tested using isolated temporary
filesystem fixtures and Python syntax checks; they were not run against
a live Steam or Amethyst installation in this environment.
