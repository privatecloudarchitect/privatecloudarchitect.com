"""Ctx: the dry-run/execute helper the reconcilers and the effective-policy parity gate share.

A library module only (``from lib._ctx import Ctx``), so validate_live.py stays an entry point that nothing imports.
"""

from __future__ import annotations

from typing import Any


class Ctx:
    """Dry-run/execute helper: ``act`` prints the intended mutation and either runs it (execute) or reports it
    (dry-run). ``p`` is the posture a check runs for (validate_live.py's ``Posture``), or None."""

    def __init__(self, client: Any, execute: bool, posture: Any = None) -> None:
        self.c = client
        self.execute = execute
        self.p = posture

    def act(self, desc: str, fn):
        if not self.execute:
            print(f"  DRY-RUN would: {desc}")
            return None
        print(f"  {desc}")
        return fn()
