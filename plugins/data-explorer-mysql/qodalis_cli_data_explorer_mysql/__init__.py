"""Qodalis CLI Data Explorer MySQL plugin — MySQL provider."""

#: The package's icon on the Qodalis Console's plugins page (``CliInstalledPlugin.icon``).
__plugin_icon__ = "🐬"

from .mysql_provider import MysqlDataExplorerProvider

__all__ = ["MysqlDataExplorerProvider"]
