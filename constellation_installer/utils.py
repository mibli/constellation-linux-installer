"""Small shared helpers without installation policy."""

import hashlib


def confirm(prompt, default=False):
    answer = input(prompt + (' [Y/n] ' if default else ' [y/N] ')).strip().lower()
    return (
        (default and answer not in ('n', 'no'))
        or (not default and answer in ('y', 'yes'))
    )


def require(condition, message):
    """Raise an actionable error when a prerequisite is not satisfied.

    >>> require(True, 'not used')
    >>> require(False, 'Missing dependency')
    Traceback (most recent call last):
        ...
    ValueError: Missing dependency
    """
    if not condition:
        raise ValueError(message)


def sha(path):
    with path.open('rb') as source:
        digest = hashlib.sha256()
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest().upper()
