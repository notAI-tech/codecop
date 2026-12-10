"""CodeCop's own program for the bind-parameter ceiling (kinds/scale/bindlimit.py): one Python driver, the library's id-list
construct against the sandbox's tables, as written and in the two fixed forms. Nothing of the repository runs here.

stdin: {construct, dsn, groups: [{g, n}], extra, forms, timeout_s}
stdout: one JSON line {versions, python, results: [{g, n, ids, form, ok, rows, hash, ms, error}]}
Tables (seeded by CodeCop): codecop_bind_src(id uuid, g int), codecop_bind_tgt(id uuid, ref uuid, g int).
"""

import asyncio
import hashlib
import json
import sys
import time
from importlib import metadata


def hash_of(ids) -> str:
    return hashlib.sha256("\n".join(sorted(str(i) for i in ids)).encode()).hexdigest()[:16]


def short(e) -> str:
    return (str(e).splitlines() or [type(e).__name__])[0][:200]


def version(dist: str) -> str:
    try:
        return metadata.version(dist)
    except metadata.PackageNotFoundError:
        return ""


def raw_asyncpg(dsn, extra):
    import asyncpg

    async def q(sql, *args):
        c = await asyncpg.connect(dsn)
        try:
            return [r[0] for r in await c.fetch(sql, *args)]
        finally:
            await c.close()

    def as_written(g, ids):
        cond = "".join(f"g = ${i + 1} AND " for i in range(extra))
        ph = ",".join(f"${extra + i + 1}" for i in range(len(ids)))
        return q(f"SELECT id FROM codecop_bind_tgt WHERE {cond}ref IN ({ph})", *([g] * extra), *ids)

    return {"read": lambda g: q("SELECT id FROM codecop_bind_src WHERE g = $1", g), "as_written": as_written,
            "array": lambda g, ids: q("SELECT id FROM codecop_bind_tgt WHERE ref = ANY($1::uuid[])", ids),
            "subquery": lambda g, ids: q("SELECT id FROM codecop_bind_tgt WHERE ref IN (SELECT id FROM codecop_bind_src WHERE g = $1)", g)}, \
        {"asyncpg": version("asyncpg")}


def raw_psycopg(dsn, extra):
    import psycopg

    def q(sql, args):
        with psycopg.connect(dsn) as c:
            return [r[0] for r in c.execute(sql, args).fetchall()]

    def as_written(g, ids):
        cond = "g = %s AND " * extra
        return q(f"SELECT id FROM codecop_bind_tgt WHERE {cond}ref IN ({','.join(['%s'] * len(ids))})", [g] * extra + list(ids))

    return {"read": lambda g: q("SELECT id FROM codecop_bind_src WHERE g = %s", [g]), "as_written": as_written,
            "array": lambda g, ids: q("SELECT id FROM codecop_bind_tgt WHERE ref = ANY(%s)", [list(ids)]),
            "subquery": lambda g, ids: q("SELECT id FROM codecop_bind_tgt WHERE ref IN (SELECT id FROM codecop_bind_src WHERE g = %s)", [g])}, \
        {"psycopg": version("psycopg")}


def sqlalchemy_forms(dsn, extra, dialect):
    from sqlalchemy import ARRAY, Column, Integer, MetaData, Table, Uuid, and_, any_, bindparam, select
    md = MetaData()
    src = Table("codecop_bind_src", md, Column("id", Uuid), Column("g", Integer))
    tgt = Table("codecop_bind_tgt", md, Column("id", Uuid), Column("ref", Uuid), Column("g", Integer))
    url = dsn.replace("postgres://", f"postgresql+{dialect}://", 1)
    stmts = {
        "read": lambda g, ids: select(src.c.id).where(src.c.g == g),
        "as_written": lambda g, ids: select(tgt.c.id).where(and_(*[tgt.c.g == g for _ in range(extra)], tgt.c.ref.in_(ids))),
        "array": lambda g, ids: select(tgt.c.id).where(tgt.c.ref == any_(bindparam(None, list(ids), type_=ARRAY(Uuid)))),
        "subquery": lambda g, ids: select(tgt.c.id).where(tgt.c.ref.in_(select(src.c.id).where(src.c.g == g))),
    }
    versions = {"sqlalchemy": version("sqlalchemy"), dialect: version(dialect)}
    if dialect == "asyncpg":
        from sqlalchemy.ext.asyncio import create_async_engine

        def run(stmt):
            async def go():
                eng = create_async_engine(url)
                try:
                    async with eng.connect() as c:
                        return [r[0] for r in (await c.execute(stmt)).all()]
                finally:
                    await eng.dispose()
            return go()
    else:
        from sqlalchemy import create_engine

        def run(stmt):
            eng = create_engine(url)
            try:
                with eng.connect() as c:
                    return [r[0] for r in c.execute(stmt).all()]
            finally:
                eng.dispose()
    out = {k: (lambda k: (lambda g, ids=None: run(stmts[k](g, ids))))(k) for k in stmts}
    return out, versions


