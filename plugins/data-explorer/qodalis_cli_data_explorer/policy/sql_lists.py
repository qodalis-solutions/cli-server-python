"""Every keyword and function list the SQL checks use, as data.

The honest limit of every list: these checks are best effort over query text, and every list is a
denylist.  The database account's own permissions are the real boundary.
"""

from __future__ import annotations

from typing import Literal

#: What a statement does: reads, or the kind of write.
DataExplorerStatementKind = Literal["read", "insert", "update", "delete", "ddl", "other-write"]

# The words a read-only SQL statement may start with (`SELECT`, `WITH`, `EXPLAIN`, `SHOW`, `DESCRIBE`, `VALUES`, `TABLE`): every other first word writes, changes the session or is not told, and is refused. Used for every dialect but SQL Server.
SQL_READ_STARTS = frozenset(["SELECT", "WITH", "EXPLAIN", "SHOW", "DESCRIBE", "DESC", "VALUES", "TABLE"])
# The words a read of SQL Server may start with. T-SQL knows `SELECT` and `WITH` only: `SHOW`, `DESCRIBE` and `EXPLAIN` start
# a procedure call (`EXEC SHOW`, a procedure of that name runs, verified on SQL Server: "Could not find stored
# procedure 'SHOW'"), `TABLE` and `VALUES` are syntax errors.
SQL_READ_STARTS_MSSQL = frozenset(["SELECT", "WITH"])
# Words a read-only SQL text may not hold anywhere. `COPY`, `CALL`, `EXEC` and `EXECUTE` are not in the list:
# a text that starts with one is refused as not starting with a read, and `EXEC`/`EXECUTE` elsewhere is judged
# by what follows it (see `isExecCall`), so a column or alias called `copy`, `call` or `execute` stays usable.
SQL_WRITE_WORDS = frozenset([
    "INSERT", "UPDATE", "DELETE", "MERGE", "UPSERT", "REPLACE", "CREATE", "ALTER", "DROP", "TRUNCATE", "GRANT",
    "REVOKE", "DENY", "INTO", "LOCK", "VACUUM", "ATTACH", "DETACH", "PRAGMA", "SET",
    # SQL Server runs statements without `;` between them: `SELECT 1 COMMIT ...` would keep what follows
    "COMMIT", "ROLLBACK",
])
# Write keywords that are also read-only functions when a `(` follows (`REPLACE(name, 'a', 'b')`).
SQL_FUNCTION_WORDS = frozenset(["REPLACE", "INSERT"])

# The honest limit of every list below. These checks are best effort over query text: they read the words of a
# statement and refuse the ones known to run SQL text, name objects as strings or reach outside the database.
# A denylist misses what extensions and later versions add. The database account's own permissions are the
# real boundary: a source that must keep data hidden or must never write should use an account that cannot
# read or write it, and treat `readOnly`, `allowedObjects`, `maskColumns` and `dropColumns` as a second layer.

# PostgreSQL functions that run the query text they are given, or read a table, schema, cursor, view or
# statistics object by a name written as a string. The object and column checks read the tables a query names,
# and a string literal names none, so `SELECT query_to_xml('select email from users', ...)` reads `users`
# without the check seeing it (and returns the column as XML text, which no mask touches). Refused on a source
# with `allowedObjects`, `maskColumns` or `dropColumns`. Besides these names, every function whose name starts
# with `crosstab`, `pg_logical_slot_`, `pg_get_wal_`, `pragma_` (SQLite) or `dm_` (SQL Server) is refused.
SQL_QUERY_TEXT_FUNCTIONS_POSTGRES = [
    "query_to_xml", "query_to_xml_and_xmlschema", "query_to_xmlschema",
    "table_to_xml", "table_to_xmlschema", "table_to_xml_and_xmlschema",
    "schema_to_xml", "schema_to_xmlschema", "schema_to_xml_and_xmlschema",
    "database_to_xml", "database_to_xmlschema", "database_to_xml_and_xmlschema",
    "cursor_to_xml", "cursor_to_xmlschema",
    "pg_get_viewdef", "pg_get_functiondef",
    "ts_stat", "ts_rewrite",
    # contrib: tablefunc, xml2, pageinspect
    "crosstab", "crosstab2", "crosstab3", "crosstab4", "connectby", "xpath_table",
    "get_raw_page", "heap_page_items", "heap_page_item_attrs", "bt_page_items", "bt_page_stats", "hash_page_items",
    "gist_page_items", "gin_leafpage_items", "brin_page_items", "page_header", "tuple_data_split",
    "pg_logical_slot_get_changes", "pg_logical_slot_peek_changes",
    "pg_logical_slot_get_binary_changes", "pg_logical_slot_peek_binary_changes",
    # They take an object name or reveal other sessions (attack 5, minors): sizes and files of a hidden table, its definition, its comments, privileges on it,
    # the text of other sessions' queries
    "pg_relation_size", "pg_total_relation_size", "pg_table_size", "pg_indexes_size", "pg_database_size", "pg_tablespace_size", "pg_relation_filepath",
    "pg_relation_filenode", "pg_filenode_relation", "obj_description", "col_description", "shobj_description", "pg_describe_object", "pg_identify_object",
    "pg_identify_object_as_address", "pg_table_is_visible", "pg_type_is_visible", "pg_function_is_visible", "pg_partition_tree", "pg_partition_ancestors",
    "pg_partition_root", "pg_blocking_pids", "pg_safe_snapshot_blocking_pids", "pg_stat_activity", "pg_current_logfile", "format_type",
    # MySQL: other sessions
    "ps_thread_id", "ps_current_thread_id",
    # SQL Server: an object by name or id
    "object_id", "object_name", "object_schema_name", "object_definition", "objectproperty", "objectpropertyex", "col_name", "col_length", "columnproperty",
    "schema_id", "index_col", "indexproperty", "type_id", "type_name",
    # SQL Server: other functions that tell the name, seed or settings of an object, schema, file or database (attack 6)
    "ident_current", "ident_seed", "ident_incr", "schema_name", "file_name", "file_id", "filegroup_name", "fileproperty", "filegroupproperty", "databasepropertyex",
    "fulltextcatalogproperty", "fulltextserviceproperty", "typeproperty", "original_db_name",
    # PostgreSQL: settings and configuration values of the server
    "current_setting", "pg_settings_get",
]

# The PostgreSQL `dblink` family: it runs query text on another connection, outside the transaction and the
# checks of this one. Refused on a source with `allowedObjects`, `maskColumns` or `dropColumns`, and (every
# function starting with `dblink`) on a read-only source.
SQL_DBLINK_FUNCTIONS = [
    "dblink", "dblink_exec", "dblink_open", "dblink_fetch", "dblink_send_query", "dblink_get_result",
    "dblink_connect", "dblink_connect_u", "dblink_disconnect", "dblink_close", "dblink_cancel_query",
]

