"""PyInstaller entry point (absolute import so it works as __main__)."""

import sys

from jarvis.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