try:        # Tortoise finds models by the module's attributes: they are defined here when the library is there
    from tortoise import fields as _tf
    from tortoise.models import Model as _TModel

    class Src(_TModel):
        id = _tf.UUIDField(primary_key=True)
        g = _tf.IntField()

        class Meta:
            table = "codecop_bind_src"

    class Tgt(_TModel):
        id = _tf.UUIDField(primary_key=True)
        ref = _tf.UUIDField()
        g = _tf.IntField()

        class Meta:
            table = "codecop_bind_tgt"
except ImportError:
    pass


def tortoise_forms(dsn, extra):
    from tortoise import Tortoise
    from tortoise.expressions import Q, Subquery

    async def session(fn):
        await Tortoise.init(db_url=dsn.replace("postgres://", "asyncpg://", 1), modules={"models": ["__main__"]})
        try:
            return await fn()
        finally:
            await Tortoise.close_connections()

    def ids_of(qs):
        return session(lambda: qs().values_list("id", flat=True))

    return {"read": lambda g: ids_of(lambda: Src.filter(g=g)),
            "as_written": lambda g, ids: ids_of(lambda: Tgt.filter(*[Q(g=g) for _ in range(extra)], ref__in=ids)),
            # Tortoise has no array parameter: the fix is the subquery, sent as one statement
            "array": lambda g, ids: ids_of(lambda: Tgt.filter(ref__in=Subquery(Src.filter(g=g).values("id")))),
            "subquery": lambda g, ids: ids_of(lambda: Tgt.filter(ref__in=Subquery(Src.filter(g=g).values("id"))))}, \
        {"tortoise-orm": version("tortoise-orm"), "asyncpg": version("asyncpg")}


async def main():
    req = json.loads(sys.stdin.read())
    c, extra = req["construct"], int(req.get("extra") or 0)
    makers = {"asyncpg": lambda: raw_asyncpg(req["dsn"], extra), "psycopg": lambda: raw_psycopg(req["dsn"], extra),
              "sqlalchemy_asyncpg": lambda: sqlalchemy_forms(req["dsn"], extra, "asyncpg"),
              "sqlalchemy_psycopg": lambda: sqlalchemy_forms(req["dsn"], extra, "psycopg"),
              "tortoise_asyncpg": lambda: tortoise_forms(req["dsn"], extra)}
    if c not in makers:
        print(json.dumps({"error": f"no construct {c}"}))
        return
    forms, versions = makers[c]()
    results = []

    async def call(fn, *args):
        r = fn(*args)
        if asyncio.iscoroutine(r):
            r = await asyncio.wait_for(r, float(req.get("timeout_s") or 60))
        return r

    for grp in req["groups"]:
        g, n = grp["g"], grp["n"]
        try:
            ids = await call(forms["read"], g)
        except Exception as e:      # noqa: BLE001
            results.append({"g": g, "n": n, "form": "read", "ok": False, "error": short(e)})
            continue
        for form in req["forms"]:
            t = time.perf_counter()
            try:
                rows = await call(forms[form], g, ids)
                results.append({"g": g, "n": n, "ids": len(ids), "form": form, "ok": True, "rows": len(rows), "hash": hash_of(rows),
                                "ms": round((time.perf_counter() - t) * 1000, 1)})
            except Exception as e:      # noqa: BLE001 -- the refusal is the measurement
                results.append({"g": g, "n": n, "ids": len(ids), "form": form, "ok": False, "error": short(e),
                                "ms": round((time.perf_counter() - t) * 1000, 1)})
    print(json.dumps({"versions": versions, "python": sys.version.split()[0], "results": results}))


if __name__ == "__main__":
    asyncio.run(main())
