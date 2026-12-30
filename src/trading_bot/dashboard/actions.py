"""The one thing the page can start: AI notes on news. Nothing here can trade.

The notes run as their own process, which reads the keys from .env itself, so
the page still holds no broker or AI keys. The command is fixed; no text from
the page goes into it. Do not add other commands.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from ..config import PROJECT_ROOT

TIMEOUT_SECONDS = 900


def run_research(config: Path) -> tuple[bool, str]:
    """(worked, message). Waits for it to finish. The spending limits apply as usual."""
    command = [sys.executable, "-m", "trading_bot", "--config", str(config.resolve()), "research"]
    try:
        done = subprocess.run(
            command, cwd=PROJECT_ROOT, stdin=subprocess.DEVNULL, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return False, "The AI took too long, so it was stopped."
    lines = (done.stdout if done.returncode == 0 else done.stderr).strip().splitlines()
    if done.returncode == 0:
        return True, lines[-1] if lines else "Finished."
    if done.returncode in (2, 5) and lines:
        return False, lines[-1]
    return False, "It stopped unexpectedly. Run the research command in a terminal for details."
