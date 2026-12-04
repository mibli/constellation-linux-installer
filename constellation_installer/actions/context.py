"""Execution environment and resources shared by workflow actions."""

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Optional, Tuple

from ..amethyst import Amethyst, direct_manager_guard
from ..safety import closed_processes


class Resource(Enum):
    LOCAL_FILES = 'local-files'


@dataclass(frozen=True)
class ExecutionContext:
    game: Path
    prefix: Path
    ownership: dict = field(repr=False)
    rpc: Optional[Amethyst] = field(default=None, repr=False)
    staging: Optional[Path] = None
    staging_roots: Tuple[Path, ...] = ()

    def resource(self, resource):
        if resource is Resource.LOCAL_FILES:
            return direct_manager_guard(self.staging_roots)
        raise ValueError(f'Unsupported execution resource: {resource}')

    def before_acquire(self, resource):
        if resource is Resource.LOCAL_FILES:
            closed_processes()
