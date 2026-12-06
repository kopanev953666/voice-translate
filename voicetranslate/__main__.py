"""Entry point: `python -m voicetranslate` (pythonw — без консоли)."""

import sys

from .app import main

if __name__ == "__main__":
    sys.exit(main())
