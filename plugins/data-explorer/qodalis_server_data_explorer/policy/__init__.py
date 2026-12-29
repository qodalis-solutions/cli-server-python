"""The data explorer policy, split by responsibility.  Import from ``qodalis_server_data_explorer.data_explorer_policy``.

Bottom to top: ``patterns`` (the linear wildcard matcher and the compiled patterns), ``limits`` (the length bound, the
rate limiter, shared messages), ``sql_lists`` (every keyword and function list, as data), ``sql_lexer`` (tokens and
readings); ``sql_read_only``, ``sql_objects``, ``sql_masks``, ``sql_statements`` (SQL), ``mongo_policy``,
``elasticsearch_policy``, ``redis_policy``, ``results`` (masking results, listings, schemas, name case); ``checks`` (the
checks by language).
"""
