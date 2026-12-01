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


def test_literal_concatenation_across_lines(tmp_path):
    s = one(tmp_path, '''
package app;
import java.sql.Connection;
class Dao {
    class Inner {
        void load(Connection conn) throws Exception {
            conn.prepareStatement("SELECT id, name " +
                    "FROM users " +
                    "WHERE id = ?");
        }
    }
}
''')
    assert s["sql"] == "SELECT id, name FROM users WHERE id = ?"
    assert s["resolution"] == "literal" and s["kind"] == "call" and s["known_sink"]
    assert s["symbol"] == "Dao.Inner.load" and s["sink"] == "conn.prepareStatement"
    assert s["line"] == 7 and s["tables"] == ["users"] and s["statement"] == "select"
    assert not s["is_test"] and "in_loop" not in s["flags"]


def test_text_block_strips_indentation_and_escapes(tmp_path):
    s = one(tmp_path, '''
class Dao {
    void load(org.springframework.jdbc.core.JdbcTemplate jdbcTemplate) {
        jdbcTemplate.queryForList("""
                SELECT id,
                       name
                FROM users \\
                WHERE note = 'a\\tb'
                """);
    }
}
''')
    assert s["sql"] == "SELECT id,\n       name\nFROM users WHERE note = 'a\tb'\n"
    assert s["resolution"] == "literal"


def test_string_format_inlines_constants_and_marks_arguments(tmp_path):
    inv = run(tmp_path, {"Dao.java": '''
class Dao {
    static final String TABLE = "app_logs";
    void a(JdbcTemplate jdbc, String col, int n) {
        jdbc.query(String.format("SELECT %s FROM %s WHERE pct > 10%% LIMIT %d", col, TABLE, n), mapper);
    }
    void b(JdbcTemplate jdbc, String col) {
        jdbc.query("SELECT %s FROM %s".formatted(col, TABLE), mapper);
    }
}
'''})
    a, b = sorted(sites(inv, kind="call"), key=lambda s: s["line"])
    assert a["sql"] == "SELECT «col» FROM app_logs WHERE pct > 10% LIMIT «n»"
    assert a["resolution"] == "template" and a["tables"] == ["app_logs"]
    assert b["sql"] == "SELECT «col» FROM app_logs"


def test_join_and_concat(tmp_path):
    inv = run(tmp_path, {"Dao.java": '''
class Dao {
    void a(JdbcTemplate jdbc) {
        jdbc.queryForList(String.join(" ", "SELECT id", "FROM users", "WHERE active"));
    }
    void b(JdbcTemplate jdbc) {
        jdbc.queryForList("SELECT id FROM users".concat(" ORDER BY id"));
    }
}
'''})
    a, b = sorted(sites(inv, kind="call"), key=lambda s: s["line"])
    assert a["sql"] == "SELECT id FROM users WHERE active" and a["resolution"] == "literal"
    assert b["sql"] == "SELECT id FROM users ORDER BY id"


def test_local_variable_with_plus_equals(tmp_path):
    s = one(tmp_path, '''
class Dao {
    java.util.List<Row> search(JdbcTemplate jdbc, String status) {
        String sql = "SELECT id, name FROM users WHERE 1 = 1";
        if (status != null) {
            sql += " AND status = ?";
        }
        sql = sql + " ORDER BY id";
        return jdbc.query(sql, mapper, status);
    }
}
''')
    assert s["sql"] == "SELECT id, name FROM users WHERE 1 = 1 AND status = ? ORDER BY id"
    assert s["resolution"] == "template"      # the append under `if` makes it run-time dependent
    assert s["expr"] == "sql" and s["parse_ok"]


