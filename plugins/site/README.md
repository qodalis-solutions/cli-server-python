# qodalis-server-plugin-site

Site builder for Qodalis servers (design: `web-cli/docs/superpowers/specs/2026-12-30-site-builder-design.md`).
Work in progress: this package currently holds the document model, `qodalis_server_site.documents`
(`load_catalog`, `normalize_document`, `validate_document`), a re-implementation of the rules of
`@qodalis/site-engine`, proven by the engine's vectors (`tests/fixtures/site/`).

The block catalogue (`catalog.json`) and the engine version it came from (`engine_version.txt`) are copied from the
engine by `scripts/sync-site-engine.py`.
