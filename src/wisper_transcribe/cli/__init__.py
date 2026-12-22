"""The ``wisper`` command line.

Each module registers its commands on ``main`` when imported.
"""
from ._root import main  # first: sets up UTF-8 output before other imports

from . import (  # noqa: F401  (imported to register their commands)
    campaign_cmds,
    config_cmds,
    db_cmds,
    llm_cmds,
    record_cmds,
    search_cmd,
    server_cmd,
    setup_cmd,
    speaker_cmds,
    storage_cmds,
    transcribe_cmd,
    transcript_cmds,
)

__all__ = ["main"]
