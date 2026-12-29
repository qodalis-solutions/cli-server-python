# qodalis-cli-server-plugin-secrets-azure

Azure Key Vault as an external backend of the secrets vault of the [Qodalis server for Python](https://github.com/qodalis-solutions/cli-server-python): the secrets of a vault are attached to a folder of the vault by a **mount**, read at start and on the mount's interval, kept in memory only, and written back unless the mount is read-only.

Plain HTTPS calls with an OAuth2 client credentials token of an app registration (cached and renewed before it expires); no Azure SDK.

## Install

```bash
pip install qodalis-cli-server-plugin-secrets-azure
```

The server loads the plugin through its entry point, or add it in code: `from qodalis_cli_secrets_azure import plugin` and `builder.add_plugin(plugin)`.

## Mount

```bash
secrets mount-add azure/prod --backend azure-key-vault --setting vaultUrl=https://my-vault.vault.azure.net --setting tenantId=<tenant> --setting clientId=<app> --secret clientSecret=@azure-client-secret
```

| Setting | Meaning |
|---|---|
| `vaultUrl` | The address of the Key Vault (required) |
| `tenantId`, `clientId`, `clientSecret` | The app registration (the secret is a managed secret, never returned). It needs get and list on the secrets (set and delete for a writable mount) |
| `separator` | What stands for `/` in a name, `--` by default: `prod--db` appears as `prod/db` |
| `authorityHost`, `scope` | Another sign-in server or scope, for sovereign clouds |

A secret with the content type `application/json` is a `keyvalue` secret, anything else `text`. Messages never hold a client secret or a token.
