"""Module entry point for `python3 -m sortie_kit`."""
import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
