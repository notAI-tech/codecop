from pathlib import Path

from codecop.discover import discover


def run(tmp_path: Path, files: dict[str, str]) -> dict:
    for name, body in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    return discover(tmp_path)


def sites(inv: dict, **where) -> list[dict]:
    return [c for c in inv["call_sites"] if c["language"] == "java" and all(c[k] == v for k, v in where.items())]


def one(tmp_path: Path, body: str, name: str = "src/main/java/app/Dao.java", **where) -> dict:
    (s,) = sites(run(tmp_path, {name: body}), **where)
    return s


def test_builder_filled_by_a_helper_method(tmp_path):
    s = one(tmp_path, '''
class Dao {
    void page(JdbcTemplate jdbc, Req req) {
        StringBuilder sql = new StringBuilder("SELECT id FROM events WHERE tenant = :tenant");
        addFilters(sql, req, " AND kind = :kind");
        sql.append(" LIMIT :limit");
        jdbc.queryForList(sql.toString(), params);
    }
    private void addFilters(StringBuilder out, Req req, String clause) {
        if (req.from() != null) {
            out.append(" AND ts >= :from");
        }
        out.append(clause);
    }
}
''', kind="call")
    assert s["sql"] == "SELECT id FROM events WHERE tenant = :tenant AND ts >= :from AND kind = :kind LIMIT :limit"
    assert s["resolution"] == "template"


def test_constants_same_class_other_class_and_repo_wide(tmp_path):
    inv = run(tmp_path, {
        "src/main/java/app/Queries.java": '''
package app;
public final class Queries {
    public static final String TABLE = "default.groups_v2";
    public static final String BY_TENANT = """
            SELECT member_id FROM %s WHERE tenant = :tenant
            """.formatted(TABLE);
    public static final String OPTIMIZE_GROUPS_V2 = "OPTIMIZE TABLE " + TABLE + " FINAL";
    public static final String NEVER_USED = "SELECT count() FROM default.orphans";
}
''',
        "src/main/java/app/Dao.java": '''
package app;
import static app.Queries.OPTIMIZE_GROUPS_V2;
class Dao {
    private static final String LOCAL = "DELETE FROM default.groups_v2 WHERE tenant = :tenant";
    void a(NamedParameterJdbcTemplate t) { t.update(LOCAL, params); }
    void b(NamedParameterJdbcTemplate t) { t.query(Queries.BY_TENANT, params, mapper); }
    void c(NamedParameterJdbcTemplate t) { t.update(OPTIMIZE_GROUPS_V2, params); }
}
'''})
    a, b, c = sorted(sites(inv, kind="call"), key=lambda s: s["line"])
    assert a["sql"].startswith("DELETE FROM default.groups_v2") and a["resolution"] == "constant"
    assert b["sql"] == "SELECT member_id FROM default.groups_v2 WHERE tenant = :tenant\n"
    assert b["resolution"] == "constant" and b["file"].endswith("Dao.java")
    assert c["sql"] == "OPTIMIZE TABLE default.groups_v2 FINAL" and c["engine"] == "clickhouse"
    # used constants are reported at their use sites only; the unused one stays visible
    (orphan,) = sites(inv, kind="sql_string")
    assert orphan["sql"] == "SELECT count() FROM default.orphans" and orphan["symbol"] == "Queries"
    assert not orphan["known_sink"]


def test_switch_alternatives_become_one_site_each(tmp_path):
    inv = run(tmp_path, {"Dao.java": '''
class Dao {
    static final String USERS = "SELECT DISTINCT member_id FROM events {{W}}";
    static final String ITEMS = "SELECT DISTINCT item_id FROM events {{W}}";
    void values(JdbcTemplate jdbc, String type, String where) {
        String sql = pick(type).replace("{{W}}", where);
        jdbc.queryForList(sql);
    }
    private String pick(String type) {
        return switch (type) {
            case "users" -> USERS;
            case "items" -> ITEMS;
            default -> throw new IllegalArgumentException(type);
        };
    }
}
'''})
    found = sites(inv, kind="call")
    assert sorted(s["sql"] for s in found) == ["SELECT DISTINCT item_id FROM events «where»",
                                              "SELECT DISTINCT member_id FROM events «where»"]
    assert {s["line"] for s in found} == {7} and not sites(inv, kind="sql_string")