# SQL Server functions that run query text on a linked server, an OLE DB source or an XML handle, and the
# table-valued functions that return values from statistics, the log and the audit files by object id
# (`sys.dm_db_stats_histogram(OBJECT_ID('users'), 2)` returns up to 200 values of an indexed column). Refused on
# a source with `allowedObjects`, `maskColumns` or `dropColumns` (every function starting with `dm_` too: the
# `sys.dm_db_*` and `sys.dm_exec_*` functions).
SQL_QUERY_TEXT_FUNCTIONS_MSSQL = [
    "openquery", "openrowset", "opendatasource", "openxml",
    "dm_db_stats_histogram", "dm_db_stats_properties",
    "fn_dblog", "fn_dump_dblog", "fn_trace_gettable", "fn_get_audit_file", "fn_xe_file_target_read_file", "fn_virtualfilestats",
]

# The SQL Server procedures that run a string or a cursor over a string, and the OLE automation ones. Matched
# as a name, with no `(` needed, since they are called as `EXEC sp_executesql N'...'` (every name starting with
# `xp_`, the extended procedures such as `xp_cmdshell`, and with `sp_oa`, the OLE automation ones, is refused the same way). Refused on a source with
# `allowedObjects`, `maskColumns` or `dropColumns`, and on a read-only source.
SQL_QUERY_TEXT_PROCEDURES_MSSQL = [
    "sp_executesql", "sp_prepexec", "sp_prepexecrpc", "sp_prepare", "sp_execute", "sp_unprepare",
    "sp_cursoropen", "sp_cursorprepare", "sp_cursorprepexec", "sp_cursorexecute", "sp_execute_external_script",
    "sp_msforeachtable", "sp_msforeachdb",
    "sp_oacreate", "sp_oamethod", "sp_oagetproperty", "sp_oasetproperty", "sp_oadestroy", "sp_oastop", "sp_oageterrorinfo",
]

# PostgreSQL functions that read or write files, large objects and the server itself, and hold a connection
# (`pg_sleep`). A read-only transaction does not stop them. Refused on every read-only source (also every
# function starting with `lo_`, `pg_ls_`, `pg_sleep`, `pg_advisory_`, `pg_try_advisory_` or `pg_background_`).
SQL_OUTSIDE_FUNCTIONS_POSTGRES = [
    "pg_read_file", "pg_read_binary_file", "pg_ls_dir", "pg_stat_file", "lo_import", "lo_export", "lo_get", "pg_file_write",
    "pg_file_rename", "pg_file_unlink", "pg_logdir_ls",
    "pg_ls_logdir", "pg_ls_waldir", "pg_ls_archive_statusdir", "pg_ls_tmpdir", "pg_ls_logicalsnapdir",
    "pg_ls_logicalmapdir", "pg_ls_replslotdir",
    "lo_put", "lo_from_bytea", "lo_open", "lo_close", "lo_truncate", "lo_truncate64", "lo_lseek", "lo_lseek64", "lo_tell",
    "lo_tell64", "loread", "lowrite",
    "pg_reload_conf", "pg_rotate_logfile", "pg_switch_wal", "pg_create_restore_point", "pg_logical_emit_message",
    "pg_promote", "pg_wal_replay_pause", "pg_wal_replay_resume", "pg_backup_start", "pg_backup_stop", "pg_start_backup",
    "pg_stop_backup", "pg_create_physical_replication_slot", "pg_create_logical_replication_slot",
    "pg_drop_replication_slot", "pg_stat_reset", "pg_stat_reset_shared", "pg_stat_statements_reset",
    "pg_sleep", "pg_sleep_for", "pg_sleep_until", "pg_background_launch", "pg_background_result", "pg_background_detach",
    # Not transactional (they take effect inside BEGIN READ ONLY, verified on PostgreSQL 17 as a superuser): statistics resets, WAL records,
    # index maintenance, collation import, replication slots, notifications, snapshots. This list is a DENY-LIST and cannot be complete: the
    # read-only transaction and the database account (no superuser, SELECT only) are the real protection.
    "pg_stat_reset_single_table_counters", "pg_stat_reset_single_function_counters", "pg_stat_reset_slru", "pg_stat_reset_replication_slot",
    "pg_stat_reset_subscription_stats", "pg_stat_reset_backend_stats", "pg_log_backend_memory_contexts", "pg_log_standby_snapshot",
    "brin_summarize_new_values", "brin_summarize_range", "brin_desummarize_range", "gin_clean_pending_list", "pg_import_system_collations",
    "pg_replication_slot_advance", "pg_copy_logical_replication_slot", "pg_copy_physical_replication_slot", "pg_notify", "pg_export_snapshot",
    "txid_current", "pg_current_xact_id", "pg_replication_origin_create", "pg_replication_origin_drop", "pg_replication_origin_advance",
    "pg_replication_origin_session_setup", "pg_replication_origin_xact_setup", "pg_wal_replay_wakeup", "pg_drop_replication_slot",
]

# MySQL functions that read a file of the database host, run a command of the host (the `lib_mysqludf_sys` UDFs),
# or hold a connection (`SLEEP`, `BENCHMARK`). Refused on every read-only source (`INTO OUTFILE` and
# `INTO DUMPFILE` are refused by the `INTO` rule).
SQL_OUTSIDE_FUNCTIONS_MYSQL = ["load_file", "sys_exec", "sys_eval", "sleep", "benchmark"]

# SQLite functions that load code or read and write files and directories of the host (and `ATTACH`, refused as a write word). Refused on every read-only source.
SQL_OUTSIDE_FUNCTIONS_SQLITE = ["load_extension", "readfile", "writefile", "edit", "fsdir", "zipfile"]

# Functions with a side effect that is not a table write: they change a sequence, a session setting, a lock, a
# backend, a large object or another connection, or run text elsewhere. A statement calling one is never a
# plain read (`statementKind` says `other-write`), and a read-only source refuses them (they act outside the
# read-only transaction: `dblink_exec` and `OPENQUERY` on another connection or server, `set_config` with
# `is_local = false` on a pooled connection).
SQL_SIDE_EFFECT_FUNCTIONS = [
    "nextval", "setval", "set_config", "pg_terminate_backend", "pg_cancel_backend",
    "pg_advisory_lock", "pg_advisory_lock_shared", "pg_advisory_xact_lock", "pg_advisory_xact_lock_shared",
    "pg_try_advisory_lock", "pg_try_advisory_lock_shared", "pg_try_advisory_xact_lock", "pg_try_advisory_xact_lock_shared",
    "pg_advisory_unlock", "pg_advisory_unlock_shared", "pg_advisory_unlock_all",
    "lo_create", "lo_creat", "lo_unlink", "get_lock", "release_lock", "release_all_locks", "is_free_lock", "is_used_lock",
    *SQL_DBLINK_FUNCTIONS, "openquery", "openrowset", "opendatasource", "openxml",
]


