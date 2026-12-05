"""CLI движка событий МСП."""

import sys

from engine.provider import configure
from engine.scheduler import main

if __name__ == "__main__":
    # Archive replay deliberately clears LLM_URL to use offline extraction.
    if sys.argv[1:2] in (["once"], ["watch"]) and "--input" not in sys.argv:
        configure()
    raise SystemExit(main())
