# qodalis-cli-server-plugin-secrets-hashicorp

HashiCorp Vault as an external backend of the secrets vault of the [Qodalis server for Python](https://github.com/qodalis-solutions/cli-server-python): a KV secrets engine (version 2, or 1) is attached to a folder of the vault by a **mount**. Its secrets appear there (read at start and on the mount's interval), are kept in memory only, and can be written back unless the mount is read-only.

## Install

```bash
pip install qodalis-cli-server-plugin-secrets-hashicorp
```

The server loads the plugin through its entry point, or add it in code: `builder.add_plugin(plugin)` with `from qodalis_cli_secrets_hashicorp import plugin`.

## Mount

```bash
secrets mount-add vault/prod --backend hashicorp-vault --setting address=https://vault.example.com:8200 --secret token=@vault-token
```

| Setting | Meaning |
|---|---|
| `address` | The Vault server (required) |
| `namespace` | A Vault Enterprise namespace |
| `mountPath` | Where the KV engine is mounted (`secret`) |
| `kvVersion` | `2` (versioned, default) or `1` |
| `pathPrefix` | Only this folder of the engine appears under the mount |
| `auth` | `token` (default) or `approle` |
| `token` | The token (kept as a managed secret, never returned) |
| `roleId`, `secretId`, `approleMount` | The AppRole (the token of a login is replaced at 70% of its lease and after a 403) |
| `caCert`, `skipTlsVerify` | A private CA, or no verification (test servers only) |

A map with the one key `value` is a `text` secret, any other map a `keyvalue` secret. Messages never hold a token or a secret id.