def _lower_set(*lists):
    return frozenset(name.lower() for names in lists for name in names)
# The lists of functions that run query text, lower-cased (a name is matched in any case): refused because the text they run names objects the checks cannot read.
SQL_QUERY_TEXT_FUNCTION_SET = _lower_set(SQL_QUERY_TEXT_FUNCTIONS_POSTGRES, SQL_DBLINK_FUNCTIONS, SQL_QUERY_TEXT_FUNCTIONS_MSSQL)
# Name prefixes of the query text functions (`crosstab2`, `pg_logical_slot_*`, `dm_*`, `pragma_*`, `xp_*`): refused for the same reason, whatever follows the prefix.
SQL_QUERY_TEXT_FUNCTION_PREFIXES = [
    "crosstab", "pg_logical_slot_", "pg_get_wal_", "pragma_", "dm_", "dblink", "xp_",
    # `pg_stat_get_activity`, `pg_get_viewdef`, `pg_get_serial_sequence`, ..., `has_table_privilege` and its kin, `to_regclass`, `to_regproc`, ...; SQL Server `sp_*`, `fn_*` (`fn_cdc_get_all_changes_*`, `fn_dblog`)
    "pg_stat_get_", "pg_get_", "has_", "to_reg", "sp_", "fn_",
]
# The SQL Server procedures that run text or reach the host, lower-cased: refused as a name, since they are called as `EXEC name 'text'` with no `(`.
SQL_BARE_PROCEDURE_SET = _lower_set(SQL_QUERY_TEXT_PROCEDURES_MSSQL)
# Every function that reaches outside the database or the transaction (files, the server, another connection, locks, sequences, sleeping), lower-cased: refused on a read-only source.
SQL_OUTSIDE_FUNCTION_SET = _lower_set(
    SQL_OUTSIDE_FUNCTIONS_POSTGRES, SQL_OUTSIDE_FUNCTIONS_MYSQL, SQL_OUTSIDE_FUNCTIONS_SQLITE, SQL_SIDE_EFFECT_FUNCTIONS,
)
# Name prefixes of the outside functions (`dblink*`, `lo_*`, `pg_advisory_*`, `pg_ls_*`, `pg_sleep*`, `pg_background_*`, `xp_*`): refused on a read-only source.
SQL_OUTSIDE_FUNCTION_PREFIXES = [
    "dblink", "lo_", "pg_advisory_", "pg_try_advisory_", "pg_ls_", "pg_sleep", "pg_background_", "xp_", "pg_stat_reset", "brin_", "gin_clean", "pg_log_",
    "pg_replication_slot_", "pg_replication_origin_", "pg_copy_",
]

# SQL Server statements that do not run inside a transaction, act on the server or change who the session is
# (`REVERT`, `SETUSER`, `EXECUTE AS` switch the login the later statements run as). Refused on a read-only SQL Server
# source (and when the dialect is not known) in statement position: a column or alias with one of these names
# (`SELECT id, backup FROM t`, `o.restore`, `AS checkpoint`) is no statement and stays usable.
SQL_SERVER_WORDS_MSSQL = frozenset(["SHUTDOWN", "KILL", "DBCC", "RECONFIGURE", "BACKUP", "RESTORE", "USE", "WAITFOR", "CHECKPOINT", "REVERT", "SETUSER"])
# The words MySQL has of them: `USE db` and `KILL` (`USE INDEX (...)` after a table is an index hint, no statement).
SQL_SERVER_WORDS_MYSQL = frozenset(["USE", "KILL"])
# The server words of a dialect that has none (PostgreSQL, SQLite): nothing is refused for being a SQL Server statement.
NO_WORDS = frozenset()

