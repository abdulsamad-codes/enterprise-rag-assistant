"""The addresses that say whether the service is running and ready."""

import sqlite3
from collections.abc import Callable
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse


def health_router(
    get_index: Callable, database: str | None, log_working: Callable[[], bool]
) -> APIRouter:
    """Build the health addresses. No database means the corpus was handed in by the caller."""
    router = APIRouter()

    @router.get("/health/live")
    async def live():
        """Say that the process is running, so a supervisor knows when to restart it.

        It reads nothing: a restart cannot repair a lost database. Being async, it needs no
        worker thread and still answers when all of them are taken.
        """
        return {"status": "ok"}

    # /health came first and keeps its meaning for whatever already calls it.
    @router.get("/health")
    @router.get("/health/ready")
    def ready():
        try:
            get_index()
            # Without a file there is no loss that health could report.
            if database is not None:
                probe_store(database)
            # Every sign-in and question is refused while the log cannot be written.
            if not log_working():
                raise ValueError("The audit log cannot be written")
        except (HTTPException, OSError, sqlite3.Error, ValueError):
            # Nothing from the probe reaches the caller: a driver message quotes the path,
            # and there is no guarantee of what a path holds.
            return JSONResponse(status_code=503, content={"status": "unavailable"})
        return {"status": "ok"}

    return router


def probe_store(database: str) -> None:
    """Read the chunk store directly, so health does not depend on the loaded index.

    The index keeps answering from memory for a short time after the store is lost, so
    asking it alone would report a deleted database as ok until that time runs out.
    """
    # Read-only, and deliberately not through ChunkStore: its constructor runs
    # CREATE TABLE IF NOT EXISTS, so opening a deleted path would CREATE an empty
    # database. Health would then report the empty store it had just made and hide the
    # loss for good. Read-only mode also refuses to open a missing file, which is the
    # check for existence, without a separate race-prone test for it.
    uri = Path(database).resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    try:
        # A real read. SQLite validates lazily, so a damaged file opens without
        # complaint and only a query finds the damage; asking whether the path exists
        # would call a corrupt database healthy.
        row = connection.execute("SELECT COUNT(*) FROM chunks").fetchone()
    finally:
        connection.close()
    if not row[0]:
        # An empty store serves nothing, and the index already refuses one. Reporting it
        # as healthy would make the two endpoints disagree about the same database.
        raise ValueError("Store is empty")
