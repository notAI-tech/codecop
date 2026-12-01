"""The hooks discovery calls for the JVM and Rust ORM extractors: their table definitions and their settings.

The extractors (orm_java, orm_rust) read the mappings while they look for call sites; discovery collects the
tables here after the per-language pass, the way it collects Prisma, Drizzle and TypeORM tables.
"""

from __future__ import annotations


def find_tables() -> list:
    out: list = []
    for name in ("orm_java", "orm_rust"):
        try:
            mod = __import__(f"codecop.discover.{name}", fromlist=["tables"])
        except ImportError:
            continue
        out.extend(mod.tables())
    return out


def apply_settings(settings: dict | None) -> None:
    """Every limit of the ORM extractors is a `[discover]` setting."""
    for name in ("orm_java", "orm_rust", "orm_jooq", "orm_jdbi", "orm_ex_ecto"):
        try:
            mod = __import__(f"codecop.discover.{name}", fromlist=["apply_settings"])
        except ImportError:
            continue
        if hasattr(mod, "apply_settings"):
            mod.apply_settings(settings)