def test_wrapper_that_adds_text_is_expanded_at_its_callers(tmp_path):
    inv = run(tmp_path, {"Proc.java": '''
import org.springframework.jdbc.core.JdbcTemplate;
class Proc {
    JdbcTemplate jdbc;
    static final String REQUESTS = "SELECT id FROM requests WHERE tenant = :tenant";
    Object requests() { return list(REQUESTS, "created_time"); }
    private Object list(String selectSql, String timeColumn) {
        String dataSql = selectSql + " AND " + timeColumn + " >= :from ORDER BY " + timeColumn + " DESC";
        return jdbc.queryForList(dataSql, params);
    }
}
'''})
    (caller,) = sites(inv, symbol="Proc.requests")
    assert caller["sql"] == "SELECT id FROM requests WHERE tenant = :tenant AND created_time >= :from ORDER BY created_time DESC"
    assert caller["sink"] == "list" and caller["resolution"] == "template"
    (inner,) = sites(inv, symbol="Proc.list")
    assert inner["sql"].startswith("«selectSql» AND «timeColumn» >= :from")


def test_tuple_returned_by_a_builder_method(tmp_path):
    s = one(tmp_path, '''
import reactor.util.function.Tuple2;
import reactor.util.function.Tuples;
class Proc {
    void run(NamedParameterJdbcTemplate jdbc, Req req) {
        Tuple2<String, Params> t = build(req);
        jdbc.query(t.getT1(), t.getT2(), mapper);
    }
    Tuple2<String, Params> build(Req req) {
        String finalSql = "SELECT title FROM apps WHERE tenant = :tenant";
        return Tuples.of(finalSql, new Params());
    }
}
''', kind="call")
    assert s["sql"] == "SELECT title FROM apps WHERE tenant = :tenant" and s["expr"] == "t.getT1()"


def test_sql_passed_to_an_unknown_call_and_test_paths(tmp_path):
    inv = run(tmp_path, {
        "src/main/java/app/Job.java": '''
package app;
class Job {
    void go(Exporter exporter) {
        exporter.submit("SELECT id, payload FROM outbox WHERE sent = 0");
    }
    String built(String tenant) {
        StringBuilder sb = new StringBuilder("SELECT id FROM outbox WHERE 1 = 1");
        if (tenant != null) {
            sb.append(" AND tenant = :tenant");
        }
        return sb.toString();
    }
}
''',
        "src/test/java/app/JobTest.java": '''
package app;
class JobTest {
    void t(java.sql.Statement st) throws Exception { st.executeQuery("SELECT 1 FROM outbox LIMIT 1"); }
}
''',
        "src/main/java/app/SmokeIT.java": '''
package app;
class SmokeIT {
    void t(java.sql.Statement st) throws Exception { st.executeQuery("SELECT 2 FROM outbox LIMIT 1"); }
}
'''})
    wrapper = sites(inv, symbol="Job.go")[0]
    assert wrapper["kind"] == "call" and not wrapper["known_sink"] and wrapper["sink"] == "exporter.submit"
    built = sites(inv, symbol="Job.built")[0]
    assert built["kind"] == "sql_string" and built["resolution"] == "template"
    assert built["sql"] == "SELECT id FROM outbox WHERE 1 = 1 AND tenant = :tenant"
    assert all(s["is_test"] for s in sites(inv) if "Test" in s["file"] or "IT" in s["file"])
    assert len(sites(inv, is_test=True)) == 2 and len(sites(inv, is_test=False)) == 2


