"""Entry point: python -m matter_watchdog --help"""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