# T-SQL, from the Microsoft list of reserved keywords and checked on a live SQL Server (Azure SQL Edge 15.0, 2026-12-27): a RESERVED word is
# never accepted as an unquoted name (`SELECT 1 AS delete` and `SELECT t.delete` are syntax errors; a name that must be one is
# written `[delete]`, which the lexer reads as a quoted name that never matches a keyword), and after a complete select item or table
# reference a reserved statement word starts the next statement with no `;` (`SELECT 1 x COMMIT`, `SELECT 1 KILL 53`,
# `SELECT 1 SHUTDOWN`, `SELECT 1 DELETE ..t`, `SELECT 1 x USE master` all ran). So on SQL Server (and when the dialect is not known) there is
# no name heuristic for these words: one at the top level after the first token makes the text a write.
#
# `SQL_TSQL_RESERVED_WORDS` is the Microsoft list of every reserved word, minus `DISK`, `DUMP` and `LOAD` (on the list, but a live SQL Server takes them as an alias).
SQL_TSQL_RESERVED_WORDS = frozenset([
    "ADD", "ALL", "ALTER", "AND", "ANY", "AS", "ASC", "AUTHORIZATION", "BACKUP", "BEGIN", "BETWEEN", "BREAK", "BROWSE", "BULK", "BY", "CASCADE",
    "CASE", "CHECK", "CHECKPOINT", "CLOSE", "CLUSTERED", "COALESCE", "COLLATE", "COLUMN", "COMMIT", "COMPUTE", "CONSTRAINT", "CONTAINS",
    "CONTAINSTABLE", "CONTINUE", "CONVERT", "CREATE", "CROSS", "CURRENT", "CURRENT_DATE", "CURRENT_TIME", "CURRENT_TIMESTAMP", "CURRENT_USER",
    "CURSOR", "DATABASE", "DBCC", "DEALLOCATE", "DECLARE", "DEFAULT", "DELETE", "DENY", "DESC", "DISTINCT", "DISTRIBUTED", "DOUBLE", "DROP",
    "ELSE", "END", "ERRLVL", "ESCAPE", "EXCEPT", "EXEC", "EXECUTE", "EXISTS", "EXIT", "EXTERNAL", "FETCH", "FILE", "FILLFACTOR", "FOR", "FOREIGN",
    "FREETEXT", "FREETEXTTABLE", "FROM", "FULL", "FUNCTION", "GOTO", "GRANT", "GROUP", "HAVING", "HOLDLOCK", "IDENTITY", "IDENTITY_INSERT",
    "IDENTITYCOL", "IF", "IN", "INDEX", "INNER", "INSERT", "INTERSECT", "INTO", "IS", "JOIN", "KEY", "KILL", "LEFT", "LIKE", "LINENO", "MERGE",
    "NATIONAL", "NOCHECK", "NONCLUSTERED", "NOT", "NULL", "NULLIF", "OF", "OFF", "OFFSETS", "ON", "OPEN", "OPENDATASOURCE", "OPENQUERY",
    "OPENROWSET", "OPENXML", "OPTION", "OR", "ORDER", "OUTER", "OVER", "PERCENT", "PIVOT", "PLAN", "PRECISION", "PRIMARY", "PRINT", "PROC",
    "PROCEDURE", "PUBLIC", "RAISERROR", "READ", "READTEXT", "RECONFIGURE", "REFERENCES", "REPLICATION", "RESTORE", "RESTRICT", "RETURN",
    "REVERT", "REVOKE", "RIGHT", "ROLLBACK", "ROWCOUNT", "ROWGUIDCOL", "RULE", "SAVE", "SCHEMA", "SECURITYAUDIT", "SELECT", "SESSION_USER",
    "SET", "SETUSER", "SHUTDOWN", "SOME", "STATISTICS", "SYSTEM_USER", "TABLE", "TABLESAMPLE", "TEXTSIZE", "THEN", "TO", "TOP", "TRAN",
    "TRANSACTION", "TRIGGER", "TRUNCATE", "TRY_CONVERT", "TSEQUAL", "UNION", "UNIQUE", "UNPIVOT", "UPDATE", "UPDATETEXT", "USE", "USER",
    "VALUES", "VARYING", "VIEW", "WAITFOR", "WHEN", "WHERE", "WHILE", "WITH", "WRITETEXT",
])
# Reserved T-SQL words that write, change state or end a transaction: refused at ANY parenthesis depth after the first token (but see `tsql_reserved_hit` for the hints and paging that use some of them).
SQL_TSQL_WRITE_WORDS = frozenset([
    "INSERT", "UPDATE", "DELETE", "MERGE", "DROP", "CREATE", "ALTER", "TRUNCATE", "GRANT", "REVOKE", "DENY", "SET", "INTO", "COMMIT", "ROLLBACK",
])
# Reserved T-SQL words that start a statement that is no write of data (`EXEC`, `KILL`, `SHUTDOWN`, `USE`, `WAITFOR`, `DBCC`, `BACKUP`, ...): refused at the top level after the first token.
SQL_TSQL_STATEMENT_STARTS = frozenset([
    "ADD", "BACKUP", "BULK", "CHECKPOINT", "CLOSE", "DBCC", "DEALLOCATE", "DECLARE", "EXEC", "EXECUTE", "KILL", "OPEN", "PRINT", "RAISERROR",
    "READTEXT", "RECONFIGURE", "RESTORE", "REVERT", "SAVE", "SETUSER", "SHUTDOWN", "UPDATETEXT", "USE", "WAITFOR", "WRITETEXT",
])
# Reserved T-SQL control-flow words: structure inside a block (`IF ... BEGIN ... END`), but a statement of its own after a read, so refused there at the top level (`FETCH` and `END` have their own grammar: see `tsql_reserved_hit`).
SQL_TSQL_FLOW_RESERVED = frozenset(["BEGIN", "BREAK", "CONTINUE", "ELSE", "END", "FETCH", "GOTO", "IF", "RETURN", "WHILE"])
# The reserved statement words with no argument that matter on a read-only SQL Server: they do not run in a transaction or switch the session.
SQL_TSQL_SERVER_STARTS = frozenset(["SHUTDOWN", "KILL", "DBCC", "RECONFIGURE", "BACKUP", "RESTORE", "USE", "WAITFOR", "CHECKPOINT", "REVERT", "SETUSER", "EXEC", "EXECUTE"])
# T-SQL statement words that are NOT reserved (verified: `SELECT 1 AS disable` is a valid alias) and that begin a statement
# (Service Broker, triggers, errors; `COPY` and `RENAME` on Azure Synapse). SQL Server does not take them as the start of a statement
# after another one without a `;` (verified in 17 positions: after an alias, a literal, `)`, `END`, `ELSE`, a table alias, `OPTION`,
# ...: every one is a syntax error), but a word the server may one day accept is not left to that: they stay a name only where the
# tokens around them cannot begin that statement (`statement_word_is_name`), else the text is a write.
SQL_TSQL_CONTEXTUAL_WORDS = frozenset(["DISABLE", "ENABLE", "RECEIVE", "SEND", "GET", "MOVE", "THROW", "COPY", "RENAME"])

# Words after `EXEC` that show it is no procedure call (`SELECT execute FROM t`, `WHERE execute IN (...)`).
SQL_NOT_A_CALL_NEXT = frozenset([
    "FROM", "AS", "WHERE", "GROUP", "ORDER", "HAVING", "LIMIT", "UNION", "EXCEPT", "INTERSECT", "JOIN", "ON", "AND", "OR",
    "NOT", "IS", "IN", "LIKE", "ILIKE", "BETWEEN", "END", "WHEN", "THEN", "ELSE", "ASC", "DESC", "OFFSET", "FETCH", "FOR",
    "INNER", "LEFT", "RIGHT", "FULL", "CROSS", "NULL", "USING", "OUTER", "NATURAL", "WINDOW", "RETURNING", "INTO", "VALUES",
    "SELECT", "SET", "OVER", "FILTER", "COLLATE", "ESCAPE", "REGEXP", "RLIKE", "SIMILAR", "ALL", "ANY", "SOME", "DISTINCT",
])

# The words before which a reserved word can only be an operand, never the start of a statement: an expression is
# waiting for its operand there (`SELECT use`, `ORDER BY kill`, `WHERE a AND lock = 1`, `FROM backup`). `ELSE` and `THEN` are not here:
# T-SQL runs a statement after them. A number or a string before the word (`SELECT 1 KILL 53`) cancels the rule.
SQL_NAME_AFTER_WORDS = frozenset(["SELECT", "DISTINCT", "ALL", "BY", "WHERE", "AND", "OR", "NOT", "ON", "HAVING", "WHEN", "CASE", "BETWEEN", "LIKE", "ILIKE", "IS", "FROM", "JOIN"])
# The punctuation that, right before a word, makes it an operand: `a, backup`, `x = kill`, `[use]` read without brackets. (`(`, `;` and `*` are not here: a statement can start after the first two, and `*` may be a select list star.)
SQL_NAME_AFTER_PUNCTUATION = frozenset([",", "=", "<", ">", "+", "-", "/", "%", "|", "&", "^", "~", "!", "["])
# The punctuation after a word that shows it is an operand: `backup,`, `use)`, `kill = 1`, `lock.id`, `x::text`. (`;`, `(`, `*`, `@` and `#` are not here.)
SQL_NAME_BEFORE_PUNCTUATION = frozenset([",", ")", "]", "}", "=", "<", ">", "+", "-", "/", "%", "|", "&", "^", "~", "!", ".", ":", "?"])
# The words after a word that show it is an operand or an alias (`kill AS k`, `backup ASC`, `use AND`); `FROM` too, but not after `DELETE`.
SQL_NAME_BEFORE_WORDS = frozenset(["AS", "AND", "OR", "IS", "LIKE", "ILIKE", "BETWEEN", "ASC", "DESC", "THEN", "WHEN"])

