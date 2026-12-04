"""Local file and ownership operations for authorized installer plans."""

from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import shutil
import tempfile
from typing import Optional

from .base import Action
from .context import Resource
from ..compatibility import compatibility_payload
from ..utils import require, sha

LOG = logging.getLogger('constellation')


def ownership_path(pfx):
    return pfx/'drive_c/users/steamuser/AppData/Local/Constellation/linux-install-ownership.json'


def atomic_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    require(not path.is_symlink(), f'Refusing symlink: {path}')
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write((json.dumps(data, indent=2)+'\n').encode())
            f.flush()
            os.fsync(f.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def ownership(game, pfx):
    path = ownership_path(pfx)
    data = json.loads(path.read_text()) if path.exists() else {
        'schema': 1, 'game': str(game), 'prefix': str(pfx), 'files': {}}
    require(data.get('schema') == 1 and data.get('game') == str(game) and data.get('prefix') == str(
        pfx) and isinstance(data.get('files'), dict), 'Ownership manifest belongs to another installation or is invalid')
    return data


def safe_file(path):
    return (
        not path.is_symlink()
        and path.resolve() == path
        and path.is_file()
        and path.stat().st_nlink == 1
    )


@dataclass(frozen=True)
class WriteFile(Action):
    needs = (Resource.LOCAL_FILES,)

    destination: Path
    source: Optional[Path]
    content: Optional[dict]
    previous_sha256: Optional[str]
    kind: Optional[str] = None

    @property
    def description(self):
        operation = 'Create' if self.previous_sha256 is None else 'Replace'
        return f'{operation} {self.destination}'

    def check(self, context, *, confirmed=False):
        dst = self.destination
        require(
            dst.is_relative_to(context.game) or dst.is_relative_to(context.prefix),
            f'Destination outside installation: {dst}'
        )
        require(dst.resolve() == dst and not dst.is_symlink(),
                f'Unsafe destination: {dst}')
        require(not dst.exists() or safe_file(dst), f'Unsafe existing file: {dst}')
        require(
            (sha(dst) if dst.exists() else None) == self.previous_sha256,
            f'File changed since planning: {dst}'
        )
        require((self.source is None) != (self.content is None),
                'Expected exactly one file source or JSON content')

    def execute(self, context):
        dst = self.destination
        source = self.source
        compat_digest = None
        if source and source.name == 'ncrypt.dll' and source.parent.name == 'linux-compat':
            require(compatibility_payload(source.parent.parent) == source,
                    'Compatibility source changed')
            compat_digest = sha(source)

        dst.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=dst.parent, delete=False) as tmp:
            temp = Path(tmp.name)
            try:
                if source:
                    with source.open('rb') as f:
                        shutil.copyfileobj(f, tmp)
                else:
                    tmp.write((json.dumps(self.content, indent=2)+'\n').encode())
                tmp.flush()
                os.fsync(tmp.fileno())
                digest = sha(temp)
                require(compat_digest is None or digest == compat_digest,
                        'NCrypt source changed during copy')
                self.check(context)
                if self.previous_sha256 is None:
                    with dst.open('xb') as f, temp.open('rb') as inp:
                        shutil.copyfileobj(inp, f)
                else:
                    os.replace(temp, dst)
                require(sha(dst) == digest, f'Written file verification failed: {dst}')
                if self.kind:
                    context.ownership['files'][str(dst)] = {
                        'sha256': digest, 'kind': self.kind
                    }
                    atomic_json(ownership_path(context.prefix), context.ownership)
            finally:
                temp.unlink(missing_ok=True)


@dataclass(frozen=True)
class RemoveFile(Action):
    needs = (Resource.LOCAL_FILES,)

    destination: Path
    expected_sha256: str
    forget_ownership: bool = True

    @property
    def description(self):
        return f'Remove {self.destination}'

    def check(self, context, *, confirmed=False):
        dst = self.destination
        require(
            dst.is_relative_to(context.game) or dst.is_relative_to(context.prefix),
            f'Removal outside installation: {dst}'
        )
        require(safe_file(dst) and sha(dst) == self.expected_sha256,
                f'File changed: {dst}')

    def execute(self, context):
        self.destination.unlink()
        if self.forget_ownership:
            entry = context.ownership['files'].pop(str(self.destination), None)
            if entry is not None:
                atomic_json(ownership_path(context.prefix), context.ownership)