def test_string_builder_appends_in_order(tmp_path):
    inv = run(tmp_path, {"Dao.java": '''
class Dao {
    void fixed(JdbcTemplate jdbc) {
        StringBuilder sb = new StringBuilder("SELECT id FROM users");
        sb.append(" WHERE active = 1").append(" ORDER BY id");
        jdbc.queryForList(sb.toString());
    }
    void dynamic(JdbcTemplate jdbc, String dept, String order) {
        StringBuilder sb = new StringBuilder();
        sb.append("SELECT id FROM users WHERE 1 = 1");
        if (dept != null) {
            sb.append(" AND dept = :dept");
        } else {
            sb.append(" AND dept IS NULL");
        }
        sb.append(" ORDER BY ").append(order);
        jdbc.queryForList(sb.toString());
    }
    void inline(JdbcTemplate jdbc) {
        jdbc.queryForList(new StringBuilder("SELECT 1 FROM dual").append(" WHERE 1 = 1").toString());
    }
}
'''})
    fixed, dynamic, other_arm, inline = sorted(sites(inv, kind="call"), key=lambda s: (s["line"], s["sql"]))
    assert fixed["sql"] == "SELECT id FROM users WHERE active = 1 ORDER BY id"
    assert fixed["resolution"] == "constant"
    # one statement per arm of the if / else; what follows the if belongs to both
    assert dynamic["sql"] == "SELECT id FROM users WHERE 1 = 1 AND dept = :dept ORDER BY «order»"
    assert other_arm["sql"] == "SELECT id FROM users WHERE 1 = 1 AND dept IS NULL ORDER BY «order»"
    assert dynamic["line"] == other_arm["line"] and dynamic["resolution"] == other_arm["resolution"] == "template"
    assert inline["sql"] == "SELECT 1 FROM dual WHERE 1 = 1"
    assert not sites(inv, kind="sql_string")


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


def test_placeholder_replace_and_method_that_returns_sql(tmp_path):
    inv = run(tmp_path, {"Dao.java": '''
class Dao {
    static final String BASE = "SELECT id FROM visits WHERE tenant = :tenant {{SEARCH}} ORDER BY id";
    void a(JdbcTemplate jdbc, String search) {
        String sql = BASE.replace("{{SEARCH}}", searchClause(search));
        jdbc.queryForList(sql);
    }
    void b(JdbcTemplate jdbc) {
        jdbc.queryForList(buildCount());
    }
    private String searchClause(String search) {
        if (search == null) {
            return "";
        }
        return "AND name ILIKE :search";
    }
    private String buildCount() {
        return "SELECT count(*) FROM visits";
    }
}
'''})
    a, b = sorted(sites(inv, kind="call"), key=lambda s: s["line"])
    assert a["sql"] == "SELECT id FROM visits WHERE tenant = :tenant AND name ILIKE :search ORDER BY id"
    assert a["resolution"] == "template"
    assert b["sql"] == "SELECT count(*) FROM visits" and b["resolution"] == "constant"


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


def test_parameter_makes_the_method_a_sink_for_its_callers(tmp_path):
    inv = run(tmp_path, {
        "src/main/java/app/Db.java": '''
package app;
import org.springframework.jdbc.core.JdbcTemplate;
class Db {
    JdbcTemplate template;
    <T> java.util.List<T> runSelect(String sql, Object params) {
        return template.queryForList(sql, params);
    }
}
''',
        "src/main/java/app/Repo.java": '''
package app;
class Repo {
    Db db;
    void all() { db.runSelect("SELECT id FROM accounts", null); }
    void other(String text) { helper.runSelect(text.length(), 3); }
}
'''})
    (inner,) = sites(inv, resolution="parameter")
    assert inner["symbol"] == "Db.runSelect" and inner["sql"] is None and inner["expr"] == "sql"
    (outer,) = sites(inv, symbol="Repo.all")
    assert outer["sink"] == "db.runSelect" and outer["sql"] == "SELECT id FROM accounts"
    assert outer["known_sink"] and outer["kind"] == "call"
    assert not sites(inv, symbol="Repo.other")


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