# The same lists for SQL Server (and an unknown dialect): `ILIKE` is a PostgreSQL operator, in T-SQL it is a plain name, so
# `SELECT 1 ilike DROP TABLE t` has an alias `ilike` and a `DROP` that starts a statement (verified). A word is an operator or
# operand-before word here only when it is one in T-SQL.
SQL_NAME_AFTER_WORDS_TSQL = frozenset(w for w in SQL_NAME_AFTER_WORDS if w != "ILIKE")
SQL_NAME_BEFORE_WORDS_TSQL = frozenset(w for w in SQL_NAME_BEFORE_WORDS if w != "ILIKE")
# `SQL_NAME_BEFORE_PUNCTUATION` for SQL Server: `::` (a PostgreSQL cast) and `?` (a PostgreSQL operator, a MySQL placeholder) are no T-SQL operators.
SQL_NAME_BEFORE_PUNCTUATION_TSQL = frozenset(c for c in SQL_NAME_BEFORE_PUNCTUATION if c != ":" and c != "?")

# What follows a column called `execute`: an operator, a comma, a closing parenthesis, a dot, a semicolon.
SQL_NOT_A_CALL_PUNCTUATION = frozenset([",", ")", "]", "}", ";", ".", "=", "<", ">", "+", "-", "*", "/", "%", "|", "&", "^", "~", "!", ":", "?"])

# Statements that run code or text the object checks cannot "read": refused at the start of a statement on a restricted source.
SQL_TEXT_STATEMENT_WORDS = frozenset(["DO", "CALL", "PREPARE", "DEALLOCATE"])

# Functions whose arguments use FROM without naming a table (`EXTRACT(YEAR FROM day)`).
SQL_FROM_FUNCTIONS = frozenset(["EXTRACT", "SUBSTRING", "SUBSTR", "TRIM", "POSITION", "OVERLAY"])
# Parts of a dotted name that are read (`server.database.schema.table` is four).
MAX_NAME_PARTS = 16
# The words after which a table is named (`FROM`, `JOIN`, `STRAIGHT_JOIN`, `CROSS|OUTER APPLY`, `INTO`, `TABLE`): the object check reads the name that follows.
SQL_OBJECT_KEYWORDS = frozenset(["FROM", "JOIN", "STRAIGHT_JOIN", "APPLY", "INTO", "UPDATE", "TABLE"])
# How deep parenthesised table lists nest (`FROM ((((a))))`) before the walk gives up and the object check refuses the query.
MAX_TABLE_LIST_LEVELS = 32
# The word a parenthesis starts with when it holds a query, not a list of tables: `FROM (SELECT ...)`, `JOIN (VALUES ...)`.
SQL_SUBQUERY_STARTS = frozenset(["SELECT", "WITH", "VALUES", "TABLE"])
# The statements whose `CASCADE` reaches objects they do not name (`TRUNCATE a CASCADE`, `DROP TABLE a CASCADE`, `ALTER TABLE a DROP COLUMN c CASCADE`).
SQL_CASCADE_STATEMENTS = frozenset(["TRUNCATE", "DROP", "ALTER", "REVOKE", "DENY"])
# The words before a `CASCADE` that make it a foreign key action (`ON DELETE CASCADE`), which names no other table.
SQL_ACTION_BEFORE_CASCADE = frozenset(["DELETE", "UPDATE"])
# The words between `SELECT` and the select list that are modifiers, not names (`SELECT STRAIGHT_JOIN a`, MySQL).
SQL_SELECT_MODIFIERS = frozenset(["SELECT", "DISTINCT", "ALL", "DISTINCTROW", "HIGH_PRIORITY", "SQL_CALC_FOUND_ROWS", "SQL_NO_CACHE", "SQL_CACHE", "SQL_SMALL_RESULT", "SQL_BIG_RESULT", "SQL_BUFFER_RESULT"])
# Words after a table that are no alias: MySQL partition and index hints (`FROM t PARTITION (p0)`, `USE INDEX (i)`).
SQL_ALIAS_STOP_WORDS = frozenset(["PARTITION", "USE", "FORCE", "IGNORE"])
# Words that end a FROM or USING list at its own depth.
SQL_LIST_END_WORDS = frozenset([
    "WHERE", "GROUP", "HAVING", "ORDER", "LIMIT", "OFFSET", "UNION", "EXCEPT", "INTERSECT", "WINDOW", "FETCH", "FOR",
    "RETURNING", "SELECT", "FROM", "QUALIFY", "OPTION", "INTO", "SET", "VALUES", "USING",
])
# Words after a leading EXPLAIN, DESCRIBE or DESC that do not name a table (`EXPLAIN ANALYZE SELECT ...`).
SQL_EXPLAIN_WORDS = frozenset([
    "SELECT", "WITH", "ANALYZE", "VERBOSE", "FORMAT", "EXTENDED", "PARTITIONS", "QUERY", "TABLE", "VALUES", "FOR",
    "INSERT", "UPDATE", "DELETE", "REPLACE", "MERGE",
])

