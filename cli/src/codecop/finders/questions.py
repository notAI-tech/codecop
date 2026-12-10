"""The classes: each finder and its one narrow question. `version` is the question's version: a stored answer is reused
only for the same class, place fingerprint and version (ask.py), so changing a question re-asks that class only.

A question says what to check at the place, what a real problem looks like, and what does not count. The model reads
around the place (the function, its callers, the schema) to answer; it is not asked to look elsewhere.
"""

from __future__ import annotations

from . import access, caps, clock, idem, misc, repeat, schemaf, sideeffect, writes


def _q(find, version: int, label: str, ask: str, real: str, not_real: str, vertical: str = "logic") -> dict:
    return {"find": find, "version": version, "label": label, "ask": ask, "real": real, "not_real": not_real, "vertical": vertical}

# repeated work around database reads (finders/repeat.py): one shared question shape, the facts name the hops.
# Version 2: the question asks whether the handler serves from a cache or stored projection before any rebuild.
_REPEAT_ASK = ("Is this repeated work real at production scale: how often does it run (per request, per page, per item, "
               "per tick, per client), what exactly is read again each time, and is there already a cache, cursor, memo, "
               "single-flight, debounce or incremental bound that stops the repetition? Before calling the reads "
               "repeated, follow the handler's own read path from its first line: does it serve from a cache, a stored "
               "projection, a materialised table or a precomputed result first, and rebuild only on a miss? Cite the lines.")
_REPEAT_NOT = ("a cache, memo or single-flight already covers the repeated read; the handler serves from a stored "
               "projection, materialised table or precomputed result and rebuilds only when that is missing or stale; the repeated read is small and bounded "
               "(a few rows by key, a constant table); it runs rarely (an admin action, a one-off job); each turn reads "
               "different rows that are needed (real paging to the end, a per-item read already batched)")


