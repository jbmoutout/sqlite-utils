from typing import Dict, List, Union

import click
import pluggy
import sqlite3
from . import hookspecs
from .ports import ConnectionPreparer, CommandRegistrar

pm: pluggy.PluginManager = pluggy.PluginManager("sqlite_utils")
pm.add_hookspecs(hookspecs)


class PluginConnectionPreparer:
    """Production adapter: delegates ``prepare_connection`` to registered plugins."""

    def prepare_connection(self, conn: sqlite3.Connection) -> None:
        pm.hook.prepare_connection(conn=conn)


class NoopConnectionPreparer:
    """Test/no-op adapter: does nothing when preparing a connection."""

    def prepare_connection(self, conn: sqlite3.Connection) -> None:
        pass


class PluginCommandRegistrar:
    """Production adapter: delegates ``register_commands`` to registered plugins."""

    def register_commands(self, cli: click.Group) -> None:
        pm.hook.register_commands(cli=cli)


def default_connection_preparer(execute_plugins: bool) -> ConnectionPreparer:
    if execute_plugins:
        return PluginConnectionPreparer()
    return NoopConnectionPreparer()


def get_plugins() -> List[Dict[str, Union[str, List[str]]]]:
    plugins: List[Dict[str, Union[str, List[str]]]] = []
    plugin_to_distinfo = dict(pm.list_plugin_distinfo())
    for plugin in pm.get_plugins():
        hookcallers = pm.get_hookcallers(plugin) or []
        plugin_info: Dict[str, Union[str, List[str]]] = {
            "name": plugin.__name__,
            "hooks": [h.name for h in hookcallers],
        }
        distinfo = plugin_to_distinfo.get(plugin)
        if distinfo:
            plugin_info["version"] = distinfo.version
            plugin_info["name"] = distinfo.project_name
        plugins.append(plugin_info)
    return plugins
