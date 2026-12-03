# qodalis-cli-server-plugin-aws (Python)

AWS cloud resource management plugin for [Qodalis CLI Server (Python)](https://github.com/qodalis-solutions/cli-server-python). Provides commands for managing S3, EC2, Lambda, CloudWatch, SNS, SQS, IAM, DynamoDB, and ECS resources directly from the CLI.

## Install

```bash
pip install qodalis-cli-server-plugin-aws
```

## Quick Start

```python
from qodalis_cli import create_cli_server
from qodalis_cli_aws import AwsModule

def configure(builder):
    builder.add_module(AwsModule())

app = create_cli_server(configure=configure)
```

## Authentication

The plugin supports the full AWS credential chain:

1. **CLI configure command**: `aws configure set --key <key> --secret <secret> --region <region>`
2. **Environment variables**: `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_REGION`
3. **AWS profiles**: `aws configure set --profile <name>`
4. **IAM roles**: Automatic when running on EC2/ECS/Lambda

Check connectivity: `aws status`

## Commands

`aws` alone, or a service alone (`aws s3`, `aws ec2`, ...), lists its sub-commands.

### Configuration

| Command | Description |
|---------|-------------|
| `aws configure set` | Set AWS credentials and region |
| `aws configure get` | Show current configuration (secrets masked) |
| `aws configure profiles` | List available AWS profiles |
| `aws status` | Test connectivity via STS GetCallerIdentity |

### S3

| Command | Description |
|---------|-------------|
| `aws s3 ls [bucket]` | List buckets or objects in a bucket |
| `aws s3 cp <source> <dest>` | Copy objects between S3 locations |
| `aws s3 rm <path>` | Delete an object (asks first; `--yes` to skip, `--dry-run` to preview) |
| `aws s3 mb <name>` | Create a bucket |
| `aws s3 rb <name>` | Delete a bucket (asks first; `--yes` to skip, `--dry-run` to preview) |
| `aws s3 presign <path>` | Generate a pre-signed URL |

### EC2

| Command | Description |
|---------|-------------|
| `aws ec2 list` | List EC2 instances |
| `aws ec2 describe <id>` | Describe an instance |
| `aws ec2 start <id>` | Start an instance |
| `aws ec2 stop <id>` | Stop an instance (asks first; `--yes` to skip, `--dry-run` to preview) |
| `aws ec2 reboot <id>` | Reboot an instance (supports `--dry-run`) |
| `aws ec2 sg list` | List security groups |

### Lambda

| Command | Description |
|---------|-------------|
| `aws lambda list` | List Lambda functions |
| `aws lambda invoke <name>` | Invoke a function (supports `--payload`) |
| `aws lambda logs <name>` | View recent function logs |

### CloudWatch

| Command | Description |
|---------|-------------|
| `aws cloudwatch alarms` | List CloudWatch alarms |
| `aws cloudwatch logs <group>` | Fetch log events from a log group |
| `aws cloudwatch metrics <namespace>` | List metrics for a namespace |

### SNS

| Command | Description |
|---------|-------------|
| `aws sns topics` | List SNS topics |
| `aws sns publish <arn> --message <msg>` | Publish a message to a topic |
| `aws sns subscriptions [arn]` | List subscriptions |

### SQS

| Command | Description |
|---------|-------------|
| `aws sqs list` | List SQS queues |
| `aws sqs send <url> --message <msg>` | Send a message to a queue |
| `aws sqs receive <url>` | Receive messages (supports `--max`, `--output json`) |
| `aws sqs purge <url>` | Purge a queue (asks first; `--yes` to skip, `--dry-run` to preview) |

### IAM

| Command | Description |
|---------|-------------|
| `aws iam users` | List IAM users |
| `aws iam roles` | List IAM roles |
| `aws iam policies` | List customer-managed policies |

### DynamoDB

| Command | Description |
|---------|-------------|
| `aws dynamodb tables` | List DynamoDB tables |
| `aws dynamodb describe <table>` | Describe a table |
| `aws dynamodb scan <table>` | Scan items (supports `--limit`) |
| `aws dynamodb query <table> --key <expr>` | Query items |

### ECS

| Command | Description |
|---------|-------------|
| `aws ecs clusters` | List ECS clusters |
| `aws ecs services <cluster>` | List services in a cluster |
| `aws ecs tasks <cluster>` | List tasks in a cluster |

## Common Parameters

| Parameter | Alias | Description |
|-----------|-------|-------------|
| `--region` | `-r` | Override the AWS region for this command |
| `--output` | `-o` | Output format: `table` (default), `json`, or `text` |
| `--dry-run` | | Preview destructive operations without executing |
| `--yes` | `-y` | Run a destructive command without asking (`s3 rm`, `s3 rb`, `ec2 stop`, `sqs purge`) |

## Output

The commands write output v2 (`handle_output`; a v1 client gets the same output as plain blocks):

- **Typed tables** for resource lists: sizes in bytes (S3 objects, Lambda memory), dates as ISO dates, counts as
  numbers, states as coloured statuses (EC2 `running` green, `pending`/`stopping` amber, `stopped` grey, `terminated`
  red; ECS, CloudWatch alarm and DynamoDB table statuses alike). A row opens its detail command where there is one
  (`aws ec2 list` -> `aws ec2 describe <id>`, `aws dynamodb tables` -> `aws dynamodb describe <table>`, ...).
- **Key-value** for single resources (`aws ec2 describe`, `aws dynamodb describe`), with actions (Start, Stop,
  Reboot, Scan).
- **Progress** while an AWS call runs; errors as `Error: <message>` (exit code 1).
- **JSON** for DynamoDB items (`scan`, `query`) and the Lambda result (`invoke`).
- `--output json` prints the SDK objects as before (dates as ISO 8601 strings), `--output text` the tab-separated
  rows (or the plain list) as before.

Destructive commands (`aws s3 rm`, `aws s3 rb`, `aws ec2 stop`, `aws sqs purge`) ask first:

```text
$ aws s3 rm s3://reports/2026-11.csv
Delete s3://reports/2026-11.csv? (y/N) n
Not deleted.
```

`--yes` (`-y`) answers yes. Without it, a request that cannot answer (`/execute`, MCP, scripts) fails with
`This command needs an answer (Delete s3://reports/2026-11.csv?). Run it in an interactive terminal, or pass --yes`.

## Dependencies

This plugin uses boto3, the AWS SDK for Python:

- `boto3>=1.34.0`

boto3 uses the standard AWS credential chain automatically, including environment variables, shared credentials file (`~/.aws/credentials`), and instance profile metadata.

## Terminal commands

The commands are listed under [Commands](#commands). Permissions, enforced on a protected server (the users plugin)
along the command chain and added to the permission catalog by `add_module` (`AwsModule.permissions`, group `AWS`):

| Permission | Commands |
|---|---|
| `aws:read` | Every `aws` command (the root needs it) |
| `aws:write` (with `aws:read`) | `aws configure set`, `aws s3 cp`, `aws s3 rm`, `aws s3 mb`, `aws s3 rb`, `aws ec2 start`, `aws ec2 stop`, `aws ec2 reboot`, `aws lambda invoke`, `aws sqs send`, `aws sqs purge`, `aws sns publish` |

```text
$ aws s3 rm s3://reports/2026-11.csv      (signed in with aws:read only)
forbidden: missing permission aws:write
```

## Install from the Console

Installable at runtime from the server plugin store (the Console's Plugins → Store, or
`admin plugins install aws`; it loads at the next start), or in code through the same entry, its options the
defaults of the settings below (a saved setting overrides them):

```python
from qodalis_cli_aws import plugin as aws

builder.add_plugin(aws, {...})
```

Entry point `aws = "qodalis_cli_aws.plugin:create_plugin"` (group `qodalis_cli.plugins`), load order 50. Its settings
(provider `aws`, section `settings`; `config set aws.settings.<key> <value>`, then a restart):

| Setting | Type | Default | |
|---|---|---|---|
| `region` | string |  | e.g. eu-north-1; empty: the default chain |
| `profile` | string |  | A profile of the shared AWS config; empty: none |
| `accessKeyId` | secret |  | Empty: the AWS default credential chain |
| `secretAccessKey` | secret |  | Secret access key |

## License

MIT