def test_spring_data_query_annotations(tmp_path):
    inv = run(tmp_path, {"src/main/java/app/UserRepository.java": '''
package app;
import org.springframework.data.jpa.repository.Query;
public interface UserRepository extends JpaRepository<User, Long> {
    @Query("SELECT u FROM User u WHERE u.email = :email")
    User findByEmail(String email);

    @Query(value = "SELECT count(*) FROM users u " +
            "WHERE u.tenant_id = :tenant", nativeQuery = true)
    long countForTenant(String tenant);

    @Query(value = """
            SELECT * FROM users WHERE active
            """, countQuery = "SELECT count(*) FROM users WHERE active", nativeQuery = true)
    Page<User> active(Pageable page);
}
'''})
    jpql = sites(inv, symbol="UserRepository.findByEmail")[0]
    assert jpql["engine"] == "jpql" and jpql["sink"] == "@Query" and jpql["kind"] == "call"
    assert jpql["sql"] == "SELECT u FROM User u WHERE u.email = :email" and jpql["line"] == 5
    native = sites(inv, symbol="UserRepository.countForTenant")[0]
    assert native["engine"] != "jpql" and native["sql"] == "SELECT count(*) FROM users u WHERE u.tenant_id = :tenant"
    assert native["tables"] == ["users"]
    paged = sites(inv, symbol="UserRepository.active")
    assert sorted(s["sql"].strip() for s in paged) == ["SELECT * FROM users WHERE active",
                                                      "SELECT count(*) FROM users WHERE active"]


def test_named_queries_and_entity_manager(tmp_path):
    inv = run(tmp_path, {"src/main/java/app/Order.java": '''
package app;
import jakarta.persistence.*;
@NamedQuery(name = "Order.open", query = "select o from Order o where o.status = 'OPEN'")
@NamedNativeQuery(name = "Order.raw", query = "SELECT * FROM orders WHERE status = 'OPEN'")
class Order {}
class OrderDao {
    EntityManager em;
    void a() { em.createNamedQuery("Order.open").getResultList(); }
    void b() { em.createQuery("select o from Order o where o.total > :min").getResultList(); }
    void c() { em.createNativeQuery("SELECT id FROM orders WHERE total > ?1").getResultList(); }
    void d(CriteriaQuery<Order> cq) { em.createQuery(cq).getResultList(); }
}
'''})
    named = sites(inv, sink="@NamedQuery")[0]
    assert named["engine"] == "jpql" and named["symbol"] == "Order"
    raw = sites(inv, sink="@NamedNativeQuery")[0]
    assert raw["engine"] != "jpql" and raw["tables"] == ["orders"]
    a = sites(inv, symbol="OrderDao.a")[0]
    assert a["sql"] == "select o from Order o where o.status = 'OPEN'" and a["engine"] == "jpql"
    assert sites(inv, symbol="OrderDao.b")[0]["engine"] == "jpql"
    c = sites(inv, symbol="OrderDao.c")[0]
    assert c["engine"] != "jpql" and c["sink"] == "em.createNativeQuery"
    assert not sites(inv, symbol="OrderDao.d")


def test_mybatis_annotations(tmp_path):
    inv = run(tmp_path, {"UserMapper.java": '''
import org.apache.ibatis.annotations.*;
public interface UserMapper {
    @Select("SELECT * FROM users WHERE id = #{id}")
    User byId(long id);
    @Insert({"INSERT INTO users (id, name)", "VALUES (#{id}, #{name})"})
    int add(User u);
    @Update("UPDATE users SET name = #{name} WHERE id = #{id}")
    int rename(User u);
    @Delete("DELETE FROM users WHERE id = #{id}")
    int remove(long id);
}
'''})
    by_sink = {s["sink"]: s for s in sites(inv)}
    assert set(by_sink) == {"@Select", "@Insert", "@Update", "@Delete"}
    assert by_sink["@Insert"]["sql"] == "INSERT INTO users (id, name) VALUES (#{id}, #{name})"
    assert by_sink["@Select"]["symbol"] == "UserMapper.byId" and by_sink["@Select"]["engine"] != "jpql"


