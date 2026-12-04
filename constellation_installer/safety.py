"""Process and filesystem safety checks shared by installer workflows."""

import logging
import os
import re
from pathlib import Path

LOG = logging.getLogger("constellation")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def closed_processes():
    found = []
    for proc in Path('/proc').glob('[0-9]*/cmdline'):
        if proc.parent.name == str(os.getpid()):
            continue
        try:
            args = proc.read_bytes().split(b'\0')
            names = [x.lower().replace(b'\\', b'/').rsplit(b'/', 1)[-1]
                     for x in args if x]
            # Match executable/script basenames and process comm; never exempt
            # a GUI merely because an unrelated argument contains "rpc".
            comm = (proc.parent/'comm').read_text().strip()
            def normalized(x): return re.sub(rb'[^a-z0-9]', b'', x.lower())
            known = {b'amethystmodmanager', b'amethystmodmanagerpy', b'amethystmodmanagergui',
                     b'amethystmodmanagerguipy', b'amethystmodmana', b'amethystmodmanagercli', b'amethystmodmanagerclipy'}
            gui = any(normalized(x) in known for x in names+[comm.encode()])
            cli = any(normalized(x) in (b'amethystmodmanagercli',
                      b'amethystmodmanagerclipy') for x in names)
            headless = cli and b'headless' in args and b'--stdio' in args
            game_running = any(x in (b'starfield.exe', b'sfse_loader.exe',
                               b'constellation launcher.exe') for x in names)
            if game_running or (gui and not headless):
                found.append(f'{proc.parent.name} ({comm})')
                LOG.debug('Blocking process PID=%s comm=%s executable/script names=%s',
                          proc.parent.name, comm, names)
        except OSError:
            pass
    require(
        not found, f'Close Starfield, Constellation and Amethyst GUI first (matching processes: {found})')