CLASSES = {
    "side_effect_tx": _q(
        sideeffect.find, 1, "outside call inside a transaction or before its save",
        "Does a call at this place reach another system (HTTP, an SDK, mail, a queue, another service, a callback that does) "
        "inside a database transaction, or before the database write that records it, such that a rollback, a failure, a "
        "timeout or a retry leaves the two out of step?",
        "a payment, reservation, deletion at a provider, message or e-mail done inside the transaction and not undone when it "
        "rolls back; a provider call whose result is saved afterwards with no idempotency key, so a retry repeats it; a slow "
        "outside call holding row locks or a pool connection",
        "the outside call is after the commit, or recorded in an outbox in the same transaction; the provider call carries an "
        "idempotency key and the retry is safe; the call is read-only (a lookup); the block has no outside call at all",
        "outside_api"),
    "row_cap": _q(
        caps.find, 1, "constant row cap",
        "Is the capped result treated as complete by what uses it (a total, an export, a batch or matching run, a 'send to "
        "all', a filter applied after the cut, a list the user cannot page past), so rows beyond the cap are silently left out?",
        "a job or export that handles only the first N rows and never comes back for the rest; a list filtered in memory after "
        "a cap, so matching rows beyond the cap never appear; a 'latest N' list with no way to reach older items that matter",
        "the caller pages to the end or loops until fewer rows come back; the cap is shown to the user; the data is bounded "
        "below the cap by design; a 'top N' or preview where N rows is the intent"),
    "quantity_cap": _q(
        caps.find_quantity, 1, "cap on a quantity",
        "Can the same item reach a total beyond this cap through another line of the same request, another request, or "
        "another path (an update, a merge, a bulk import) that writes the same state without the cap?",
        "a per-line maximum while the same item may appear in many lines and the lines are merged; a cap checked on create "
        "but not on update; a per-person cap with no count of what the person already holds",
        "the total is checked where it is written, or by a constraint; duplicates are rejected; the cap is cosmetic"),
    "lost_update": _q(
        writes.find, 1, "write that can undo a concurrent change",
        "Can a change made by another request between this code's read and its write be lost, because the write sets a value "
        "computed from the earlier read (or writes the whole row back) with no lock, version check or conditional WHERE?",
        "a balance, stock, quota, expiry or counter recomputed in code and written as an absolute value while other paths "
        "change it; a PATCH or edit that writes every column from a stale read; a status set without checking it is still "
        "the status read earlier, so a concurrent transition is overwritten",
        "the row is locked (FOR UPDATE) or versioned; the write is an atomic increment or conditional on the old value; only "
        "one writer can exist by design; the fields written are not changed by any other path"),
    "idempotency": _q(
        idem.find, 1, "repeat and retry handling",
        "Is the key or check used here right for repeats: does it merge two real, different events, miss a real repeat, store "
        "an outcome under the key before the work succeeded (so a retry after a failure or rejection is skipped or replays "
        "the failure), or is there no key on a create that a client retry would double?",
        "a webhook or event recorded as processed even when processing failed, so the retry is dropped; a fingerprint built "
        "from fields two real rows share (same day, amount, text) so the second is silently dropped; a dedupe key that "
        "ignores a status, so a later state change is dropped; a money or stock create with no key and no natural unique "
        "constraint, so a retry creates it twice",
        "the key is unique per real event and only completed outcomes are stored; a unique constraint on a natural key stops "
        "the duplicate; the effect is harmless to repeat"),
    "object_access": _q(
        access.find, 1, "object access and identity",
        "Is the object named by the request checked against the caller (owner, tenant, membership, block, role over that "
        "object), and is the caller's own id used only where a user id belongs?",
        "any authenticated user can change, cancel or read another user's or tenant's object by id; the caller's user id is "
        "written into a field that holds another entity's id (an employee, member, customer id), so lookups find nothing or "
        "a foreign key fails; a role checks the action but not whose object it is",
        "the query filters by the caller's id or tenant; a guard, policy or middleware checks ownership on every path; the "
        "object is public by design; the user and the other entity share ids by design"),
    "business_date": _q(
        clock.find, 1, "date from a clock or text",
        "Does this turn a time into a calendar date, a day's bounds or a period in a zone other than the one the business "
        "or the data uses (server zone or UTC against the users' zone; a provider's local time parsed as UTC; a "
        "'YYYY-MM-DD' parsed as UTC midnight), so records land on the wrong day near midnight?",
        "'today' taken in UTC for users in another zone, so early-morning actions count for yesterday; a date filter that "
        "drops or adds hours of records; a timestamp without zone read as UTC and shifted; a shift past midnight that cannot "
        "be closed",
        "the zone is set explicitly and matches the business; the date is only displayed; the server runs in the business "
        "zone by configuration the code states; times are compared as instants, not dates"),
    "token_trust": _q(
        access.find_token, 1, "token checked without the account",
        "After the token's signature and expiry are checked, does any code on this path re-read the account (disabled, "
        "deleted, role or permission changed, password changed, token or session revoked) before acting on the token's claims?",
        "a deactivated, deleted or demoted user keeps full access until the token expires; a logout or password reset does "
        "not end existing tokens; roles are taken from the token alone",
        "the account or session is loaded and checked on each request; tokens are short-lived (minutes) and refresh re-checks "
        "the account; a revocation list or token version is checked"),
    "client_ip": _q(
        access.find_ip, 1, "client address derivation",
        "Is the client address taken here correct for the deployment, where it decides a limit, a lockout or a security "
        "choice: not the client-controlled first X-Forwarded-For entry, not a proxy's address shared by all users, not a "
        "':' split that breaks IPv6?",
        "a rate limit or login backoff keyed by a header the client sets, so it is bypassed; every user sharing the proxy's "
        "bucket; IPv6 addresses collapsing into one key",
        "the framework's trusted-proxy setting picks the right hop; the address is only logged"),
    "zero_default": _q(
        schemaf.find_zero, 1, "zero value over a column default",
        "When a row is created from this struct, is the field left at its zero value so the ORM writes it over the column's "
        "default, and does the stored value then mean something wrong?",
        "a status, role or flag that should default to ACTIVE/true stored as '' or false on every create; a timestamp stored "
        "as the zero time",
        "every create path sets the field; the ORM omits zero values for this call (Select/Omit, a default tag); the zero "
        "value is what the default means"),
    "soft_delete_unique": _q(
        schemaf.find_soft, 1, "soft delete with a full unique key",
        "Is a row with a soft-delete mark still holding this unique value, so recreating the same thing (re-hire, re-add, "
        "re-register, reuse a code) fails or is refused while the user sees no such row?",
        "a deleted customer, employee or category whose e-mail, phone or code cannot be used again; an IntegrityError or "
        "500 on re-create",
        "the unique key is partial (WHERE deleted_at IS NULL); the code restores the deleted row; the value is never reused"),
    "config_unused": _q(
        schemaf.find_config, 1, "setting or deadline that nothing enforces",
        "Is this limit or deadline meant to bound behaviour (an age, a window, a maximum, a trial end, an expiry) while no "
        "code applies it, so the behaviour is unbounded or never ends?",
        "a maximum event age, clock skew or batch limit loaded but never compared; a trial end date written but never checked, "
        "so the trial never ends; an expiry stored and ignored",
        "the value is read under another name or through reflection; it is informational; the check is done elsewhere"),
    "per_row_display": _q(
        lambda ctx: misc.find_display(ctx) + repeat.find_serializer(ctx), 1, "query per row in a list page",
        "On this list page, does each row run its own queries (a column or the row's text that follows a relation, a choices "
        "list that loads every row) with no join or prefetch on the list's query?",
        "an admin changelist with two extra queries per row; a filter or form select that runs one query per option",
        "list_select_related or prefetch covers what each row reads; the list is small by design"),
    "text_key": _q(
        misc.find_text, 1, "text key normalisation and byte cuts",
        "Is this text compared, stored or cut so that real input breaks it: an e-mail or username looked up with a "
        "different case than it was stored (duplicates, failed logins), or text cut by bytes so a multi-byte character "
        "is split and then stored or encoded?",
        "login fails or a duplicate account is created because one path lowercases and another does not; a title cut at "
        "byte 200 stored as invalid UTF-8 and rejected by the database",
        "the column is case-insensitive (citext, a lower() unique index) and every path normalises; the cut works on "
        "characters or validates the result"),
    "money_units": _q(
        misc.find_money, 1, "amount parsing and scale",
        "Does this read, convert or format an amount in the wrong unit, scale or separator for the currencies and formats "
        "it receives (decimal comma, thousands separators, cents against units, a provider's decimal string)?",
        "'1.500.000,00' read as 150000000; a provider's '150000.00' read with the decimal point as a thousands separator; "
        "cents stored where units are expected",
        "one tested parser per format; the currency is carried and checked"),
    "orphan_dispatch": _q(
        misc.find_dispatch, 1, "job or event with no handler",
        "Does any handler, worker or subscriber process this job or event name, under exactly this spelling?",
        "a job type enqueued that the worker's handler map does not list, so every one fails or is dropped",
        "the handler is registered dynamically under the same name; the name is consumed by another service outside this "
        "repository"),
    "map_order": _q(
        misc.find_map_order, 1, "Go map order",
        "Does the result depend on Go's random map iteration order (which items are kept when the slice is cut, which is "
        "first), so the same input gives different results between runs?",
        "a candidate list cut to N after ranging a map; the 'first' match taken from a map",
        "the slice is sorted before use; every item is kept and order does not matter"),
    "left_join_where": _q(
        misc.find_left_join, 1, "LEFT JOIN filtered in WHERE",
        "Does the WHERE condition on the joined table turn the LEFT JOIN into an inner join, so rows with no match (that the "
        "result should keep, such as groups with zero members) disappear?",
        "a report that drops departments with no active staff; counts that skip unassigned rows",
        "dropping unmatched rows is the intent; the condition allows NULL"),
    "slow_hash": _q(
        misc.find_hash, 1, "password hash per row",
        "Does this run a slow password hash or compare once per row of a list that grows (tokens, keys, sessions), on a "
        "request path?",
        "a refresh or API-key check that bcrypt-compares every stored token of the user or every key in turn",
        "a lookup by id first and one compare; the list is bounded to one or two items"),
    "poll_requery": _q(
        repeat.find_poll, 2, "reads re-run on a timer or a push",
        "A timer, poll or broadcast here makes code that reaches database reads run again and again. " + _REPEAT_ASK,
        "a page or stream that re-runs a whole list, feed or board query every few seconds per open client; a worker that "
        "re-reads every row on each tick instead of what changed; a broadcast that makes every client fetch again at once",
        _REPEAT_NOT + "; the poll reads only rows newer than the last one it saw; one shared poll serves all clients",
        "cache"),
    "refill_loop": _q(
        repeat.find_refill, 2, "loop that re-runs a read set",
        "Each turn of this loop calls code that runs one or more reads. " + _REPEAT_ASK +
        " Is the loop bound tied to what one read could return (so one larger read would do), or does it re-read what an "
        "earlier turn already read?",
        "a 'fill to N' loop that asks every source for a small batch and repeats the whole read set until N rows are "
        "kept, discarding the rest each turn; a reset that re-runs every read after one id is expanded",
        _REPEAT_NOT + "; the loop pages forward with a cursor and each turn reads new rows; a retry on failure",
        "cache"),
    "fanout_reads": _q(
        repeat.find_fanout, 2, "per-item call that repeats a read",
        "Each item of this loop calls a helper that reads from the database or another service. " + _REPEAT_ASK +
        " Does the helper read the same rows (a whole catalog, a tenant-wide list) for every item, or could one read "
        "serve all items?",
        "a whole catalog or directory fetched once per id or per chunk and filtered to that item; a per-card or "
        "per-widget reload of the same data on one page",
        _REPEAT_NOT + "; the list of items is bounded to a handful by the caller",
        "cache"),
    "per_request_rebuild": _q(
        repeat.find_rebuild, 3, "full list rebuilt for each page",
        "This request either builds the full list from its reads and cuts the page in code, or runs a grouping or "
        "aggregate over the whole set (all history, every ledger line, every movement) and pages only its output, so the "
        "paginator's count and every page repeat the whole aggregate. " + _REPEAT_ASK +
        " Does page 2, a sort change or a search term repeat the full read, rebuild or aggregate? Paging in SQL does not "
        "make it cheap when the grouping under the page reads everything.",
        "a list endpoint that reads and joins every row (or several rollups) on each page, sort or search keystroke, "
        "where the page, order and filter could be applied in the query or the assembled set reused briefly; a balance, "
        "aging or valuation report that groups the whole history again for its count and for every page",
        _REPEAT_NOT + "; the full set is small by design (tens of rows, a chart of accounts); the cut is a final trim of an "
        "already bounded read; the aggregate reads a stored running balance or a bounded window",
        "cache"),
    "search_fullscan": _q(
        repeat.find_search, 2, "search that reads everything per term",
        "On this search path, does every term (each keystroke the client sends) read the whole table or directory and "
        "filter in code or with an unbounded match? " + _REPEAT_ASK +
        " Is there a minimum term length, a result limit, a filter pushed into the query or a client debounce?",
        "a search-as-you-type endpoint that loads the whole directory or catalog and filters in memory for each term; "
        "an unbounded ILIKE '%term%' with no LIMIT on a growing table",
        _REPEAT_NOT + "; the filter is pushed into an indexed query with a limit; the table is small by design",
        "cache"),
}
