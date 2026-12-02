"""Qodalis CLI Data Explorer MSSQL plugin — MS SQL Server provider."""

#: The package's icon on the Qodalis Console's plugins page (``CliInstalledPlugin.icon``).
__plugin_icon__ = "🗃️"

from .mssql_provider import MssqlDataExplorerProvider

__all__ = ["MssqlDataExplorerProvider"]
