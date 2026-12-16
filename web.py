#!/usr/bin/env python3
"""Compatibility shim — the panel now lives in the pulse package."""
from pulse.web import app, main  # noqa: F401

if __name__ == "__main__":
    main()
