# qodalis-cli-server-plugin-messaging-fcm

Firebase Cloud Messaging (HTTP v1) push provider for the Qodalis CLI server messaging plugin. Install it next to
`qodalis-cli-server-plugin-messaging`; the plugin finds it through the entry point group `qodalis_cli.messaging.providers`.

Setting `serviceAccount` (secret): the JSON text of the service account key. A file path is accepted only for a provider made
in code (`allow_files`), never from stored settings. Optional `baseUrl` (default `https://fcm.googleapis.com`) and `tokenUrl`
(default: the key's `token_uri`) override the endpoints, for tests.

The provider signs an RS256 assertion with the key (no google-auth dependency), caches the OAuth token until a minute before
it expires and sends one `messages:send` request per device token. Dead tokens (`UNREGISTERED`, an invalid token) come back as
`invalid_addresses`.

Attachments are not supported (a push carries no files): a send with attachments to a `push` channel served only by this provider fails with `attachments_unsupported`.
