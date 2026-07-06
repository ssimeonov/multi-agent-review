"""Allow ``python -m multi_agent_review`` invocation."""

from __future__ import annotations

import sys

from .cli import main

sys.exit(main())
