## Sizes: how many bytes a value takes
Row width decides what a query costs as much as row count does. A query that selects a 30 kB payload reads thousands of times more bytes per row than one that selects an id, and the engine fits fewer wide rows into each unit it reads (a granule, a page), so even the number of rows read changes. A sandbox whose payload columns are 40 bytes wide measures a different query.

For every column you list whose value is a string, JSON, an array or a blob, give:
- `content`: what the value is. One of `id`, `uuid` (36 characters), `hash` (hex digest), `email`, `url`, `name`, `enum`, `json` (a serialized object or event), `tool_call` (arguments or result of a tool or function call), `llm_messages` (a list of chat messages: a prompt with its history), `llm_response` (one model reply), `text` (prose), `html`, `code`, `base64`, `ciphertext` (encrypted or random bytes: does not compress), `user_agent`, `ip`, `path`, `other`.
- `typical_bytes`: the size of an ordinary value in bytes (the median), as stored, uncompressed.
- `large_bytes`: the size of a large value (about the 99th percentile). For payloads this is usually 10 to 100 times the typical size.
- `size_basis`: one sentence: the evidence, with file and line, or "general knowledge of <what>".
- `size_confidence`: high, medium or low.
Give them for kinds `key`, `unique` and `categorical` too when the value is a string (a tenant id that is a uuid: content `uuid`, 36). For kind `text` they replace `avg_len`.

How to estimate, in this order:
1. The write path. Find where the row is written: the INSERT site, the struct or model that maps to the column, the producer of the message that becomes the row. See what is serialized into the column (a whole request body? a list of messages? one field?) and whether the writer truncates or caps it. A limit in the writer bounds the stored size. A truncation in a reader (`[:1500]` before display) says nothing about what is stored.
2. If nothing in this repository writes the table (another service does), say so in `size_basis` and estimate from what the value is.
3. What such values weigh in practice. Reference points, uncompressed:
   - uuid 36; sha256 hex 64; email 20 to 30; URL 60 to 150; user agent 90 to 150; enum label 5 to 20; IPv4 text 7 to 15.
   - tool-call arguments: typical 100 to 500 bytes, large 5 kB.
   - tool or function results (file contents, search results, API responses, query results): typical 2 to 10 kB, large 200 kB to several MB. Their mean is often 20 to 50 kB because of the tail.
   - a chat request with its message history, system prompt and tool definitions: typical 5 to 30 kB, large 200 kB to 1 MB.
   - one model reply: typical 0.5 to 2 kB, large 20 kB.
   - a raw event or webhook body as JSON: typical 1 to 5 kB, large 50 kB. An audit or compliance event with embedded content: 2 to 10 kB.
   - a preview or title cut by the writer: the cut length is the large size; the typical size is well below it.
   - HTML of a page 30 to 100 kB; a stack trace 1 to 5 kB; an encrypted header set or token 100 bytes to 1 kB.
`typical_bytes` is the median, not the mean: the generator adds the long tail up to `large_bytes` itself, which makes the mean two to four times the median. So do not put the tail into the typical size. The two usual mistakes are (a) a typical size taken from the top of a range, which the tail then multiplied, and (b) optional columns: a JSON or text column with a DEFAULT of `''`, `'{}'` or `'[]'`, or one filled only for some kinds of rows (errors, attachments, annotations, findings), is empty in most rows. Give such a column the size of its empty value as typical (0 to 2 bytes) and the filled size as large. Columns that every row fills (the request, the response, the raw event) are the ones that carry the row's weight: spend your effort on those. Sizes of ids and enums are known exactly; state them with high confidence.

Also list, as kind `text` with its sizes, every other column of the table that you expect to average more than about 200 bytes, even when no candidate reads it: it is part of the row, and the row's width decides how many rows the engine reads together.
