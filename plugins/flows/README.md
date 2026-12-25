# qodalis-cli-server-plugin-flows

Flows for Qodalis CLI servers: definitions (model, expressions, validation) and stores. The entry point comes with the engine.

## Flows from files and code

A flow can live in a file, a folder, a package or code instead of the Console. Such a flow has `origin: code`: its source owns it and the Console
shows it read-only (editing, publishing, deleting or importing over it answers `409 code_flow`; Duplicate makes an editable copy). Files are
`*.flow.yaml`, `*.flow.yml` or `*.flow.json` (one file may hold several flows, separated by `---`); other files are ignored.

```python
CliFlowsBuilder() \
    .add_flow(yaml_text_or_dict) \
    .add_flow_files(["flows/*.flow.yaml"], base_dir=base, mode="code") \
    .add_flow_directory("flows", recursive=True) \
    .add_package_flows("acme_flows_pack", "flows") \
    .add_definition_source(my_source)   # id, title, mode, async load(ctx) -> [{"text" | "definition", "detail"}], optional watch(on_change)
```

- **Settings** (a store install): `definitionFiles`, `definitionDirectory`, `definitionMode` (paths relative to the server data directory); they
  never stop the server (`fail_on_error=False`) and are rebuilt when a setting changes. Another plugin shares a source as the service
  `flows.definitionSources:<id>` (a source, a list, or a function returning either).
- **Mode `code`**: a new flow is created, published and enabled (unless the document says `enabled: false`); a changed document publishes a new
  version with the note `from <file>`, an unchanged one does nothing; a run in flight keeps its version. A flow the source no longer has is
  disabled and marked `missing`; it comes back with the file. A document with an `enabled` key decides the state (`409 code_flow` from the Console).
- **Mode `seed`**: a flow whose name does not exist is imported once as an editable flow; later edits of the file are ignored and a deleted seed is
  not re-created (the names are kept in `seeded.json` of the plugin's state directory with a database store).
- **Errors**: a source loads whole or not at all. At startup a fault stops the plugin unless the source has `fail_on_error=False`. On a reload the
  previous flows stay and the fault is an attention item (`flows.source`), a notification `flows:source:<id>` (resolved by the next good load) and
  the event `flow:source-error`: `Flows: source <id>: <file>: line <n>, column <m>: <message>`.
- `GET /flows/sources`, `POST /flows/sources/{id}/reload` (`flows:admin`), `flows sources [reload <id>]`, MCP `flows_sources`.
- The file sources watch by polling the files' signature every 2 s (like the reports plugin's), then debounce 500 ms.
