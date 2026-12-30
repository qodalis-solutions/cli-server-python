# qodalis-server-plugin-ai

The core of the AI assistant for the Qodalis Python server: the contract of a model provider, the registry the provider plugins join through the plugin
service `ai`, the conversation stores (memory, or a database of the databases plugin: tables `QdAiConversations`, `QdAiMessages`, `QdAiApprovals`,
`QdAiEvents`, `QdAiUsage`), the rules for approvals and tool lists, and the turn: the assistant calls the server's tools in process, as the person it
talks to, and asks first before a change. The HTTP API and the real providers come with later releases.

The data of a conversation is the same as the Node server's: both read each other's rows.
