# qodalis-cli-server-abstractions

Zero-dependency base types for writing [Qodalis CLI](https://cli.qodalis.com/docs) server plugins in Python.

[![PyPI](https://img.shields.io/pypi/v/qodalis-cli-server-abstractions)](https://pypi.org/project/qodalis-cli-server-abstractions/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/qodalis-solutions/cli-server-python/blob/main/LICENSE)

Depend on this package from a plugin (command processors, modules, jobs, data explorer providers) without pulling in FastAPI, uvicorn or websockets. The server, [`qodalis-cli-server`](https://pypi.org/project/qodalis-cli-server/), re-exports the same types.

## Install

```bash
pip install qodalis-cli-server-abstractions
```

`guarded_fetch` (guarded outgoing HTTP) needs an HTTP client, which this package does not pull in: `pip install "qodalis-cli-server-abstractions[http]"` (the server and the messaging plugin already depend on `httpx`).

## Example

```python
from qodalis_cli_server_abstractions import (
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliModule,
    CliProcessCommand,
)


class GreetCommandProcessor(CliCommandProcessor):
    @property
    def command(self) -> str:
        return "greet"

    @property
    def description(self) -> str:
        return "Greets a user by name"

    @property
    def parameters(self):
        return [CliCommandParameterDescriptor("name", "Name to greet", aliases=["-n"])]

    async def handle_async(self, command: CliProcessCommand, cancellation_event=None) -> str:
        return f"Hello, {command.args.get('name', 'World')}!"


class GreetingsModule(CliModule):
    @property
    def name(self) -> str:
        return "greetings"

    @property
    def version(self) -> str:
        return "1.0.0"

    @property
    def description(self) -> str:
        return "Greeting commands"

    @property
    def processors(self):
        return [GreetCommandProcessor()]
```

Register it on the server with `builder.add_module(GreetingsModule())`; see the [server README](https://github.com/qodalis-solutions/cli-server-python#readme).

## Contents

| Area | Types |
|---|---|
| Processors | `ICliCommandProcessor`, `CliCommandProcessor`, `ICliStreamCommandProcessor`, `is_stream_capable`, `ICliProcessorFilter` |
| Input | `CliProcessCommand`, `ICliCommandParameterDescriptor`, `CliCommandParameterDescriptor`, `split_shell_words`, `join_shell_words`, `quote_shell_word`, `get_positionals`, `get_positional_text` |
| Output v2 | `CliOutput` (what `handle_output(command, out)` writes to), `CliCollectingOutput`, `CliStreamingOutput`, `CliProgress`, `ICliOutputCommandProcessor`, `has_output_method`, `col` (typed columns), `span`, `icon`, `CliPromptUnavailableError`, `CliSessionUnavailableError`, `format_cell`, `downgrade_output`, `downgrade_sequence`, `collect_blocks`, `render_plain_text`, `OUTPUT_VERSION`: the same blocks and plain formatting as the Node and .NET servers (shared test vectors) |
| Paging | `CliPaging` (`parameters()`, `from_command()`), `CliPageRequest` (`skip`, `take`), `DEFAULT_TAKE`, `MAX_TAKE` |
| Modules and metadata | `ICliModule`, `CliModule`, `ICliCommandAuthor`, `CliCommandAuthor`, `DEFAULT_LIBRARY_AUTHOR` |
| Jobs | `ICliJob`, `ICliJobExecutionContext`, `ICliJobLogger`, `CliJobOptions`, `ICliJobStorageProvider`, `JobExecution`, `JobState`, `JobLogEntry` |
| Config providers | `ICliConfigProvider`, `ICliConfigWriter`, `CliConfigSection`, `CliConfigEntry`, `CliConfigValidation`, `CliConfigContext`, `CliConfigCaller`, `cli_config_context`, `has_cli_permission`, `ICliConfigService`, `CliConfigError`, `CliConfigConflictError`, `CliConfigValidationError`, `CliConfigPermissions`, `CLI_CONFIG_CHANGED_EVENT`, `CLI_CONFIG_AUDIT_EVENT` |
| Config settings in code | `CliStoredConfigProvider` (changes kept in its store: the host's store for its id, else its own, option `store` or `set_store(store)`, `own_store`, else the server's default store, else memory; `store` is the one in use), `CliConfigSectionDefinition`, `CliConfigSettingDefinition`, `create_custom_config_provider` (`store` option), `ICliModule.config_providers` |
| Config stores | `ICliConfigStore` (`read`, `write`, optional `describe()` and `ready`, awaited by the server's `config.ready()`; each provider may have its own, one store may serve several), `CliConfigStoredSection`, `InMemoryConfigStore` (source `runtime`), `JsonFileConfigStore` (source `file`, mode 0600; `section="qcli"` keeps the settings in a section of the app's own JSON settings file, nested `app.qcli` or `app:qcli`, the rest of the file kept as it is), `cli_config_store_ready`; `describe()` says where they keep the settings |
| Where settings come from | `CliConfigStoreDescription` (`kind` `memory`, `file`, `database`, `redis` or `custom`), `describe_cli_config_store` (`custom` for a store without `describe()`), `describe_cli_config_store_line` (the `Default store:` line), `describe_cli_config_store_name` (a store in `config list`: `Redis (cache:6379/0, prefix qcli:config)`), `CliConfigProviderStorage`, `cli_config_store_storage`, `ICliConfigService.describe_default_store` |
| Config values | `validate_cli_config_value`, `parse_cli_config_input`, `parse_cli_config_duration`, `format_cli_config_duration`, `infer_cli_config_entry_type` |
| Plugin dependencies | `CliPluginEntryInfo` (`requires`, `optional`, `requires_capability`, `provides`), `CliPluginInfo` (`context.plugin(id)`), `normalize_plugin_version`, `parse_plugin_version`, `compare_plugin_versions` (`1.0.0b35` -> `1.0.0-beta.35`, semver precedence), `parse_plugin_version_range`, `satisfies_plugin_version_range` (`*`, `>=1.2 <2`, `^1.2`, `~1.2`, `1.2.3`, `1.2`; a comparator without a prerelease tag compares the release only), `normalize_plugin_dependencies` (declarations merged field by field, the entry over the record), `plugin_id_of_package`, `resolve_plugin_dependencies` (the load order: static check, cycles, effective order, stable topological sort), `plugin_dependencies_at_load`, `plugin_dependency_message`, `plugin_dependency_problems`, `blocking_plugin_dependencies` (the hard ones not ok: never an optional one): pure, the same as on the Node and .NET servers (shared test vectors) |
| Permission aliases | `canonical_cli_permission`, `equivalent_cli_permissions`, `with_cli_permission_aliases`, `CONSOLE_INSTALL_PERMISSION` (`console:install`), `DASHBOARD_INSTALL_PERMISSION` (`dashboard:install`, its old name): the two are the same permission wherever one is checked or granted (`has_cli_permission`, `dashboard:*` / `console:*`) |
| Console pages | module `qodalis_cli_server_abstractions.console_modules`: `find_console_module`, `console_module_page`, `console_module_identity`, `module_page_of`, `official_console_module_id`, `console_module_package_names` (`@qodalis/console-module-<id>`, then its old name `@qodalis/cli-dashboard-module-<id>`), `ConsoleModulePage`. The old module `dashboard_modules` and its names (`find_dashboard_module`, `DashboardModulePage`, ...) still work |
| Data explorer | `IDataExplorerProvider`, `DataExplorerProviderOptions`, `DataExplorerExecutionContext`, `DataExplorerResult`, `DataExplorerLanguage`, `DataExplorerOutputFormat`, `DataExplorerTemplate`, `DataExplorerParameterDescriptor`, schema types, `DataExplorerDialect` (`postgres`, `mssql`, `mysql`, `sqlite`: the optional `dialect` of a source's options) |
| SQL parameters | `bind_named_parameters(query, parameters, style)` (`BoundSqlQuery(sql, values)`): `@name` parameters of a SQL query bound for a driver: `"dollar"` (`$1`, Postgres: asyncpg), `"question"` (`?`), `"named"` (`@name` kept, `values` by name; SQL Server, SQLite), and the Python drivers' `"format"` (`%s`, aiomysql: MySQL rules) and `"pyformat"` (`%(name)s`, pymssql: SQL Server rules; both double literal `%`). Skips strings, quoted names and comments; `@@x` stays; arrays expand (empty: `NULL`); raises `MissingParameterError` (`code == "missing_parameter"`) for a name without a value. `has_parameters(parameters)`: whether there is anything to bind (a query without parameters, or with a positional list, is not rewritten) |
| Data explorer service | `ICliDataExplorerService`, `DATA_EXPLORER_SERVICE` (`"data-explorer"`), `CliDataExplorerSource`, `CliDataExplorerRequest`: what the server shares with plugins (`context.services.get("data-explorer")`): `sources()`, `schema(name)`, read-only `execute(request)` through the API's executor (policy, read-only check, masking, row cap, audit with `origin`), `can_query(caller, source)`. See the [data explorer plugin](../../plugins/data-explorer/README.md#plugins-the-data-explorer-service) |

### Processor properties

| Property | Type | Default | Description |
|---|---|---|---|
| `command` | `str` | abstract | Name users type |
| `description` | `str` | abstract | Help text |
| `handle_async(command, cancellation_event=None)` | method | abstract | Runs the command, returns text |
| `handle_output(command, out)` | optional method | none | Writes output v2 blocks to `out` (`CliOutput`); first on every path; `CliCommandProcessor` derives `handle_async` from it |
| `handle_structured_async(command, cancellation_event=None)` | method | falls back to `handle_async` | Return a structured server response |
| `parameters` | `list \| None` | `None` | Declared parameters (help, autocompletion, MCP schemas) |
| `processors` | `list \| None` | `None` | Sub-commands |
| `allow_unlisted_commands` | `bool \| None` | `None` | Accept sub-commands not in `processors` |
| `value_required` | `bool \| None` | `None` | Whether a positional value is required |
| `required_permissions` | `list[str] \| None` | `None` | Enforced when the users plugin protects the server |
| `version` | `str` | `"1.0.0"` | Processor version |
| `author` | `ICliCommandAuthor` | `DEFAULT_LIBRARY_AUTHOR` | Author metadata |

## Config providers

The server's configuration is read and changed through providers (the Qodalis Console's Config page, the server's
`config` command and the `config_*` MCP tools). A plugin brings its settings like this:

```python
from qodalis_cli_server_abstractions import CliModule
from qodalis_cli_server_abstractions.config import (
    CliConfigSectionDefinition, CliConfigSettingDefinition, CliConfigValidation, CliStoredConfigProvider,
)

settings = CliStoredConfigProvider(id="weather", title="Weather", sections=[
    CliConfigSectionDefinition(id="api", settings=[
        CliConfigSettingDefinition(key="units", type="enum", default="metric",
                                   validation=CliConfigValidation(options=["metric", "imperial"]),
                                   apply=lambda v: setattr(client, "units", v)),
        CliConfigSettingDefinition(key="apiKey", type="secret", apply=client.set_key),
        CliConfigSettingDefinition(key="cacheFor", type="duration", default="10m",
                                   validation=CliConfigValidation(min=60_000)),
    ]),
])


class WeatherModule(CliModule):
    ...

    @property
    def config_providers(self):
        return [settings]
```

Secrets are never returned by the server (only `isSet`); `None` resets a setting to its default. The JSON, the
validation rules, permissions, audit and events are described in the
[server README](https://github.com/qodalis-solutions/cli-server-python#config-providers).

## License

MIT
