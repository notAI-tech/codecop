"""Independent per-library probes: database call sites of a library, found by a plain regex over non-test source, so
the sites discovery does not find are counted in the coverage denominator instead of being absent.

A probe hit with no inventory call site in the same file within the site's lines +-2 (or a site up to 40 lines
below, for a builder kept in a variable) is "missed by discovery". A line two probes miss is one missed site. Probe
rules are kept precise. Extractors for libraries discovery does not read are added over time; the
probes stay as the independent count. Text rules only; no repository code runs.

`missed(root, call_sites)` -> {"missed": [{library, file, line}], "by_library": {lib: {hits, found, missed}}}.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections import Counter, defaultdict
from pathlib import Path

from ..mechanism import GEN_HEAD
from .base import is_test_path

TEST = re.compile(r"(^|/)(tests?|testdata|__tests__|__mocks__|page_tests|fixtures|testutils?|test_utils?|testhelpers?|"
                  r"test_helpers?|testing|spec|specs|e2e|cypress|playwright|mocks?|examples?|docs?|benchmarks?|bench|demo|samples?)(/|$)|"
                  r"(^|/)test_[^/]*$|_test\.[a-z]+$|(^|/)conftest\.py$|tests?\.rs$|[.-](test|spec|e2e|stories|integration-test|test-d)\.[a-z]+$|_spec\.rb$|Tests?\.(java|kt)$|IT\.java$")
SKIP_DIR = {".git", "node_modules", "vendor", "dist", "build", "target", ".next", "__pycache__", ".venv", "venv", "site-packages",
            "third_party", ".turbo", "coverage", "public", "static", "assets", "locale", "locales", "translations", "envs"}
MAX_FILE_BYTES = 3_000_000
FORWARD_LINES = 40


def P(lib, langs, rx, need=None, flags=re.S, rule=""):
    return {"lib": lib, "ext": langs, "rx": re.compile(rx, flags), "need": re.compile(need) if need else None, "rule": rule or rx}


PY, TS, GO, RS, JV, RB, EX = (".py",), (".ts", ".tsx", ".js", ".mjs", ".cjs"), (".go",), (".rs",), (".java", ".kt"), (".rb",), (".ex", ".exs")
PROBES = [
    P("django", PY, r"\b[A-Z]\w*\.(?:objects|_default_manager|_base_manager|all_objects)\b|\.(?:bulk_create|bulk_update|get_or_create|update_or_create|select_for_update|prefetch_related|select_related)\(",
      need=r"\bfrom django|\bimport django|models\.Model|rest_framework|from sentry|from posthog|from zerver|from saleor|from netbox|from (?:dcim|ipam|circuits|tenancy|extras|users|core|virtualization|wireless|vpn)\b",
      rule="Model.objects / manager access, or a queryset-only method (bulk_create, get_or_create, select_related, prefetch_related…), in a Django file. Lower bound: querysets passed between functions and related-manager access are not counted."),
    P("sqlalchemy", PY, r"\b\w*(?:session|sess|conn|connection|db|tx|engine|bind)\w*\.(?:execute|scalars|scalar|scalar_one|scalar_one_or_none|query|get|add|add_all|delete|merge|exec|stream|stream_scalars|bulk_insert_mappings|bulk_save_objects|bulk_update_mappings|run_sync|first|one)\(",
      need=r"\bsqlalchemy\b|\bsqlmodel\b", flags=re.S | re.I,
      rule="session/connection method that sends a statement (execute, scalars, query, get, add, delete, merge, exec…) in a file importing sqlalchemy or sqlmodel."),
    P("peewee", PY, r"\b[A-Z]\w*\.(?:select|get|get_or_none|create|insert|insert_many|update|delete|get_or_create|replace|replace_many|bulk_create|bulk_update|get_by_id|delete_by_id|raw|truncate_table)\(|\.execute_sql\(",
      need=r"\bpeewee\b|\bplayhouse\b|from frigate\.models", rule="Model.select/get/create/insert/update/delete… or execute_sql in a file importing peewee/playhouse (or the app's models module)."),
    P("tortoise", PY, r"\b[A-Z]\w*\.(?:filter|all|get|get_or_none|create|bulk_create|bulk_update|get_or_create|update_or_create|first|exclude|annotate|exists|raw)\(|\.execute_query(?:_dict)?\(|\.execute_script\(|await\s+\w+\.(?:save|delete)\(",
      need=r"\btortoise\b", rule="Model.filter/all/get/create… , await obj.save()/delete(), execute_query/execute_script in a file importing tortoise."),
    P("prisma_ts", TS, r"\.\s*\w+\s*\.\s*(?:findMany|findFirst|findUnique|findFirstOrThrow|findUniqueOrThrow|createMany|createManyAndReturn|updateMany|upsert|deleteMany|groupBy|aggregate)\(|\b\w*(?:prisma|Prisma|db|tx|client)\w*\s*\.\s*\w+\s*\.\s*(?:create|update|delete|count)\(|\$(?:queryRaw|executeRaw|queryRawUnsafe|executeRawUnsafe)\b",
      need=r"prisma|Prisma", rule="<client>.<model>.findMany/findFirst/findUnique/create/update/upsert/delete/count/aggregate/groupBy, or $queryRaw/$executeRaw, in a file that mentions prisma."),
    P("drizzle", TS, r"\b\w*(?:db|tx|trx|database|drizzle|conn)\w*\s*\.\s*(?:select|selectDistinct|selectDistinctOn|insert|update|delete|execute|\$count|batch|run|all|get)\(|\.query\.\w+\.(?:findMany|findFirst)\(",
      need=r"drizzle-orm|from ['\"]@[\w-]+/db|drizzle", flags=re.S | re.I, rule="db/tx .select/.insert/.update/.delete/.execute or db.query.<table>.findMany/findFirst in a file importing drizzle-orm (or the workspace db package)."),
    P("typeorm", TS, r"\b\w*(?:[rR]epo(?:sitory)?|[mM]anager|[dD]ataSource|queryRunner|QueryRunner|[cC]onnection)\w*\s*\.\s*(?:find|findOne|findOneBy|findBy|findAndCount|findAndCountBy|findOneOrFail|findOneByOrFail|save|insert|update|delete|remove|softDelete|softRemove|restore|count|countBy|upsert|createQueryBuilder|query|exist|exists|existsBy|increment|decrement|sum|average|minimum|maximum|clear)\(",
      need=r"typeorm|@n8n/db|@n8n/typeorm|twenty-orm|Repository<", rule="repository/manager/dataSource/queryRunner .find*/save/insert/update/delete/count/upsert/createQueryBuilder/query… in a file that imports typeorm (or the app's wrapper)."),
    P("sequelize", TS, r"\b[A-Z]\w*\s*\.\s*(?:findAll|findOne|findByPk|findAndCountAll|findOrCreate|findCreateFind|bulkCreate|upsert|destroy|scope|unscoped|findAllInBatches|findOrBuild)\(|\b[A-Z]\w*Model\s*\.\s*(?:create|update|count|sum|max|min|increment|decrement)\(|\bsequelize\w*\s*\.\s*query\(|\.(?:save|reload|destroy|increment|decrement)\(\s*\{\s*(?:transaction|hooks|silent|fields)",
      need=r"sequelize|@server/models|from ['\"]\.\./models|/models/", flags=re.S, rule="Model.findAll/findOne/findByPk/findOrCreate/bulkCreate/upsert/destroy/scope…, XModel.create/update/count, sequelize.query, or instance save/destroy with a transaction option."),
    P("knex", TS, r"\b(?:this\.)?(?:knex|trx|database|db\.knex|tx)\s*(?:<[^>]*>)?\s*\(\s*['\"`\w]|\b(?:this\.)?(?:knex|trx|database|db\.knex)\s*\.\s*(?:select|from|raw|insert|update|delete|del|with|count|batchInsert|table|into|first|pluck|truncate)\(|\.schema\.(?:createTable|alterTable|dropTable|hasTable|hasColumn|table|raw)\(",
      need=r"knex|Knex|bookshelf|objection", rule="knex('table') / trx('table') / database('table'), knex.select/from/raw/insert…, knex.schema.* in a file that mentions knex/bookshelf/objection."),
    P("bookshelf_objection", TS, r"\bmodels\.\w+\.(?:findOne|findAll|findPage|add|edit|destroy|forge|where|query|transaction|getFilteredCollection|raw_knex)\(|\b[A-Z]\w*\.query\(\s*(?:trx|\))|\.(?:\$query|\$relatedQuery|relatedQuery|fetchGraph|\$fetchGraph|withGraphFetched|withGraphJoined)\(",
      need=r"bookshelf|objection|ghost|models", rule="Bookshelf models.X.findOne/findAll/add/edit/destroy/forge… (Ghost) or Objection Model.query()/$query/$relatedQuery/withGraphFetched (Wiki.js)."),
    P("kysely", TS, r"\.\s*(?:selectFrom|insertInto|updateTable|deleteFrom|replaceInto|mergeInto)\(|\bsql\s*(?:<[^`]*?>)?`[^`]*`\s*\.\s*execute\(",
      need=r"kysely|Kysely|\bdb\b", rule=".selectFrom/.insertInto/.updateTable/.deleteFrom/.mergeInto, or sql`…`.execute(."),
    P("activerecord", RB, r"\b(?!(?:\w+::)*(?:\w*(?:Cache|Client|Service|Logger|Helper|Worker|Job|Stats|Config|Settings?|Policy|Serializer|Presenter|Mailer|Notifier|Util|Utils|Parser|Builder|Factory|Manager|Queue|Store)|Rails|Time|Date|DateTime|File|Dir|JSON|Set|Hash|Array|Struct|Integer|String|Regexp|Thread|Process|ENV|I18n|Redis|Sidekiq|URI|Net|Faraday|Nokogiri|CSV|YAML|Kernel|Math|Random|SecureRandom|Digest|Base64|OpenSSL|Concurrent|Mime|Rack|Pathname|IO|Oj|Addressable|HTTP|Zip|Tempfile|FileUtils|Benchmark|Float|Symbol|Enumerator|Range|Comparable|Marshal|Signal|ObjectSpace|GC|Module|Class|Object|Paperclip|ActionController|ActionView|ActiveSupport|ActionMailer|ActiveJob|ActionDispatch)\.)[A-Z]\w*(?:::[A-Z]\w*)*\.(?:where|find|find_by|find_by!|find_each|find_in_batches|in_batches|joins|left_joins|left_outer_joins|includes|preload|eager_load|order|reorder|pluck|pick|count|exists\?|create|create!|update_all|delete_all|destroy_all|insert_all|insert_all!|upsert_all|upsert|insert|first|first!|last|all|select|group|find_or_create_by|find_or_create_by!|find_or_initialize_by|create_or_find_by|find_by_sql|sum|maximum|minimum|average|ids|take|distinct|not|unscoped|with_deleted|limit|having|from|lock|none|find_sole_by|where\.not|delete|destroy|update)\b(?![:\w])|\b(?:connection|ActiveRecord::Base\.connection|ApplicationRecord\.connection)\.(?:execute|exec_query|select_all|select_value|select_values|select_rows|select_one|exec_update|exec_delete|exec_insert)\b",
      need=None, rule="Constant.where/find/find_by/joins/includes/pluck/count/create/update_all/insert_all/… (class-level query methods) or connection.execute/exec_query/select_* in app/lib Ruby. Lower bound: instance save/update/destroy, scopes and association loads are not counted."),
    P("gorm", GO, r"\.\s*(?:Find|First|Last|Take|Create|Save|Updates|Update|UpdateColumn|UpdateColumns|Delete|Count|Scan|Pluck|Exec|Row|Rows|FirstOrCreate|FirstOrInit|CreateInBatches|FindInBatches|Association)\(",
      need=r"gorm\.io/gorm|jinzhu/gorm|\*gorm\.DB|gorm\.DB", rule="a chain finisher .Find/.First/.Take/.Create/.Save/.Update(s)/.Delete/.Count/.Scan/.Pluck/.Exec/.Row(s)/.FirstOrCreate… in a Go file that imports gorm. Schema setup and known non-GORM receivers are excluded."),
    P("sqlc", GO, r"^const \w+ = `-- name: \w+", need=r"Code generated by sqlc", flags=re.M, rule="one generated query constant (`const x = `-- name: …`) in a file generated by sqlc."),
    P("squirrel", GO, r"(?:[bB]uilder\w*(?:\(\))?|\bsq|\bpsql|squirrel|StatementBuilder\w*|\bqb|[qQ]uery)\s*\.\s*(?:Select|Insert|Update|Delete|Replace)\(",
      need=r"Masterminds/squirrel|mattermost/squirrel|lann/squirrel", rule="builder start sq/psql/…Builder().Select/Insert/Update/Delete( in a Go file importing squirrel."),
    P("goqu", GO, r"\bgoqu\.(?:From|Insert|Update|Delete|Select|Dialect)\(|\.\s*(?:From|Insert|Update|Delete|Truncate)\(\s*(?:goqu\.|\")", need=r"doug-martin/goqu", rule="goqu.From/Insert/Update/Delete/Select in a file importing goqu."),
    P("bun", GO, r"\.\s*(?:NewSelect|NewInsert|NewUpdate|NewDelete|NewRaw|NewMerge|NewValues|NewCreateTable|NewDropTable|NewCreateIndex|NewTruncateTable|NewAddColumn)\(",
      need=r"uptrace/bun|go-pg/pg|uptrace/go-clickhouse", rule=".NewSelect/.NewInsert/.NewUpdate/.NewDelete/.NewRaw/.NewMerge… in a file importing bun (or go-clickhouse/ch)."),
    P("xorm", GO, r"(?:GetEngine\([^)]*\)|\b(?:sess|e|x|engine|session|sqlSess)\b)(?:\s*\.\s*\w+\((?:[^()]|\([^()]*\))*\))*?\s*\.\s*(?:Find|Get|Insert|InsertOne|Update|Delete|Count|Exist|Iterate|Exec|FindAndCount|SumInt|Sum|Sums|Truncate|Query|QueryString|QueryInterface|Rows)\(",
      need=r"xorm\.io|models/db\"|go-xorm", rule="a chain from db.GetEngine(ctx)/sess/e/x ending in .Find/.Get/.Insert/.Update/.Delete/.Count/.Exist/.Iterate/.Exec/… in a file importing xorm (or gitea's models/db)."),
    P("ent", GO, r"\.\s*[A-Z]\w+\s*\.\s*(?:Query|Create|CreateBulk|Update|UpdateOne|UpdateOneID|Delete|DeleteOne|DeleteOneID|Get|GetX|MapCreateBulk)\(",
      need=r"/ent\"|/ent/|entgo\.io", rule="client.<Type>.Query/Create/CreateBulk/Update/UpdateOne(ID)/Delete/Get in a Go file importing an ent package."),
    P("go_sql_raw", GO, r"\.\s*(?:QueryContext|QueryRowContext|ExecContext|QueryRow|QueryxContext|QueryRowxContext|GetContext|SelectContext|NamedExecContext|NamedQueryContext|SendBatch|CopyFrom|PrepareContext|PrepareBatch|AsyncInsert)\(\s*[^)\s]|\b\w*(?:db|DB|pool|Pool|conn|Conn|tx|Tx|pg|stmt)\w*\s*\.\s*(?:Query|Exec|Get|Select|NamedExec|NamedQuery|Queryx|MustExec|Prepare)\(\s*[^)\s]",
      need=r"database/sql|jackc/pgx|jmoiron/sqlx|ClickHouse/clickhouse-go|mattn/go-sqlite3|modernc\.org/sqlite|lib/pq|go-sql-driver", rule="driver call .QueryContext/.ExecContext/.QueryRow/.Query/.Exec/.Get/.Select/SendBatch/CopyFrom/PrepareBatch on a db/pool/conn/tx in a file importing database/sql, pgx, sqlx or clickhouse-go (generated sqlc files excluded)."),
    P("diesel", RS, r"\.\s*(?:load|get_result|get_results|first|execute|load_stream|load_iter)(?:::<[^;()]*?>)?\(\s*(?:&mut\s+)?\*?\*?&?\w*(?:conn|pool|db|tx|connection|self\.\w+)\w*",
      need=r"\bdiesel\b|diesel_async|lemmy_db_schema|crates_io_database", rule=".load/.get_result(s)/.first/.execute/.load_stream(conn) in a Rust file using diesel."),
    P("seaorm", RS, r"\.\s*(?:all|one|exec|exec_with_returning|exec_without_returning|count|insert|update|delete|save|stream|paginate|fetch_page|num_items|into_model|execute|query_one|query_all|insert_many)\(\s*(?:&mut\s+)?&?\*?\w*(?:db|conn|txn|transaction|self\.\w+|sql_pool|pool)\w*",
      need=r"sea_orm|sea_query", rule=".all/.one/.exec/.count/.insert/.update/.delete/.save/.paginate(db) in a Rust file using sea_orm."),
    P("sqlx_rust", RS, r"\bsqlx::query\w*!?\s*(?:::<[^;()]*?>)?\(|\bquery(?:_as|_scalar|_file|_file_as|_file_scalar|_as_unchecked|_unchecked)?!\(|\bQueryBuilder(?:::<[^>]*>)?::new\(|(?<![.\w])(?:query|query_as|query_scalar)(?:::<[^;()]*?>)?\(\s*(?:&\w*(?:sql|query|stmt|SQL|QUERY)|r#?\"|\"|\w*(?:sql|query|stmt|SQL|QUERY))",
      need=r"\bsqlx\b", rule="sqlx::query*/query*!/QueryBuilder::new/query(_as|_scalar)(… in a Rust file using sqlx."),
    P("jpa_spring", JV, r"@(?:Query|NamedQuery|NamedNativeQuery|Modifying)\s*\(|\b(?:entityManager|em|session|getEntityManager\(\))\s*\.\s*(?:createQuery|createNativeQuery|createNamedQuery|find|persist|merge|remove|getReference|createStoredProcedureQuery|createCriteriaUpdate|createCriteriaDelete)\(|(?m:^[ \t]*(?!return\b)(?:[\w<>\[\],.?]+[ \t]+)+(?:find|read|get|query|search|stream|count|exists|delete|remove)\w*By\w*\s*\([^;{}=]*\)\s*;)|\.\s*getCriteriaBuilder\(\)",
      need=r"jakarta\.persistence|javax\.persistence|springframework\.data|JpaRepository|CrudRepository|EntityManager|hibernate", rule="@Query/@NamedQuery, EntityManager.createQuery/createNamedQuery/find/persist/merge/remove, a derived Spring Data method declaration (findBy…/countBy…/deleteBy…;), or getCriteriaBuilder()."),
    P("spring_jdbc", JV, r"\b\w*(?:jdbc|Jdbc|template|Template)\w*\s*\.\s*(?:query|queryForObject|queryForList|queryForMap|queryForRowSet|queryForStream|update|batchUpdate|execute|call)\(|\.\s*(?:prepareStatement|prepareCall|createStatement|executeQuery|executeUpdate)\(",
      need=r"java\.sql|JdbcTemplate|jdbc|r2dbc", rule="JdbcTemplate.query*/update/batchUpdate/execute, JDBC prepareStatement/createStatement/executeQuery/executeUpdate, or R2DBC connection.createStatement."),
    P("jooq", JV, r"\b\w*(?:dsl|DSL|ctx|create|context|jooq|Context|db|tx|configuration\.dsl\(\)|using\([^)]*\))\w*\s*\.\s*(?:selectFrom|select|selectDistinct|selectCount|selectOne|insertInto|update|deleteFrom|mergeInto|fetchCount|fetchExists|batch|batchInsert|batchUpdate|with|withRecursive|fetch|fetchOne|execute|truncate|resultQuery|query)\(",
      need=r"org\.jooq", rule="DSLContext .select*/.insertInto/.update/.deleteFrom/.mergeInto/.fetch*/.batch*/.with( in a file importing org.jooq."),
    P("querydsl", JV, r"\.\s*(?:fetch|fetchOne|fetchFirst|fetchCount|fetchResults|execute)\(\s*\)",
      need=r"import\s+(?:static\s+)?com\.querydsl\.", rule="a QueryDSL terminal call .fetch()/.fetchOne()/.fetchFirst()/.fetchCount()/.fetchResults()/.execute() in a file importing com.querydsl."),
    P("mybatis_xml", (".xml",), r"<(?:select|insert|update|delete)\s+id=", need=r"<mapper\b|mybatis", rule="one <select|insert|update|delete id=…> statement in a MyBatis mapper XML."),
    P("mybatis_java", JV, r"@(?:Select|Insert|Update|Delete)\s*\(\s*(?:\{|\"|value\s*=)|@(?:SelectProvider|InsertProvider|UpdateProvider|DeleteProvider)\s*\(|\bnew\s+(?:Lambda)?(?:Query|Update)Wrapper\b|\b\w*(?:Mapper|mapper)\s*\.\s*(?:select\w*|insert\w*|update\w*|delete\w*|query\w*|count\w*|batch\w*)\(",
      need=r"org\.apache\.ibatis|baomidou|mybatis|Mapper", rule="@Select/@Insert/@Update/@Delete, MyBatis-Plus QueryWrapper/UpdateWrapper, or a call mapper.select*/insert*/update*/delete*( on a *Mapper/*Dao."),
    P("jdbi", JV, r"@(?:SqlQuery|SqlUpdate|SqlBatch|SqlCall|SqlScript)\b|\.\s*(?:createQuery|createUpdate|createCall|createScript|prepareBatch)\(",
      need=r"org\.jdbi", rule="@SqlQuery/@SqlUpdate/@SqlBatch or handle.createQuery/createUpdate/prepareBatch (JDBI)."),
    P("ecto", EX, r"\b\w*Repo\.(?:all|one|one!|get|get!|get_by|get_by!|insert|insert!|insert_all|update|update!|update_all|delete|delete!|delete_all|aggregate|exists\?|stream|preload|query|query!|insert_or_update|insert_or_update!|reload|reload!|paginate|checkout)\b",
      need=None, rule="<X>Repo.all/one/get/get_by/insert/insert_all/update/update_all/delete/delete_all/aggregate/exists?/preload/query… in Elixir."),
    P("dbt", (".sql",), r"\A", need=r"\{\{\s*(?:ref|source|config)\s*\(", rule="one dbt model: a .sql file that calls {{ ref() }} / {{ source() }} / {{ config() }}."),
    P("py_raw", PY, r"\b\w*(?:cursor|cur|conn|connection|client|db|pool|database|ch|clickhouse|pg|sqlite)\w*\.(?:execute|executemany|fetch|fetchrow|fetchval|fetch_all|fetch_one|fetch_val|executescript|query|query_df|command|insert|copy_records_to_table|query_arrow|query_np|raw_query)\(\s*(?:f?[\"']{1,3}|\w*(?:sql|query|stmt|SQL|QUERY)\w*)",
      need=r"psycopg|asyncpg|sqlite3|aiosqlite|clickhouse|pymysql|MySQLdb|databases|duckdb|aiopg|snowflake|\bdjango\.db\b", flags=re.S | re.I, rule="cursor/connection/client .execute/.executemany/.fetch*/.query/.command( with a string or a *sql*/*query* variable, in a file importing a Python driver."),
    P("ts_raw", TS, r"\b\w*(?:pool|client|pg|conn|connection|db|sql|clickhouse|ch|database|knex|tx)\w*\s*\.\s*(?:query|unsafe|execute|exec|command|run|all|get|prepare|none|one|oneOrNone|many|manyOrNone|any|result|multi)\(\s*(?:`|['\"]\s*(?:SELECT|INSERT|UPDATE|DELETE|WITH|CREATE|select|insert|update|delete|with)|\{\s*(?:query|text|sql)\s*:|\w*(?:sql|query|stmt|SQL|QUERY)\w*\s*[,)])",
      need=r"['\"](?:pg|postgres|mysql2?|better-sqlite3|sqlite3?|@clickhouse/client|pg-promise|@neondatabase/serverless|slonik|@libsql/client|node:sqlite|pg-pool)['\"]|clickhouse|Pool\b", flags=re.S, rule="pool/client/db .query/.unsafe/.execute/.exec/.command/.run/.prepare( with a template string, a SQL string, {query|text|sql:…} or a *sql*/*query* variable."),
]
LANG_EXT = {e for p in PROBES for e in p["ext"]}


def walk(root: Path):
    tracked = None
    if (root / ".git").exists():       # CodeCop reads git-tracked files only: the probes do the same
        out = subprocess.run(["git", "-C", str(root), "ls-files"], capture_output=True, text=True).stdout
        tracked = set(out.splitlines()) or None
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in SKIP_DIR and not d.startswith(".")]
        for fn in fns:
            ext = os.path.splitext(fn)[1]
            if ext in LANG_EXT:
                p = os.path.join(dp, fn)
                rel = os.path.relpath(p, root)
                if tracked is not None and rel not in tracked:
                    continue
                if is_test_path(rel) or TEST.search(rel) or fn.endswith((".min.js", ".d.ts", ".bundle.js")) or ext in (".js", ".mjs", ".cjs") and "/dist" in rel:
                    continue
                yield p, rel, ext


MANIFESTS = {"package.json", "go.mod", "Gemfile", "requirements.txt", "pyproject.toml", "setup.py", "setup.cfg", "pom.xml", "build.gradle",
             "build.gradle.kts", "Cargo.toml", "mix.exs", "Pipfile", "libs.versions.toml", "requirements-dev.txt", "uv.lock"}
# a probe runs only in a repo whose dependency manifests name the library
DEP = {"django": r"(?i)\bdjango\b", "sqlalchemy": r"(?i)sqlalchemy|sqlmodel", "peewee": r"(?i)peewee", "tortoise": r"(?i)tortoise",
       "prisma_ts": r"prisma", "drizzle": r"drizzle-orm", "typeorm": r"\"typeorm\"|@nestjs/typeorm|@n8n/typeorm", "sequelize": r"\"sequelize(?:-typescript)?\"",
       "knex": r"\"knex\"", "bookshelf_objection": r"\"bookshelf\"|\"objection\"", "kysely": r"\"kysely\"", "gorm": r"gorm\.io/gorm|jinzhu/gorm",
       "squirrel": r"squirrel", "goqu": r"doug-martin/goqu", "bun": r"uptrace/bun|go-pg/pg", "xorm": r"xorm", "ent": r"entgo\.io|/ent\b",
       "diesel": r"\bdiesel", "seaorm": r"sea-orm|sea_orm", "sqlx_rust": r"\bsqlx\b", "jooq": r"jooq", "querydsl": r"querydsl", "mybatis_xml": r"(?i)mybatis",
       "mybatis_java": r"(?i)mybatis", "jdbi": r"jdbi", "jpa_spring": r"(?i)hibernate|spring-data|jakarta\.persistence|javax\.persistence|spring-boot-starter-data-jpa|quarkus-hibernate|eclipselink|datanucleus", "ecto": r"\becto\b", "dbt": None}


def manifests(root: Path) -> str:
    buf = []
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in SKIP_DIR and not d.startswith(".")]
        for fn in fns:
            if fn in MANIFESTS:
                try:
                    buf.append(open(os.path.join(dp, fn), "r", errors="ignore").read(400_000))
                except OSError:
                    pass
    return "\n".join(buf)


def probe_repo(root: Path) -> dict[str, list[tuple[str, int, str]]]:
    hits: dict[str, list] = defaultdict(list)
    man = manifests(root)
    off = {lib for lib, rx in DEP.items() if rx and not re.search(rx, man)}
    models = _ar_models(root) if "activerecord" not in off else set()
    for p, rel, ext in walk(root):
        try:
            if os.path.getsize(p) > MAX_FILE_BYTES:
                continue
            text = open(p, "r", errors="ignore").read()
        except OSError:
            continue
        gen = bool(GEN_HEAD.search(text[:600]))
        for pr in PROBES:
            if ext not in pr["ext"] or pr["lib"] in off:
                continue
            if pr["need"] is not None and not pr["need"].search(text):
                continue
            if pr["lib"] == "activerecord" and not re.search(r"^(app|lib|config/initializers)/", rel):
                continue
            if pr["lib"] in ("go_sql_raw", "gorm", "squirrel", "ent", "xorm") and gen:
                continue
            if pr["lib"] == "dbt":
                hits["dbt"].append((rel, 1, text[:80].replace("\n", " ")))
                continue
            if pr["lib"] == "mybatis_xml" and "<mapper" not in text:
                continue
            spans = _rust_test_spans(text) if ext == ".rs" else ()
            non_gorm = _non_gorm(text) if pr["lib"] == "gorm" else set()
            for m in pr["rx"].finditer(text):
                if m.start() in non_gorm:
                    continue
                if any(a <= m.start() < b for a, b in spans):
                    continue          # inside a `#[cfg(test)] mod tests { .. }` block: test code, like a test file
                if _not_a_statement(pr["lib"], m, text, models):
                    continue
                line = text.count("\n", 0, m.end()) + 1
                ls = text.rfind("\n", 0, m.start()) + 1
                src_line = text[ls:text.find("\n", m.end()) if text.find("\n", m.end()) > 0 else len(text)]
                stripped = src_line.lstrip()
                if stripped.startswith(("//", "#", "*", "/*", "--")) and pr["lib"] != "mybatis_xml":
                    continue
                hits[pr["lib"]].append((rel, line, " ".join(src_line.split())[:170]))
    # one hit per (lib, file, line)
    return {k: sorted(set(v)) for k, v in hits.items()}


def _non_gorm(text: str) -> set[int]:
    """Definite non-GORM calls only. A cache-like variable name on its own tells us nothing."""
    ignored = set()
    if re.search(r'(?m)^\s*(?:import\s+)?"os"', text):
        ignored.update(m.end() for m in re.finditer(r'\bos(?=\.Create\()', text))
    if '"gorm.io/gorm"' in text:
        # v2 Count requires a destination, Update a column and value. An interface
        # with a different signature is a wrapper, not another execution site.
        ignored.update(m.start() for m in re.finditer(r'\.(?:Count\(\s*\)|Update\(\s*[\w.]+\s*\))', text))
    # Resolve cache fields on the declaring struct only. A different struct in
    # the same file could use the same field name for a real transaction.
    cache_fields = {}
    for decl in re.finditer(r'(?ms)^type\s+(\w+)\s+struct\s*\{([^}]*)\}', text):
        fields = re.findall(r'(?m)^\s*(\w+)\s+\*?\w*cache\.Cache\b', decl[2], re.I)
        if fields:
            cache_fields[decl[1]] = set(fields)
    if cache_fields:
        for method in re.finditer(r'(?ms)^func\s+\((\w+)\s+\*?(\w+)\)\s+\w+.*?(?=^func\s|\Z)', text):
            for field in cache_fields.get(method[2], ()):
                receiver = re.compile(r'\b' + re.escape(method[1] + "." + field) + r'(?=\.Delete\()')
                ignored.update(m.end() for m in receiver.finditer(text, method.start(), method.end()))
    return ignored


AR_CLASS = re.compile(r"^\s*class\s+((?:\w+::)*\w+)\s*<\s*((?:::)?(?:\w+::)*\w+)", re.M)
AR_ROOTS = {"ApplicationRecord", "Base", "ActiveRecord::Base"}


def _ar_models(root: Path) -> set[str]:
    """Last names of the ActiveRecord model classes (`class X < ApplicationRecord`, and their subclasses)."""
    edges: list[tuple[str, str]] = []
    for p, rel, ext in walk(root):
        if ext != ".rb":
            continue
        try:
            text = open(p, "r", errors="ignore").read()
        except OSError:
            continue
        edges += [(a.split("::")[-1], b.lstrip(":")) for a, b in AR_CLASS.findall(text)]
    models: set[str] = set()
    for a, b in edges:
        if b in ("ApplicationRecord", "ActiveRecord::Base") or b.endswith("Record") and b != "Record":
            models.add(a)
    for _ in range(6):
        grew = {a for a, b in edges if b.split("::")[-1] in models} - models
        if not grew:
            break
        models |= grew
    return models


AR_BLOCK = re.compile(r"\s*(?:\{|do\b|\(&)")
SA_SESSION_ONLY = ("get", "add", "add_all", "delete", "merge", "first", "one", "query")
STATEMENT_START = re.compile(r"\s*\(?\s*['\"`]\s*(?:select|with|insert|update|delete|explain|copy)\b", re.I)


def _not_a_statement(lib: str, m: re.Match, text: str, models: set[str]) -> bool:
    """Probe hits that send no statement: Ruby Enumerable calls on constants (`FIELDS.find { }`), `X.none`, factory
    `.from(..)`, classes that are not models; knex schema building (DDL) and `raw('coalesce(..)')` select fragments;
    `.get(..)` / `.add(..)` on a dict or a connection map rather than a SQLAlchemy session."""
    hit = m.group(0)
    if lib == "activerecord":
        mm = re.match(r"((?:\w+::)*\w+)\.([\w!?]+)", hit)
        if mm is None or hit.startswith(("connection", "ActiveRecord::Base", "ApplicationRecord")):
            return False
        last, meth = mm.group(1).split("::")[-1], mm.group(2)
        if last.isupper() or meth in ("none", "from") or AR_BLOCK.match(text, m.end()):
            return True
        return bool(models) and last not in models
    if lib == "knex":
        if ".schema." in hit:
            return True
        if hit.endswith("raw("):
            return re.match(r"\s*['\"`]", text[m.end():m.end() + 200]) is not None and not STATEMENT_START.match(text, m.end() - 1)
        return False
    if lib == "sqlalchemy":
        mm = re.search(r"([\w.]*)\.(\w+)\($", hit)
        # Session.get(entity, key) needs a mapped entity. String keys here are HTTP paths or dictionary lookups.
        if mm and mm.group(2) == "get" and re.match(r"""\s*['"]""", text[m.end():m.end() + 100]):
            return True
        if mm and mm.group(2) in SA_SESSION_ONLY:
            return not re.search(r"(?i)(?:^|[._])(?:session|sess|db\.session|s)$|session$", mm.group(1))
    return False


RUST_TEST_MOD = re.compile(r"#\[cfg\(test\)\]\s*(?:#\[[^\]]*\]\s*)*(?:pub(?:\([^)]*\))?\s+)?mod\s+\w+\s*\{")


def _rust_test_spans(text: str) -> list[tuple[int, int]]:
    """Byte spans of inline `#[cfg(test)] mod x { .. }` blocks (braces counted; strings are not parsed, which is
    close enough for where a probe hit falls)."""
    spans = []
    for m in RUST_TEST_MOD.finditer(text):
        depth, i = 1, m.end()
        while i < len(text) and depth:
            c = text[i]
            depth += (c == "{") - (c == "}")
            i += 1
        spans.append((m.start(), i))
    return spans


def missed(root: Path | None, call_sites: list[dict]) -> dict:
    """The probe hits no inventory call site accounts for. Test sites of the inventory do not count as found (the
    probes skip test files too). {"missed": [{library, file, line}], "by_library": {lib: {hits, found, missed, missed_new}},
    "rules": n}. A line two probes miss (a raw call inside an ORM file) is one missed site."""
    by_file: dict[str, list[dict]] = defaultdict(list)
    for s in call_sites:
        if not s.get("is_test") and s.get("role") != "test":
            by_file[s.get("file") or ""].append(s)

    def obtained(s: dict) -> bool:
        if s.get("obtained"):
            return s["obtained"] == "obtained"
        from ..mechanism import obtained_of
        return obtained_of(s.get("sql") or "") == "obtained"

    hits = probe_repo(root) if root and root.exists() else {}
    test_files = {s["file"] for s in call_sites if s.get("file") and s.get("is_test")} - by_file.keys()
    claimed: set[tuple[str, int]] = set()
    forward: set[int] = set()
    out_missed: list[dict] = []
    by_library: dict[str, dict] = {}
    for lib, rows in hits.items():
        rows = [r for r in rows if r[0] not in test_files]
        cov: Counter = Counter()
        lost: list[tuple[str, int]] = []
        used_sqlc: dict[str, int] = defaultdict(int)
        for rel, line, _src in rows:
            best = None
            if lib == "sqlc":
                # the generated constant and the generated method that sends it are far apart: one inventory site of
                # the file covers one generated query
                fs = by_file.get(rel, [])
                if used_sqlc[rel] < len(fs):
                    best = fs[used_sqlc[rel]]
                    used_sqlc[rel] += 1
            for s in (by_file.get(rel, ()) if lib != "sqlc" else ()):
                if s.get("access_method") and not s["line"] <= line <= s["end_line"]:
                    continue  # evidence for a specific call cannot account for nearby operations
                if lib == "go_sql_raw" and line in (s.get("built") or {}).get("execution_lines", ()):
                    best = s     # execution of a prepared statement already inventoried at its definition
                    break
                if s["line"] - 2 <= line <= (s.get("end_line") or s["line"]) + 2:
                    if best is None or obtained(s) > obtained(best):
                        best = s
            if best is None and lib not in ("dbt", "mybatis_xml", "sqlc"):
                # a builder kept in a variable and sent some lines below: the inventory's site is the sending call.
                # One later site covers one such start.
                for s in sorted(by_file.get(rel, ()), key=lambda s: s["line"]):
                    if not s.get("access_method") and line < s["line"] <= line + FORWARD_LINES and id(s) not in forward:
                        forward.add(id(s))
                        best = s
                        break
            if lib == "dbt" and best is None and by_file.get(rel):
                best = by_file[rel][0]
            if best is None:
                cov["missed"] += 1
                lost.append((rel, line))
            else:
                cov["found"] += 1
        new = [(rel, line) for rel, line in lost if (rel, line) not in claimed]
        claimed.update(new)
        out_missed += [{"library": lib, "file": rel, "line": line} for rel, line in new]
        by_library[lib] = {"hits": len(rows), "found": cov["found"], "missed": cov["missed"], "missed_new": len(new)}
    return {"missed": out_missed, "by_library": by_library, "rules": len(PROBES)}
