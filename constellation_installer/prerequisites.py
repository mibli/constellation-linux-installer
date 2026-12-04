"""Check Starfield and runtime prerequisites against the selected environment."""

import logging
from pathlib import Path

from .utils import require

LOG = logging.getLogger('constellation')


# Release-independent dependency definition; Nexus identifiers are useful for
# manager integration. Actual game files are authoritative for compatibility.
DEPENDENCIES = (
    {'name': 'SFSE', 'nexus_mod_id': 106, 'url': 'https://www.nexusmods.com/starfield/mods/106',
     'files': ['sfse_loader.exe', 'sfse_{underscore}.dll']},
    {'name': 'Address Library', 'nexus_mod_id': 3256, 'url': 'https://www.nexusmods.com/starfield/mods/3256',
     'files': ['Data/SFSE/Plugins/versionlib-{dash}-0.bin']},
)


def dependency_paths(version):
    return [(entry, rel.format(underscore=version.replace('.', '_'), dash=version.replace('.', '-')))
            for entry in DEPENDENCIES for rel in entry['files']]


def dependency_file_status(game, rel, mods=None):
    """Use target-profile RPC inventory; do not infer availability from mod names."""
    rel = Path(rel)
    deployed = (game/rel).is_file()
    enabled = []
    disabled = []
    for row in mods or []:
        if row.get('kind') != 'mod' or not row.get('path'):
            continue
        root = Path(row['path'])
        # Ordinary mods are Data-relative; root-folder mods retain Data/.
        # Only count root-level SFSE files in explicitly root-folder mods.
        import configparser
        meta = configparser.ConfigParser(interpolation=None)
        try:
            meta.read(root/'meta.ini', encoding='utf-8-sig')
            root_folder = meta.getboolean(
                'General', 'rootfolder', fallback=False)
        except (OSError, ValueError, configparser.Error):
            root_folder = False
        if root_folder:
            candidate = root/rel
        elif rel.parts[0] == 'Data':
            candidate = root.joinpath(*rel.parts[1:])
        else:
            continue
        if candidate.is_file():
            LOG.debug('Dependency candidate: %s (mod=%s, enabled=%s)',
                      candidate, row['name'], row.get('enabled'))
            (enabled if row.get('enabled') else disabled).append(row['name'])
    if enabled:
        return 'OK', 'enabled in Amethyst: '+', '.join(enabled)
    if disabled:
        return 'DISABLED', 'enable in selected profile: '+', '.join(disabled)
    if deployed:
        return 'OK', 'present in game directory'
    return 'MISSING', ''


def dependency_check(game, pfx, version, mods=None):
    LOG.info('\nPrerequisites')
    missing = []
    for entry in DEPENDENCIES:
        results = []
        for dep, rel in dependency_paths(version):
            if dep != entry:
                continue
            status, detail = dependency_file_status(game, rel, mods)
            LOG.debug('%s %s: %s (%s)', status,
                      entry['name'], game/rel, detail)
            results.append((rel, status, detail))
        status = 'MISSING' if any(r[1] == 'MISSING' for r in results) else 'DISABLED' if any(
            r[1] == 'DISABLED' for r in results) else 'OK'
        LOG.info('  [%s] %s', status, entry['name'])
        if status != 'OK':
            missing.append(entry['name'])
            LOG.info('       %s', entry['url'])
        for rel, state, detail in results:
            if state != 'OK':
                LOG.info('       %s: %s%s', state, rel,
                         (' — '+detail) if detail else '')
            elif mods is not None and detail.startswith('enabled'):
                LOG.info('       %s', detail)
    rt = pfx/'drive_c/Program Files/dotnet/shared/Microsoft.NETCore.App'
    ok = rt.is_dir() and any(x.name.startswith('10.') and (
        x/'coreclr.dll').is_file() for x in rt.iterdir())
    LOG.debug('Windows x64 .NET 10: %s (%s)', ok, rt)
    LOG.info('  [%s] Windows x64 .NET 10', 'OK' if ok else 'MISSING')
    if not ok:
        missing.append('.NET 10')
        LOG.info('       https://dotnet.microsoft.com/download/dotnet/10.0')
    vc = [name for name in ('vcruntime140.dll', 'msvcp140.dll', 'vcruntime140_1.dll') if not (
        pfx/'drive_c/windows/system32'/name).is_file()]
    LOG.info('  [%s] Visual C++ runtime DLLs', 'WARN' if vc else 'OK')
    if vc:
        LOG.info('       Missing: %s', ', '.join(vc))
    require(not (game/'Data/SFSE/Plugins/ConstellationPlugin.dll').exists(),
            'Legacy client present; remove or disable first')
    require(not missing, 'Missing prerequisites: '+', '.join(missing))
