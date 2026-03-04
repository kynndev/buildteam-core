"""
conftest.py — Shared pytest configuration for buildteam tests.

Sets up sys.path and installs minimal module stubs that ALL test files need.
Individual test files can override specific modules for their own purposes.
"""

import os
import sys
import types
from unittest.mock import MagicMock

# ---------------------------------------------------------------------------
# 1. sys.path — ensure the bridge directory is importable
# ---------------------------------------------------------------------------
_BRIDGE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _BRIDGE_DIR not in sys.path:
    sys.path.insert(0, _BRIDGE_DIR)

# ---------------------------------------------------------------------------
# 2. Stub heavy third-party modules that bot files import at module level.
#    Use setdefault so real installs aren't overwritten if available.
# ---------------------------------------------------------------------------

# Telegram
for mod_name in ("telegram", "telegram.ext", "telegram.constants", "telegram.error"):
    sys.modules.setdefault(mod_name, MagicMock())

# Google generativeai
sys.modules.setdefault("google", MagicMock())
sys.modules.setdefault("google.generativeai", MagicMock())

# OpenAI
sys.modules.setdefault("openai", MagicMock())

# dotenv
_dotenv = types.ModuleType("dotenv")
_dotenv.load_dotenv = MagicMock()
sys.modules.setdefault("dotenv", _dotenv)
