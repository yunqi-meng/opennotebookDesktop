"""Portable worker bootstrap.

Invoked by the launcher as `python portable_worker.py` with cwd=app and the
ON_APP / SURREAL_* / OPEN_NOTEBOOK_* environment variables already set. Using
a script file avoids all command-line quoting issues with the space-containing
install path that an inline `python -c "..."` would hit under Start-Process.
"""
import os
import sys

sys.path.insert(0, os.environ["ON_APP"])

sys.argv = [
    "surreal-commands-worker",
    "--import-modules",
    "commands",
    "--max-tasks",
    os.environ.get("OPEN_NOTEBOOK_WORKER_MAX_TASKS", "5"),
]

from surreal_commands.cli.worker import main

if __name__ == "__main__":
    main()