# First words of a statement whose objects the walker models or that name none (transaction control, `SET`, control flow). Any other first word names a target nobody can tell.
SQL_KNOWN_STATEMENT_WORDS = frozenset([
    "SELECT", "WITH", "VALUES", "TABLE", "EXPLAIN", "DESCRIBE", "DESC", "SHOW", "INSERT", "UPDATE", "DELETE", "MERGE", "REPLACE",
    "TRUNCATE", "COPY", "LOCK", "HANDLER", "VACUUM", "ANALYZE", "CLUSTER", "REINDEX", "GRANT", "REVOKE", "DENY", "DROP", "ALTER",
    "CREATE", "RENAME", "COMMENT", "BEGIN", "START", "COMMIT", "ROLLBACK", "END", "SAVEPOINT", "RELEASE", "ABORT", "SET",
    "DECLARE", "IF", "WHILE", "PRINT", "RETURN",
])
# Words that are no table name where a target stands (`DELETE FROM WHERE`, `COPY t TO`).
SQL_NOT_A_TARGET = frozenset([
    "FROM", "WHERE", "SET", "VALUES", "SELECT", "USING", "JOIN", "ON", "TO", "AS", "WITH", "INTO", "OUTPUT", "DEFAULT", "CASCADE",
    "RESTRICT", "RESTART", "CONTINUE", "IDENTITY", "READ", "WRITE", "LOCAL", "LOW_PRIORITY",
])
# Verbs that start a statement: never read as a table name, so a list of targets ends at one (`DROP TABLE a, DROP TABLE b`).
SQL_STATEMENT_VERBS = frozenset([
    "SELECT", "INSERT", "UPDATE", "DELETE", "MERGE", "DROP", "CREATE", "ALTER", "TRUNCATE", "GRANT", "REVOKE", "DENY", "EXEC",
    "EXECUTE", "CALL", "WITH", "VALUES", "SET", "USE", "DECLARE", "BEGIN", "COMMIT", "ROLLBACK", "COPY", "LOCK", "VACUUM",
])
# Words skipped between a write keyword and its table (`INSERT OR REPLACE INTO`, `DELETE FROM`, `TRUNCATE TABLE ONLY`).
SQL_TARGET_MODIFIERS = frozenset([
    "FROM", "INTO", "TABLE", "TABLES", "ONLY", "OR", "REPLACE", "IGNORE", "ROLLBACK", "ABORT", "FAIL", "LOW_PRIORITY", "DELAYED",
    "HIGH_PRIORITY", "QUICK", "PERCENT", "IF", "NOT", "EXISTS",
])
# What `CREATE`/`ALTER`/`DROP` can be followed by: the kind of object. Only tables, views and indexes have a target the policy can check.
SQL_DDL_TYPES = frozenset([
    "TABLE", "VIEW", "INDEX", "SCHEMA", "DATABASE", "SEQUENCE", "FUNCTION", "PROCEDURE", "PROC", "TRIGGER", "EVENT", "RULE", "TYPE",
    "ROLE", "USER", "LOGIN", "EXTENSION", "DOMAIN", "TABLESPACE", "SERVER", "STATISTICS", "COLLATION", "SYNONYM", "ASSEMBLY",
    "CERTIFICATE", "LANGUAGE", "OPERATOR", "PACKAGE", "AGGREGATE", "POLICY", "PUBLICATION", "SUBSCRIPTION", "CAST",
])
# Words between `VACUUM`, `ANALYZE`, `CLUSTER` or `REINDEX` and the table they work on.
SQL_MAINTENANCE_OPTIONS = frozenset(["FULL", "FREEZE", "VERBOSE", "ANALYZE", "ANALYSE", "CONCURRENTLY", "TABLE", "ONLY"])
# What can follow `GRANT`/`REVOKE`/`DENY`, so a column called `grant` is no statement.
SQL_PRIVILEGE_WORDS = frozenset([
    "SELECT", "INSERT", "UPDATE", "DELETE", "ALL", "EXECUTE", "REFERENCES", "CONTROL", "ALTER", "CREATE", "USAGE", "TRUNCATE",
    "TRIGGER", "CONNECT", "TEMPORARY", "TEMP", "VIEW", "TAKE", "IMPERSONATE", "DROP", "INDEX", "GRANT", "FILE", "PROCESS", "RELOAD",
    "SHUTDOWN", "SUPER", "USER",
])
# What can follow `ON` of a grant without it being a table.
SQL_GRANT_NOT_TABLE = frozenset([
    "ALL", "SCHEMA", "DATABASE", "FUNCTION", "PROCEDURE", "SEQUENCE", "TYPE", "DOMAIN", "LANGUAGE", "FOREIGN", "LARGE", "TABLESPACE",
    "ROUTINE", "OBJECT", "ANY", "ASSEMBLY", "ROLE", "USER", "LOGIN", "SERVER", "CERTIFICATE",
])
# Words before a `UPDATE`/`DELETE` that show it is no statement (`FOR UPDATE`, `ON DELETE CASCADE`, `DO UPDATE SET`, `WHEN MATCHED THEN DELETE`).
SQL_ACTION_BEFORE = frozenset(["ON", "FOR", "DO", "KEY", "NO", "THEN"])

# Clause words that end a table name and its alias (`WHERE`, `JOIN`, `ON`, `GROUP`, `WITH`, ...): never read as an alias or a table, and never taken for a column name by the mask scan.
SQL_CLAUSE_WORDS = frozenset([
    "WHERE", "JOIN", "INNER", "LEFT", "RIGHT", "FULL", "CROSS", "OUTER", "ON", "USING", "GROUP", "ORDER", "HAVING",
    "LIMIT", "OFFSET", "UNION", "EXCEPT", "INTERSECT", "WINDOW", "FETCH", "FOR", "NATURAL", "SET", "VALUES",
    "SELECT", "RETURNING", "TABLESAMPLE", "WITH",
])

# Words never taken for column names when checking masked columns.
SQL_KEYWORDS = frozenset([
    *SQL_READ_STARTS, *SQL_WRITE_WORDS, *SQL_OBJECT_KEYWORDS, *SQL_CLAUSE_WORDS, "COPY", "CALL", "EXEC", "EXECUTE",
    "AS", "DISTINCT", "ALL", "TOP", "BY", "AND", "OR", "NOT", "NULL", "IS", "IN", "LIKE", "ILIKE", "BETWEEN",
    "CASE", "WHEN", "THEN", "ELSE", "END", "ASC", "EXISTS", "ANY", "SOME", "TRUE", "FALSE", "ONLY", "LATERAL",
])
# The clause, list-end and keyword lists above hold the words of every dialect. On SQL Server only a RESERVED word is never a name, so a word of
# these lists that SQL Server does not reserve (`LIMIT`, `OFFSET`, `WINDOW`, `QUALIFY`, `RETURNING`, `USING`, `NATURAL`, `LOCK`, `COPY`, `SHOW`, `REPLACE`, `ILIKE`, `APPLY`, ...)
# IS a name there, and treating it as a clause word hides what follows it: `FROM allowed limit, secret` is the table `allowed` with the alias `limit` and the
# table `secret` (verified on SQL Server), `FROM limit` reads the table `limit`, and a masked column called `offset` is a column. The walkers read the
# tokens of the SQL Server reading with these lists: the shared ones cut down to the reserved words.
def _reserved_only(words):
    return frozenset(w for w in words if w in SQL_TSQL_RESERVED_WORDS)


# `SQL_CLAUSE_WORDS` for SQL Server: the reserved ones.
SQL_CLAUSE_WORDS_TSQL = _reserved_only(SQL_CLAUSE_WORDS)
# `SQL_LIST_END_WORDS` for SQL Server: the reserved ones.
SQL_LIST_END_WORDS_TSQL = _reserved_only(SQL_LIST_END_WORDS)
# `SQL_KEYWORDS` (never taken for a column name by the mask scan) for SQL Server: the reserved words.
SQL_KEYWORDS_TSQL = frozenset([*SQL_TSQL_RESERVED_WORDS, "TOP", "N"])
# `SQL_NOT_A_TARGET` for SQL Server: the reserved ones (a table may be called `output`, `restart`, `local`, `write`, `using`).
SQL_NOT_A_TARGET_TSQL = _reserved_only(SQL_NOT_A_TARGET)

