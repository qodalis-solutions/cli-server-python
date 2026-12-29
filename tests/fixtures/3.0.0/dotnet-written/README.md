# Files written by the .NET server

Everything in this folder was **written by cli-server-dotnet at commit `33a6aa8c`** with this server's own code (no hand-built JSON): the generator is
`tests/Qodalis.Cli.Tests/Secrets/ParityFixtureWriter.cs`. Layout and manifest: Node's `src/__tests__/fixtures/README-parity.md` (the `dotnet` field of
`manifest.json` is the writing commit). Demo values only: the master key is 32 bytes of `0x07`, the export passphrase is `demo-passphrase-123`.

Beyond the minimum layout: the store also holds a `keyvalue`, a `json`, a `certificate` and a `file` secret (`manifest.store.types` names the type of each),
and `mounts/mounts.json` holds one mount (`manifest.mounts`). `manifest.connections.connectionString` is the URL form Node composes (as in Node's own manifest);
`connectionStrings.dotnet` is the string this server composes (an ADO.NET string), which the .NET reader checks.

To write them again (explicit; the test is skipped without the variable), from the root of this repository:

```
DOTNET_ROLL_FORWARD=Major QCLI_WRITE_PARITY_FIXTURES=$PWD/tests/Qodalis.Cli.Tests/connections-and-secrets-fixtures/dotnet-written \
  QCLI_FIXTURE_COMMIT=$(git rev-parse --short HEAD) \
  dotnet test tests/Qodalis.Cli.Tests -c Release --filter "FullyQualifiedName~ParityFixtureWriter"
```

Read back by `SecretsDotnetWrittenTests` (and by Node's `secrets-parity-read.test.ts` once copied to `src/__tests__/fixtures/dotnet-written/`).
