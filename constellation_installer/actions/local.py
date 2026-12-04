"""Local file and ownership operations for authorized installer plans."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import tempfile
from typing import Optional

from .base import Action
from .context import Resource
from ..utils import require, sha


def ownership_path(pfx):
    return pfx/'drive_c/users/steamuser/AppData/Local/Constellation/linux-install-ownership.json'


def atomic_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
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
    """Accept regular files through directory links, but not direct file links.

    >>> with tempfile.TemporaryDirectory() as directory:
    ...     root = Path(directory)
    ...     (root/'real').mkdir()
    ...     file = root/'real/file'
    ...     file.touch()
    ...     (root/'alias').symlink_to(root/'real', target_is_directory=True)
    ...     (root/'link').symlink_to(file)
    ...     os.link(file, root/'hardlink')
    ...     print(safe_file(root/'alias/file'), safe_file(root/'link'), safe_file(root/'hardlink'))
    True False True
    """
    return path.is_file() and not path.is_symlink()


@dataclass(frozen=True)
class WriteFile(Action):
    """Create or replace a file and record its ownership when requested.

    >>> from .context import ExecutionContext
    >>> with tempfile.TemporaryDirectory() as directory:
    ...     root = Path(directory)
    ...     game, prefix = root/'game', root/'prefix'
    ...     context = ExecutionContext(game, prefix, ownership(game, prefix))
    ...     destination = game/'client.dll'
    ...     source = root/'source.dll'
    ...     _ = source.write_bytes(b'client')
    ...     action = WriteFile(destination, source, None, None, 'client')
    ...     action.check(context)
    ...     action.execute(context)
    ...     print(destination.read_bytes())
    ...     print(ownership(game, prefix)['files'][str(destination)]['sha256'] == sha(source))
    b'client'
    True

    Replacement must not modify another hardlink to the old file.

    >>> with tempfile.TemporaryDirectory() as directory:
    ...     root = Path(directory)
    ...     context = ExecutionContext(root, root/'prefix', ownership(root, root/'prefix'))
    ...     destination, alias = root/'settings.json', root/'alias.json'
    ...     _ = destination.write_text('{}')
    ...     os.link(destination, alias)
    ...     action = WriteFile(destination, None, {'enabled': True}, sha(destination))
    ...     action.check(context)
    ...     action.execute(context)
    ...     print(json.loads(destination.read_text()), alias.read_text())
    {'enabled': True} {}
    """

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

    def check(self, context):
        dst = self.destination
        require(
            dst.is_relative_to(context.game) or dst.is_relative_to(context.prefix),
            f'Destination outside installation: {dst}'
        )
        require(not dst.exists() or dst.is_file(), f'Not a regular file: {dst}')
        require(
            (sha(dst) if dst.exists() else None) == self.previous_sha256,
            f'File changed since planning: {dst}'
        )
        require((self.source is None) != (self.content is None),
                'Expected exactly one file source or JSON content')

    def execute(self, context):
        dst = self.destination
        source = self.source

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
                if self.previous_sha256 is None:
                    os.link(temp, dst)
                else:
                    os.replace(temp, dst)
                if self.kind:
                    context.ownership['files'][str(dst)] = {
                        'sha256': digest, 'kind': self.kind
                    }
                    atomic_json(ownership_path(context.prefix), context.ownership)
            finally:
                temp.unlink(missing_ok=True)


@dataclass(frozen=True)
class RemoveFile(Action):
    """Remove only the expected file and forget its ownership.

    >>> from .context import ExecutionContext
    >>> with tempfile.TemporaryDirectory() as directory:
    ...     root = Path(directory)
    ...     context = ExecutionContext(root, root/'prefix', ownership(root, root/'prefix'))
    ...     destination = root/'client.json'
    ...     WriteFile(destination, None, {}, None, 'client').execute(context)
    ...     action = RemoveFile(destination, sha(destination))
    ...     action.check(context)
    ...     action.execute(context)
    ...     print(destination.exists(), ownership(root, context.prefix)['files'])
    False {}
    """

    needs = (Resource.LOCAL_FILES,)

    destination: Path
    expected_sha256: str
    forget_ownership: bool = True

    @property
    def description(self):
        return f'Remove {self.destination}'

    def check(self, context):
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