# The words after which `TABLE t` is a query (`SELECT * FROM t`) and not `CREATE TABLE`: a set operation's.
SQL_STAR_AFTER_WORDS = frozenset(["UNION", "INTERSECT", "EXCEPT", "MINUS", "ALL", "DISTINCT"])
# What may come right before a masked column in the select list.
SELECT_ITEM_BEFORE = frozenset(["SELECT", "DISTINCT", "ALL", "TOP", ","])
# The set operations: a masked column in any branch is no plain select item, and a `*` in any branch is refused on a masked source.
SET_OPERATIONS = frozenset(["UNION", "EXCEPT", "INTERSECT", "MINUS"])

# Statistics catalogs hold values of the columns they describe (the most common values and histogram bounds of a
# column), so a source that masks or drops a column refuses to read them: PostgreSQL `pg_stats`, `pg_statistic`,
# `pg_stats_ext`, `pg_stats_ext_exprs`, `pg_statistic_ext_data`; MySQL `information_schema.COLUMN_STATISTICS`;
# SQLite `sqlite_stat1` to `sqlite_stat4`; SQL Server `DBCC SHOW_STATISTICS` (the function
# `sys.dm_db_stats_histogram` is in {@link SQL_QUERY_TEXT_FUNCTIONS_MSSQL}).
SQL_STATISTICS_CATALOGS = frozenset([
    "pg_stats", "pg_statistic", "pg_stats_ext", "pg_stats_ext_exprs", "pg_statistic_ext_data", "column_statistics",
    "sqlite_stat1", "sqlite_stat2", "sqlite_stat3", "sqlite_stat4",
])

# Words that, after `CREATE` or `ALTER` and their modifiers, make a statement a routine whose body runs to the end of the text.
SQL_ROUTINE_WORDS = frozenset(["PROCEDURE", "PROC", "FUNCTION", "TRIGGER", "EVENT", "PACKAGE", "RULE"])
# Words after `CREATE` or `ALTER` that name something with no body of statements (the scan for a routine word stops there).
SQL_NOT_ROUTINE_WORDS = frozenset([
    "TABLE", "VIEW", "INDEX", "DATABASE", "SCHEMA", "SEQUENCE", "TYPE", "ROLE", "USER", "LOGIN", "EXTENSION", "DOMAIN",
    "TABLESPACE", "SERVER", "STATISTICS", "COLLATION", "SYNONYM", "ASSEMBLY", "CERTIFICATE", "KEY", "LANGUAGE", "OPERATOR",
])
# What can follow `BEGIN` without it opening a block: a transaction start.
SQL_BEGIN_TRANSACTION_WORDS = frozenset([
    "TRANSACTION", "TRAN", "WORK", "DEFERRED", "IMMEDIATE", "EXCLUSIVE", "ISOLATION", "READ", "DISTRIBUTED", "DEFERRABLE",
    # SQL Server Service Broker: `BEGIN DIALOG ...` and `BEGIN CONVERSATION TIMER (...)` are statements, no block
    "DIALOG", "CONVERSATION",
])

# Tokens read at the start of a statement to tell a routine (a modifier list is short).
ROUTINE_HEAD_TOKENS = 16

# First words of a SQL Server statement that holds others (`IF c BEGIN a; b END`, `WHILE`, `DECLARE ...; ...`): its `;` do not end it.
SQL_CONTROL_FLOW_WORDS = frozenset(["IF", "WHILE", "DECLARE", "TRY"])

# What a statement does: reads, or the kind of write.

# The kind of write a statement's first word is (`MERGE` is told by its actions instead); anything else that is no read is `other-write`.
SQL_KIND_BY_WORD = {
    "INSERT": "insert", "REPLACE": "insert", "MERGE": "insert", "UPSERT": "insert",
    "UPDATE": "update",
    "DELETE": "delete", "TRUNCATE": "delete",
    "CREATE": "ddl", "ALTER": "ddl", "DROP": "ddl", "RENAME": "ddl",
}

# How severe a kind is, for a piece that holds several statements or a block: it is the most severe kind of anything in it. `ddl` wins over the data writes.
KIND_SEVERITY = {
    "read": 0, "insert": 1, "update": 2, "delete": 3, "ddl": 4, "other-write": 5,
}

# Words that make a statement an `other-write` wherever they stand in a piece that holds several statements (`COPY` and `CALL` only at the start of one).
SQL_OTHER_WRITE_WORDS = frozenset(["GRANT", "REVOKE", "DENY", "LOCK", "VACUUM", "ATTACH", "DETACH", "PRAGMA"])
# Words that make a statement an `other-write` when they start one (`COPY`, `CALL`, `DO`, `PREPARE`): they run code or move data in ways no kind of write describes.
SQL_OTHER_WRITE_START_WORDS = frozenset(["COPY", "CALL", "DO", "PREPARE"])

# Words at the top level that make the rows a write touches differ from `SELECT COUNT(*) ... WHERE`, or that
# end the statement before its text does (`WAITFOR`, a second query: `UNION`, `FETCH`, `FOR UPDATE`).
SQL_ESTIMATE_REFUSED = frozenset([
    "JOIN", "USING", "RETURNING", "OUTPUT", "LIMIT", "TOP", "OPTION", "UNION", "EXCEPT", "INTERSECT", "FOR", "FETCH", "WAITFOR",
])

# Words that start a statement. SQL Server runs a statement that follows another without a `;`, so one of these
# at the top level after the table (`DELETE FROM t WHERE id = 1 DROP TABLE u`) is a second statement.
SQL_STATEMENT_START_WORDS = frozenset([
    "SELECT", "INSERT", "UPDATE", "DELETE", "MERGE", "DROP", "CREATE", "ALTER", "TRUNCATE", "EXEC", "EXECUTE", "CALL",
    "GRANT", "REVOKE", "USE", "SET", "DECLARE", "BEGIN", "COMMIT", "ROLLBACK", "GO", "WITH", "IF", "WHILE", "PRINT", "RETURN",
    "SHUTDOWN", "KILL", "DBCC", "RECONFIGURE", "BACKUP", "RESTORE", "THROW", "RAISERROR", "WAITFOR", "GOTO", "CHECKPOINT", "DENY",
    "OPEN", "CLOSE", "FETCH", "DEALLOCATE", "PREPARE", "HANDLER", "LOCK", "UNLOCK", "VACUUM", "ANALYZE", "REINDEX", "CLUSTER",
    "LISTEN", "NOTIFY", "COPY", "LOAD", "ATTACH", "DETACH", "PRAGMA", "SHOW", "DESCRIBE", "EXPLAIN", "SEND", "RECEIVE",
])



