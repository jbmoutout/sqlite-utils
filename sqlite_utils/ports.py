import sqlite3
import click
from typing import Protocol


class ConnectionPreparer(Protocol):
    """Port: prepare a SQLite connection for use.

    Called once per ``Database.__init__()``.
    """

    def prepare_connection(self, conn: sqlite3.Connection) -> None: ...


class CommandRegistrar(Protocol):
    """Port: register CLI commands on a Click group.

    Called once at ``cli.py`` module-import time.
    """

    def register_commands(self, cli: click.Group) -> None: ...
