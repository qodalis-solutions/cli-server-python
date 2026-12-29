# qodalis-cli-server-plugin-secrets-aws

AWS Secrets Manager as an external backend of the secrets vault of the [Qodalis server for Python](https://github.com/qodalis-solutions/cli-server-python): the secrets of an account and region are attached to a folder of the vault by a **mount**, read at start and on the mount's interval, kept in memory only, and written back unless the mount is read-only.

Plain HTTPS calls signed with AWS Signature Version 4 by this package (no AWS SDK, no `boto3`).

## Install

```bash
pip install qodalis-cli-server-plugin-secrets-aws
```

The server loads the plugin through its entry point, or add it in code: `from qodalis_cli_secrets_aws import plugin` and `builder.add_plugin(plugin)`.

## Mount

```bash
secrets mount-add aws/prod --backend aws-secrets-manager --setting region=eu-north-1 --setting accessKeyId=AKIA... --secret secretAccessKey=@aws-secret
```

| Setting | Meaning |
|---|---|
| `region` | The AWS region (required) |
| `accessKeyId`, `secretAccessKey`, `sessionToken` | The credentials (managed secrets, never returned). Without them: `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and `AWS_SESSION_TOKEN` of the server |
| `namePrefix` | Only the secrets whose name starts with this appear, the prefix dropped from their names |
| `endpoint` | A VPC endpoint or LocalStack |

A JSON object is a `keyvalue` secret, a binary secret a `file`, anything else `text`. Throttling is retried up to four times; messages never hold a key.
