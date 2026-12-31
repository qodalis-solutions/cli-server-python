"""The sentences a person (or the model) reads that the spec does not give (the shared vectors file lists the ones the ports must repeat)."""

from __future__ import annotations

SENTENCES = {
    "unknownTool": "Unknown tool",
    "notAnObject": "Invalid arguments: the arguments of a call must be an object",
    "duplicate": "Duplicate call id: the call was not run.",
    "declined": "The person declined this call.",
    "stopped": "The turn was stopped before the call ran.",
    "superseded": "The person wrote again before this call was decided; it did not run.",
    "supersededDecided": "The person wrote again after deciding this call; it did not run.",
    "identityEndedCall": "The session of the person ended before this call ran.",
    "interrupted": "Interrupted before it finished; its outcome is unknown.",
    "restarted": "The server restarted while this ran; check its outcome.",
    "identityEnded": "The session of the person ended. Sign in again, then continue.",
    "interruptedTurn": "The server stopped while this turn ran. Continue to go on.",
    "budgetUser": "You have used your daily limit of assistant tokens. It resets at midnight UTC.",
    "budgetServer": "The monthly limit of assistant tokens of this server is used up.",
    "auth": "The model provider rejected the credentials of the assistant. Ask an administrator to check the connection.",
    "contextTooLong": "The conversation is too long for the model.",
    "unavailable": "The model provider is not available right now. Try again in a moment.",
    "timeout": "The model provider did not answer in time.",
    "noEnd": "The model provider ended its answer without saying why.",
    "providerError": "The model provider reported an error.",
    "noAnswer": "The model returned no answer. Ask again or rephrase the request.",
    "writeAnswer": "Your last step had no answer and no tool call. If the tool you need is not in your list, call tools_search with its name now. Otherwise call the tool, or write the answer for the person.",
    "toolLoaded": "The tool {name} was not in your list; it is now. Call it again.",
    "repeatedCall": "You already made this exact call in this turn and it failed with: {error}. Change the arguments, use another tool, or tell the person what is missing.",
    "refused": "The model declined to answer.",
    "internal": "The assistant failed unexpectedly.",
    "notConfigured": "The assistant is not configured.",
}