def test_jdbc_statement_loops_and_engine_from_imports(tmp_path):
    inv = run(tmp_path, {"src/main/java/app/Sync.java": '''
package app;
import java.sql.Statement;
import com.clickhouse.jdbc.ClickHouseDataSource;
class Sync {
    void each(Statement st, java.util.List<String> ids) throws Exception {
        for (String id : ids) {
            st.executeUpdate("DELETE FROM staging WHERE id = '" + id + "'");
        }
        ids.forEach(id -> run(() -> st.execute("INSERT INTO seen VALUES ('" + id + "')")));
        st.addBatch("UPDATE counters SET n = n + 1 WHERE k = 'sync'");
        st.executeQuery("SELECT 1 FROM staging LIMIT 1");
    }
}
'''})
    found = {s["sink"]: s for s in sites(inv)}
    assert found["st.executeUpdate"]["sql"] == "DELETE FROM staging WHERE id = '«id»'"
    assert "in_loop" in found["st.executeUpdate"]["flags"] and "in_loop" in found["st.execute"]["flags"]
    assert "in_loop" not in found["st.executeQuery"]["flags"]
    assert found["st.addBatch"]["statement"] == "update"
    assert all(s["engine"] == "clickhouse" for s in found.values())


def test_jooq_and_clickhouse_client(tmp_path):
    inv = run(tmp_path, {"A.java": '''
import org.jooq.DSLContext;
class A {
    void a(DSLContext ctx) { ctx.fetch("SELECT id FROM books WHERE year > ?", 2000); }
    void b(DSLContext ctx) { ctx.resultQuery("SELECT title FROM books").fetch(); }
}
''', "B.java": '''
import com.clickhouse.client.api.Client;
class B {
    void c(Client client) { client.query("SELECT count() FROM events FINAL"); }
}
'''})
    assert sites(inv, symbol="A.a")[0]["sql"] == "SELECT id FROM books WHERE year > ?"
    assert sites(inv, symbol="A.b")[0]["sink"] == "ctx.resultQuery"
    c = sites(inv, symbol="B.c")[0]
    assert c["engine"] == "clickhouse" and "final" in c["flags"]


def test_cypher_is_inventoried_with_its_own_engine(tmp_path):
    s = one(tmp_path, '''
class Graph {
    static final String USERS = """
            MATCH (u:USER)-[:WROTE]->(p:POST)
            WHERE p.tenant = $tenant RETURN u.name SKIP $skip LIMIT $limit
            """;
    void load(GraphClient client) { client.executeQuery(USERS, params); }
}
''')
    assert s["engine"] == "cypher" and s["resolution"] == "constant" and s["sql"].startswith("MATCH (u:USER)")


def test_non_sql_and_implausible_calls_are_dropped(tmp_path):
    inv = run(tmp_path, {"src/main/java/app/Web.java": '''
package app;
class Web {
    void a(java.util.Map<String, String> headers, Service service, Cache cache, Req request) {
        service.update(headers, request);
        cache.execute(() -> refresh());
        parser.query("status:open");
        task.execute("nightly-job");
        log.info("Select a file from the list");
        String message = "Update the record and set the flag";
    }
}
'''})
    assert sites(inv) == []


def test_unresolved_database_calls_are_kept(tmp_path):
    inv = run(tmp_path, {"src/main/java/app/Ops.java": '''
package app;
import org.springframework.jdbc.core.JdbcTemplate;
class Ops {
    JdbcTemplate jdbcTemplate;
    void run(Req body) {
        String sql = body.getSql();
        jdbcTemplate.queryForList(sql);
    }
    void tail(Req body) {
        String sql = body.getBase() + " LIMIT 10";
        jdbcTemplate.queryForList(sql);
    }
}
'''})
    run_site = sites(inv, symbol="Ops.run")[0]
    assert run_site["resolution"] == "unresolved" and run_site["sql"] is None and run_site["expr"] == "sql"
    tail = sites(inv, symbol="Ops.tail")[0]
    assert tail["sql"] == "«body.getBase()» LIMIT 10" and tail["resolution"] == "template"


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


def test_broken_file_does_not_stop_the_run(tmp_path):
    inv = run(tmp_path, {
        "Bad.java": "class Bad { void x( { jdbc.query(\"SELECT a FROM t WHERE",
        "Good.java": 'class Good { void y(JdbcTemplate jdbc) { jdbc.queryForList("SELECT a FROM t WHERE b = 1"); } }',
    })
    assert any(s["file"] == "Good.java" and s["sql"] == "SELECT a FROM t WHERE b = 1" for s in sites(inv))
