# Files written by the Node server

Everything in this folder was **written by cli-server-node at commit `4f93a08e`** (not by this server), with the throwaway script
[`generate-node-written.ts`](generate-node-written.ts); `manifest.json` is what Node itself read back from those files (it is the expectation of
`tests/test_node_written_files.py`). Demo values only: the master key is 32 bytes of `0x07`, the export passphrase is `demo-passphrase-123`.

| Path | What it is |
|---|---|
| `store/secrets.json` | a file secrets store: a text secret, a login secret with two versions, an environment record (`demo/db@prod`), a folder with rules |
| `export/secrets-export.qcli` | the export file of that store (with the history), sealed with the passphrase |
| `journal-writing/secrets.json`, `journal-deleting/secrets.json` | a folder rename cut in the phase `writing` and one in the phase `deleting` (`$rename-journal`) |
| `connections/connections.json` + `connections/secrets.json` | a stored connection (`main-db`, postgres) and its managed secret `connection:main-db:password` |
| `secrets-usage.json` | the counters of the use of two secrets |

To write them again: see the header of the script (an export of Node at that commit in a temporary folder outside both repositories, its abstractions built there).
