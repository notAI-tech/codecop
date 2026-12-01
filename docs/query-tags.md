# Tagging queries with their call site

CodeCop finds the place in code of a statement production ran by matching its text with the SQL the code holds. That
fails for SQL the code assembles at run time (a query builder, a filter built in a helper, a `.sql` file with run-time
parts): the server logs the assembled statement, and no string in the code looks like it. A tag the application sets
on the query travels with it into the query log and places it exactly.

## The tag

```
codecop:<path>:<line>      the file and line of the call that sends the query    codecop:src/reports/daily.go:88
codecop:<function>         the function that builds it                           codecop:BuildReport
```

- Letters, digits and `_ . : / -`, at most 80 characters after `codecop:`. Anything else ends the tag.
- A tag written before the rename (formerly qopt), `qopt:<tag>`, is read the same way.
- Put it anywhere in the query's `log_comment` (ClickHouse). Text before or after it is allowed and is never read by
  `ch.workload.tags`: only the part that matches `codecop:<tag>` leaves the server.
- `<path>` may be relative to the repository root or any trailing part of it. A tag on a line inside a call site's
  lines, or up to 30 lines below its first line, names that call site. `<function>` names the call sites whose function
  is called so (`Repo.Find` is named by `Find`).
- A tag that names two call sites with different SQL places the statement at "one of 2 places", never at one of them.
  A tag copied to a second function does that too: keep each tag on its own call site.

`codecop db pull` reads the tags with `ch.workload.tags` (switched by `[db_pull] tags`). The match then gives every
statement it places the grade `tag` (`located: tag`), and it is benchmarked like a statement matched by its text.

## Labels the code already sets

Many applications already label their queries (`SETTINGS log_comment = 'daily_report'`). The query log shows
such statements with `SETTINGS log_comment = ?` in their text: the server masks the value there, so CodeCop reads the
label from the `log_comment` column instead, with `ch.workload.comments` (`[db_pull] comments`). Those labels stay on
the machine that ran the pull: they are free text and can hold a value. Shapes whose text carries
`SETTINGS log_comment = ?` are marked `labelled_in_text` in `db_workload.json`; the matcher ignores the clause.

## Setting it

Go (clickhouse-go v2): a context with the setting, once per call site.

```go
import "github.com/ClickHouse/clickhouse-go/v2"

func tagged(ctx context.Context) context.Context {
    _, file, line, _ := runtime.Caller(1)          // the caller's file and line
    return clickhouse.Context(ctx, clickhouse.WithSettings(clickhouse.Settings{
        "log_comment": fmt.Sprintf("codecop:%s:%d", trimToRepo(file), line),
    }))
}

rows, err := conn.Query(tagged(ctx), sql, args...)
```

Python (clickhouse-connect):

```python
import inspect, os

def tagged():
    frame = inspect.stack()[1]
    return {"log_comment": f"codecop:{os.path.relpath(frame.filename, REPO_ROOT)}:{frame.lineno}"}

client.query(sql, parameters=params, settings=tagged())
```

TypeScript (@clickhouse/client):

```ts
await client.query({
  query: sql,
  query_params: params,
  clickhouse_settings: { log_comment: "codecop:src/reports/daily.ts:42" },
});
```

Any ClickHouse client: `... SETTINGS log_comment = 'codecop:src/reports/daily.ts:42'` at the end of the statement.

PostgreSQL keeps no per-query label in `pg_stat_statements`; a trailing comment `/* codecop:src/x.py:12 */` is kept in
the text of the first statement of a shape, but this is not read yet.
