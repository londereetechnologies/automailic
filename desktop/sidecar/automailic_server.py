"""Entry point of the frozen server bundled with the desktop app (see build.py)."""

import multiprocessing
import os

# logfire (a pydantic-ai dependency Automailic doesn't use) registers a pydantic plugin that
# reads pydantic's source code when it loads, and a frozen app ships only bytecode. Turn just
# that plugin off; without it the server crashes on startup.
os.environ.setdefault("PYDANTIC_DISABLE_PLUGINS", "logfire-plugin")

from automailic.cli import main  # noqa: E402

if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
