"""Shared FastAPI dependencies."""

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, Request
from psycopg import AsyncConnection

from ortopol.config import Settings, get_settings


async def get_conn(request: Request) -> AsyncIterator[AsyncConnection]:
    """A pooled autocommit connection for the duration of one request."""
    async with request.app.state.pool.connection() as conn:
        yield conn


SettingsDep = Annotated[Settings, Depends(get_settings)]
ConnDep = Annotated[AsyncConnection, Depends(get_conn)]
