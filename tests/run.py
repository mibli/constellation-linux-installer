"""Run offline tests with output and installer diagnostics buffered on failure."""

from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from constellation_installer.terminal import console  # noqa: E402


class BufferedLogStream:
    """Resolve stderr at write time so unittest can capture existing handlers."""

    def write(self, text):
        return sys.stderr.write(text)

    def flush(self):
        sys.stderr.flush()


def main():
    suite = unittest.defaultTestLoader.discover(str(ROOT/'tests'))
    previous = console.setStream(BufferedLogStream())
    try:
        result = unittest.TextTestRunner(verbosity=2, buffer=True).run(suite)
        return 0 if result.wasSuccessful() else 1
    finally:
        console.setStream(previous)


if __name__ == '__main__':
    sys.exit(main())