# Control-flow words a statement may start with: no write by themselves, the statements inside are judged by their own words.
SQL_TSQL_FLOW_WORDS = frozenset(["IF", "ELSE", "WHILE", "BEGIN", "END", "TRY", "CATCH", "DECLARE", "SET", "BREAK", "CONTINUE", "RETURN", "GOTO"])

# The words that, right after a select item or a table reference, show that the word before them was its alias (`SELECT 1 open FROM t`, `FROM t move WHERE ...`): the clause or list that goes on after an alias.
SQL_AFTER_ALIAS_WORDS = frozenset([
    "FROM", "WHERE", "GROUP", "ORDER", "HAVING", "UNION", "EXCEPT", "INTERSECT", "JOIN", "INNER", "LEFT", "RIGHT", "FULL", "CROSS",
    "OUTER", "ON", "OPTION", "FOR", "WINDOW", "OFFSET", "INTO", "AND", "OR", "WITH",
])
# `SQL_AFTER_ALIAS_WORDS` for T-SQL: `OFFSET` and `WINDOW` are no reserved words there (`EXEC offset 5` calls a procedure), so they show nothing.
SQL_AFTER_ALIAS_WORDS_TSQL = frozenset(w for w in SQL_AFTER_ALIAS_WORDS if w != "OFFSET" and w != "WINDOW")
# T-SQL statements that need no argument: after a read they are the statement, never an alias (`SELECT 1 SHUTDOWN`).
SQL_COMPLETE_ALONE_WORDS = frozenset(["SHUTDOWN", "RECONFIGURE", "CHECKPOINT", "REVERT"])


# ── Restricted sources: what the walker and the mask scan must account for ──

# The words of the clause and list-end lists that a dialect takes as a BARE table alias (`FROM t option`), verified on live servers
# (PostgreSQL 17, MySQL 8.4, SQLite 3, SQL Server / Azure SQL Edge 15, 2026-12-27) with `SELECT 1 FROM t <word>`: every other word of those lists is
# reserved there (a syntax error as an alias). The walker reads the tokens of each reading with the words of ITS dialect, so `FROM allowed option, secret`
# is two tables on PostgreSQL and SQLite. A word here ends a list only when what follows it is no `,`, `)`, `;`, end of text or clause (see `alias_here`).
# SQL Server keeps its own reserved-only lists (`USING`, `LIMIT`, `OFFSET`, `WINDOW`, `NATURAL`, `RETURNING`, `QUALIFY` are names there).
SQL_BARE_ALIAS_WORDS: dict[str, frozenset[str]] = {
    "postgres": frozenset(["SET", "VALUES", "OPTION", "QUALIFY"]),
    "mysql": frozenset(["FULL", "OFFSET", "RETURNING"]),
    "sqlite": frozenset(["OFFSET", "WINDOW", "FETCH", "FOR", "TABLESAMPLE", "WITH", "QUALIFY", "OPTION"]),
}
# The union of `SQL_BARE_ALIAS_WORDS`: a reading with no dialect of its own (the standard one) takes any of them as an alias where one fits.
SQL_BARE_ALIAS_WORDS_ANY = SQL_BARE_ALIAS_WORDS["postgres"] | SQL_BARE_ALIAS_WORDS["mysql"] | SQL_BARE_ALIAS_WORDS["sqlite"]
# The clause words that may stand right after a table's alias (`FROM a option JOIN b`, `FROM a option WHERE ...`): with `,`, `)`, `;` and the end of the text they are what shows that the word before them was an alias.
SQL_TABLE_ALIAS_FOLLOWERS = frozenset([
    "JOIN", "INNER", "LEFT", "RIGHT", "FULL", "CROSS", "NATURAL", "STRAIGHT_JOIN", "WHERE", "GROUP", "ORDER", "HAVING", "LIMIT", "OFFSET",
    "UNION", "EXCEPT", "INTERSECT", "WINDOW", "FETCH", "FOR", "ON", "USING",
])

# PostgreSQL functional notation: `<row>.<name>` is `<name>(<row>)` when `<name>` is no column of the row. These are the names of the functions of
# PostgreSQL 17 core (`pg_proc`: first argument `record`, `anyelement`, `"any"`, `anycompatible`, `anynonarray`, callable with one argument) that turn a whole
# row into text, JSON, an array or an aggregate: `u.quote_literal` is `'(1,alice@x.io)'` with every masked column in it. A DENY-LIST: user-defined and extension
# functions with a row argument are unknown (the README's "functions run code the checks cannot read" limit); a source that is given the schema checks the name
# against the columns instead (see `known_columns` of `masked_column_error`).
SQL_ROW_FUNCTIONS_POSTGRES = frozenset([
    "any_out", "any_value", "anycompatible_out", "anycompatiblenonarray_out", "anyelement_out", "anynonarray_out", "array_agg", "concat", "count",
    "cume_dist", "dense_rank", "hash_record", "json_agg", "json_agg_strict", "json_build_array", "json_build_object", "jsonb_agg", "jsonb_agg_strict",
    "jsonb_build_array", "jsonb_build_object", "mode", "num_nonnulls", "num_nulls", "percent_rank", "pg_collation_for", "pg_column_compression",
    "pg_column_size", "pg_column_toast_chunk_id", "pg_typeof", "quote_literal", "quote_nullable", "rank", "record_out", "record_send", "row_to_json",
    "to_json", "to_jsonb",
    # The hstore extension: `hstore(record)`
    "hstore",
])

# Table-valued functions that take a TABLE as an argument (the first one is a table name, not a value): the walker does not read their argument as a table, so on
# a source that restricts what may be read they are refused ("the checks cannot follow ..."): SQL Server full-text and change tracking.
SQL_TABLE_REFERENCING_FUNCTIONS = frozenset([
    "containstable", "freetexttable", "changetable", "semantickeyphrasetable", "semanticsimilaritytable", "semanticsimilaritydetailstable",
])

# Words after `IN` that are no table (SQLite's `x IN name` reads a table; MySQL `IN BOOLEAN MODE`, `IN NATURAL LANGUAGE MODE`, PostgreSQL `IN SHARE MODE`, `IN SCHEMA`, `IN ROLLUP`).
SQL_IN_NOT_A_TABLE = frozenset([
    "BOOLEAN", "NATURAL", "SHARE", "EXCLUSIVE", "ROW", "ACCESS", "SCHEMA", "ALL", "GROUP", "ROLLUP", "CUBE", "SELECT", "VALUES", "WITH", "TABLE",
    "ARRAY", "ANY", "SOME", "NULL", "TRUE", "FALSE", "NOT", "CASE", "EXISTS",
])
