#!/usr/bin/env python3
"""
Compat shim — delegates to the e2e_streaming package.

The real module was moved to e2e_streaming/ (underscore) for Python importability.
This shim maintains backward compatibility for:
    python3 e2e-streaming/e2e-streaming.py [args...]
"""
import os
import sys

# Add parent dir so e2e_streaming package is importable
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from e2e_streaming.__main__ import main

sys.exit(main())
