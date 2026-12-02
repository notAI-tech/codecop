"""Java ORMs and builders: JPA / Spring Data, jOOQ, JDBI with StringTemplate. Synthetic fixtures only."""

from pathlib import Path
from codecop.discover import discover
from codecop.discover import orm_jdbi, orm_jpa


def run(tmp_path: Path, files: dict[str, str], **kw) -> dict:
    for rel, text in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return discover(tmp_path, **kw)


def orm(inv: dict, library: str = "") -> list[dict]:
    return [c for c in inv["call_sites"] if c.get("orm") and (not library or c["orm"]["library"] == library)]


def lib(inv, name):
    """One library's row of the ORM coverage structure (summary.orm.libraries)."""
    return inv["summary"]["orm"]["libraries"][name]


def why(inv, name):
    return {r["reason"]: r["count"] for r in lib(inv, name)["reasons"]}


ENTITIES = {
    "src/main/java/shop/Customer.java": '''package shop;
import jakarta.persistence.*;
import java.util.List;

@Entity
@Table(name = "customers", indexes = {@Index(name = "ix_customers_tenant", columnList = "tenant_id, status")},
       uniqueConstraints = @UniqueConstraint(columnNames = {"tenant_id", "email"}))
@NamedQuery(name = "Customer.byEmail", query = "select c from Customer c where c.email = :email")
public class Customer {
    @Id @Column(name = "id") private Long id;
    @Column(name = "tenant_id") private String tenantId;
    @Column(name = "email") private String email;
    @Column(name = "status") private String status;
    @Column(name = "created_at") private java.time.Instant createdAt;
    @OneToMany(mappedBy = "customer") private List<Order> orders;
    @ManyToMany
    @JoinTable(name = "customer_tags", joinColumns = @JoinColumn(name = "customer_id"),
               inverseJoinColumns = @JoinColumn(name = "tag_id"))
    private List<Tag> tags;
    public List<Order> getOrders() { return orders; }
    public Long getId() { return id; }
}
''',
    "src/main/java/shop/Order.java": '''package shop;
import jakarta.persistence.*;

@Entity
@Table(name = "orders")
public class Order {
    @Id @Column(name = "id") private Long id;
    @ManyToOne(fetch = FetchType.LAZY) @JoinColumn(name = "customer_id") private Customer customer;
    @Column(name = "total") private java.math.BigDecimal total;
    @Column(name = "state") private String state;
    public Customer getCustomer() { return customer; }
}
''',
    "src/main/java/shop/Tag.java": '''package shop;
import jakarta.persistence.*;

@Entity
@Table(name = "tags")
public class Tag {
    @Id @Column(name = "id") private Long id;
    @Column(name = "label") private String label;
}
''',
}


def model(tmp_path) -> orm_jpa.Model:
    from codecop.discover import java, orm_java
    from codecop.discover.base import load_rules
    files = []
    for rel, text in ENTITIES.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        files.append(rel)
    repo = java.Repo()
    for rel in files:
        repo.add(java.JavaFile(rel, (tmp_path / rel).read_bytes(), repo))
    ctx = orm_java.Ctx(tmp_path, repo, load_rules("java"))
    orm_java.build_model(ctx)
    return ctx.model


def test_jpql_is_rewritten_over_tables_and_columns(tmp_path):
    m = model(tmp_path)
    t = lambda q: orm_jpa.translate(q, m).sql   # noqa: E731
    assert t("select c from Customer c where c.tenantId = :t and c.status = 'A' order by c.createdAt desc") == \
        "SELECT c.id, c.tenant_id, c.email, c.status, c.created_at FROM customers c WHERE c.tenant_id = :t and c.status = 'A' ORDER BY c.created_at desc"
    # a path through a to-one association: `.id` is the foreign key, anything further is a join
    assert t("select o.total from Order o where o.customer.id = ?1") == "SELECT o.total FROM orders o WHERE o.customer_id = ?"
    assert t("select o.total from Order o where o.customer.email = :e") == \
        "SELECT o.total FROM orders o JOIN customers customer_1 ON customer_1.id = o.customer_id WHERE customer_1.email = :e"
    # explicit joins: one-to-many through mappedBy, many-to-many through the join table, JOIN FETCH selects the joined columns
    assert t("select count(o) from Customer c join c.orders o where c.tenantId = :t") == \
        "SELECT count(o.id) FROM customers c JOIN orders o ON o.customer_id = c.id WHERE c.tenant_id = :t"
    assert t("select t.label from Customer c left join c.tags t where c.id = :id") == \
        "SELECT t.label FROM customers c LEFT JOIN customer_tags tags_jt_1 ON tags_jt_1.customer_id = c.id LEFT JOIN tags t ON t.id = tags_jt_1.tag_id WHERE c.id = :id"
    fetched = t("select o from Order o join fetch o.customer c where o.state = :s")
    assert fetched.startswith("SELECT o.id, o.customer_id, o.total, o.state, c.id, c.tenant_id") and "JOIN customers c ON c.id = o.customer_id" in fetched
    # constructor expression, subquery (an entity there stands for its key), collection predicates
    assert t("select new shop.Row(c.id, c.email) from Customer c where c.id in (select o.customer from Order o where o.total > 10)") == \
        "SELECT c.id, c.email FROM customers c WHERE c.id in (SELECT o.customer_id FROM orders o WHERE o.total > 10)"
    assert t("select c.id from Customer c where c.orders is empty") == \
        "SELECT c.id FROM customers c WHERE NOT EXISTS (SELECT 1 FROM orders WHERE orders.customer_id = c.id)"
    # bulk statements name the table, not the alias
    assert t("update Order o set o.state = :s where o.customer = :c") == "UPDATE orders SET state = :s WHERE orders.customer_id = :c"
    assert t("delete from Order o where o.customer.id = :c") == "DELETE FROM orders WHERE orders.customer_id = :c"


REPO = {
    "src/main/java/shop/CustomerRepository.java": '''package shop;
import java.util.List;
import org.springframework.data.domain.Page;
import org.springframework.data.domain.Pageable;
import org.springframework.data.jpa.repository.EntityGraph;
import org.springframework.data.jpa.repository.JpaRepository;
import org.springframework.data.jpa.repository.JpaSpecificationExecutor;
import org.springframework.data.jpa.repository.Query;

public interface CustomerRepository extends JpaRepository<Customer, Long>, JpaSpecificationExecutor<Customer> {
    List<Customer> findByTenantIdAndStatusOrderByCreatedAtDesc(String tenantId, String status);
    long countByTenantId(String tenantId);
    boolean existsByEmailIgnoreCase(String email);
    void deleteByTenantId(String tenantId);
    Page<Customer> findByStatus(String status, Pageable pageable);
    Customer findFirstByTenantIdOrderByCreatedAtAsc(String tenantId);
    @Query("select c from Customer c where c.email like :q")
    Page<Customer> search(String q, Pageable page);
    @Query(value = "SELECT * FROM customers WHERE tenant_id = :t", nativeQuery = true)
    List<Customer> nativeByTenant(String t);
    List<Customer> findByNoSuchProperty(String x);
}
''',
    "src/main/java/shop/OrderRepository.java": '''package shop;
import java.util.List;
import org.springframework.data.jpa.repository.EntityGraph;
import org.springframework.data.repository.CrudRepository;

public interface OrderRepository extends CrudRepository<Order, Long> {
    @EntityGraph(attributePaths = {"customer"})
    List<Order> findByState(String state);
    List<Order> findByCustomerEmail(String email);
}
''',
    "src/main/java/shop/CustomerService.java": '''package shop;
import java.util.List;
import jakarta.persistence.EntityManager;
import org.springframework.data.jpa.domain.Specification;

public class CustomerService {
    private final CustomerRepository customers;
    private final OrderRepository orders;
    private EntityManager em;

    Customer one(Long id) { return customers.findById(id).orElseThrow(); }
    void add(Customer c) { customers.save(c); }
    void drop(Long id) { customers.deleteById(id); }
    List<Customer> spec(Specification<Customer> s) { return customers.findAll(s); }
    Customer viaEm(Long id) { return em.find(Customer.class, id); }
    void persist(Order o) { em.persist(o); }
    List<Customer> named() { return em.createNamedQuery("Customer.byEmail", Customer.class).getResultList(); }
    Object criteria() { return em.getCriteriaBuilder(); }

    int totals(List<Customer> all) {
        int n = 0;
        for (Customer c : all) {
            n += c.getOrders().size();
        }
        return n;
    }
    String owner(Order o) { return o.getCustomer().toString(); }
    Long ownerId(Order o) { return o.getCustomer().getId(); }
}
''',
}


def test_lazy_association_read_in_a_loop_is_the_n_plus_one(tmp_path):
    inv = run(tmp_path, {**ENTITIES, **REPO})
    lazy = {c["symbol"].split(".")[-1]: c for c in orm(inv) if c["orm"]["operation"] == "lazy load"}
    n1 = lazy["totals"]
    assert n1["in_loop"] and "in_loop" in n1["flags"]
    assert n1["sql"] == "SELECT e.id, e.customer_id, e.total, e.state FROM orders e WHERE e.customer_id = ?"
    assert n1["orm"]["confidence"] == "medium" and "N+1" in n1["orm"]["notes"] and "assumed" in n1["orm"]["notes"]
    # a lazy to-one is loaded when its state is read, not when only its id is
    assert lazy["owner"]["sql"].endswith("FROM customers e WHERE e.id = ?") and not lazy["owner"]["in_loop"]
    assert "ownerId" not in lazy


def test_jooq_chain(tmp_path):
    inv = run(tmp_path, {"src/main/java/app/Jobs.java": '''package app;
import static org.jooq.impl.DSL.field;
import static org.jooq.impl.DSL.table;
import org.jooq.DSLContext;
import org.jooq.Field;
import org.jooq.Table;
import org.jooq.impl.DSL;

public class Jobs {
    private static final Table<?> JOBS = table("jobs");
    private static final Field<String> STATE = field("state", String.class);
    private static final Field<Long> ID = DSL.field(DSL.name("id"), Long.class);
    private DSLContext dsl;

    Object due(String state, boolean newest, org.jooq.Condition extra) {
        var select = dsl.select(ID, STATE).from(JOBS).where(STATE.eq(state)).and(extra);
        if (newest) {
            select = select.and(field("created_at").gt(DSL.now()));
        }
        return select.orderBy(ID.desc()).limit(50).fetch();
    }
    void done(long id) {
        dsl.update(JOBS).set(STATE, "done").where(ID.eq(id)).execute();
    }
    void purge(java.util.List<Long> ids) {
        dsl.deleteFrom(JOBS).where(ID.in(ids).or(STATE.isNull())).execute();
    }
    Object dynamic(Table<?> t) {
        return dsl.selectFrom(t).where(ID.eq(1L)).fetch();
    }
}
'''})
    by = {c["symbol"].split(".")[-1]: c for c in orm(inv, "jooq")}
    assert by["due"]["sql"] == 'SELECT id, state FROM jobs WHERE state = ? AND «extra» AND «and(field("created_at").gt(DSL.now()))» ORDER BY id DESC LIMIT 50'
    assert by["due"]["parse_ok"] and by["due"]["tables"] == ["jobs"] and by["due"]["resolution"] == "orm"
    assert by["done"]["sql"] == "UPDATE jobs SET state = 'done' WHERE id = ?"
    assert by["purge"]["sql"] == "DELETE FROM jobs WHERE (id IN (?) OR state IS NULL)"
    # a table only known at run time is a run-time part, and the site says so
    assert by["dynamic"]["sql"] == "SELECT * FROM «t» WHERE id = 1" and by["dynamic"]["orm"]["confidence"] == "low"
    assert lib(inv, "jooq")["translated"] == 4


def test_stringtemplate_in_sql_text():
    one = orm_jdbi.render_sql("SELECT id FROM spans WHERE ws = :ws <if(project)> AND project_id = :project <endif> AND id IN (<ids>) "
                              "SETTINGS log_comment = '<log_comment>'")
    assert one == ["SELECT id FROM spans WHERE ws = :ws  «if(project): AND project_id = :project»  AND id IN («ids») "
                   "SETTINGS log_comment = '«log_comment»'"]
    # an if / else always takes one arm: one statement per arm; chains on the same condition vary together
    arms = orm_jdbi.render_sql("SELECT <if(agg)>count()<else>id<endif> FROM t <if(agg)>GROUP BY k<else>ORDER BY id<endif> WHERE a < b AND c > d")
    assert arms == ["SELECT count() FROM t GROUP BY k WHERE a < b AND c > d", "SELECT id FROM t ORDER BY id WHERE a < b AND c > d"]
    # an iteration is rendered once, as its only item
    assert orm_jdbi.render_sql("INSERT INTO t (a, b) VALUES <items:{item | (:a<item.index>, :b<item.index>) <if(item.hasNext)>,<endif>}>") == \
        ["INSERT INTO t (a, b) VALUES  (:a, :b)"]


def test_jdbi_dao_methods_are_linked_to_their_stringtemplate_group(tmp_path):
    inv = run(tmp_path, {
        "src/main/resources/bill/EntityDao.sql.stg": '''
tableName() ::= ""
tableFields(prefix) ::= ""
allFields(prefix) ::= <<
  <prefix>id
, <tableFields(prefix)>
>>
CHECK_TENANT(prefix) ::= "<prefix>tenant_id = :tenantId"
getById() ::= <<
select <allFields("t.")>
from <tableName()> t
where t.id = :id and <CHECK_TENANT("t.")>
;
>>
''',
        "src/main/resources/bill/AccountDao.sql.stg": '''import "bill/EntityDao.sql.stg"

tableName() ::= "accounts"
tableFields(prefix) ::= <<
  <prefix>email
, <prefix>name
>>
byEmail(ordering) ::= <<
select <allFields("")> from accounts where email = :email
<if(ordering)>order by <ordering><endif>
>>
''',
        "src/main/java/bill/EntityDao.java": '''package bill;
import org.skife.jdbi.v2.sqlobject.SqlQuery;
public interface EntityDao<M> {
    @SqlQuery
    M getById(String id);
}
''',
        "src/main/java/bill/AccountDao.java": '''package bill;
import org.skife.jdbi.v2.sqlobject.SqlQuery;
import org.skife.jdbi.v2.sqlobject.SqlUpdate;
import org.skife.jdbi.v2.sqlobject.stringtemplate.UseStringTemplate3StatementLocator;

@UseStringTemplate3StatementLocator
public interface AccountDao extends EntityDao<Account> {
    @SqlQuery
    Account byEmail(String email);
    @SqlUpdate("update accounts set name = :name where id = :id")
    void rename(String id, String name);
    @SqlQuery
    Account notInTheGroup(String x);
}
''',
        "src/main/java/bill/AccountService.java": '''package bill;
public class AccountService {
    private AccountDao dao;
    Account find(String email) { return dao.byEmail(email); }
}
''',
    }, default_engine="mysql")
    by = {c["symbol"]: c for c in inv["call_sites"] if c["language"] == "java" and c["sql"]}
    assert " ".join(by["AccountDao.byEmail"]["sql"].split()) == \
        "select id , email , name from accounts where email = :email «if(ordering): order by «ordering»»".replace("«ordering»»", "<ordering>»")
    assert by["AccountDao.byEmail"]["orm"]["operation"] == "byEmail" and by["AccountDao.byEmail"]["tables"] == ["accounts"]
    # the method inherited from the generic base DAO is rendered with the concrete DAO's templates
    inherited = by["EntityDao.getById"]
    assert " ".join(inherited["sql"].split()) == "select t.id , t.email , t.name from accounts t where t.id = :id and t.tenant_id = :tenantId"
    assert "inherited" in inherited["orm"]["notes"] and inherited["resolution"] == "file"
    # literal SQL in the annotation is an ordinary site
    assert by["AccountDao.rename"]["sql"] == "update accounts set name = :name where id = :id"
    assert why(inv, "jdbi") == {"template not found in the group or its imports": 1}


# ---- from test_discover_jvm_libraries -------------------------------------------------------------------------


MAPPER_XML = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE mapper PUBLIC "-//mybatis.org//DTD Mapper 3.0//EN" "http://mybatis.org/dtd/mybatis-3-mapper.dtd">
<mapper namespace="com.acme.mapper.UserMapper">
  <sql id="cols">id, name, status</sql>
  <select id="queryByIds" resultType="com.acme.User">
    select <include refid="cols"/> from t_user
    <where>
      <if test="name != null"> and name = #{name}</if>
      and id in
      <foreach collection="ids" item="id" open="(" separator="," close=")">#{id}</foreach>
    </where>
    order by ${orderCol}
  </select>
  <update id="updateSelective">
    update t_user
    <set>
      <if test="name != null">name = #{name},</if>
      <if test="status != null">status = #{status},</if>
    </set>
    where id = #{id}
  </update>
</mapper>
"""


USER_MAPPER = """package com.acme.mapper;
import org.apache.ibatis.annotations.Mapper;
import org.apache.ibatis.annotations.Select;
import com.baomidou.mybatisplus.core.mapper.BaseMapper;
import com.acme.User;
@Mapper
public interface UserMapper extends BaseMapper<User> {
    List<User> queryByIds(String name, List<Long> ids, String orderCol);
    int updateSelective(User u);
    @Select("SELECT count(*) FROM t_user WHERE status = #{status}")
    int countByStatus(int status);
}
"""


USER = """package com.acme;
import com.baomidou.mybatisplus.annotation.TableName;
import com.baomidou.mybatisplus.annotation.TableId;
@TableName("t_user")
public class User {
    @TableId("id") private Long id;
    private String userName;
    private Integer status;
}
"""


SERVICE = """package com.acme.service;
import com.acme.mapper.UserMapper;
import com.acme.User;
import com.baomidou.mybatisplus.core.conditions.query.QueryWrapper;
public class UserService {
    private UserMapper userMapper;
    public void run(Long id, String name) {
        userMapper.queryByIds(name, null, "id");
        userMapper.countByStatus(1);
        userMapper.selectById(id);
        userMapper.selectList(new QueryWrapper<User>().lambda().eq(User::getUserName, name).orderByDesc(User::getId));
    }
}
"""


R2DBC = """package com.acme.dao;
import io.r2dbc.spi.Connection;
import org.stringtemplate.v4.ST;
public class EventDAO {
    private static final String FIND = "SELECT * FROM events WHERE workspace_id = :ws <if(ids)> AND id IN :ids <endif>";
    public void find(Connection connection) {
        var template = new ST(FIND);
        connection.createStatement(template.render()).execute();
    }
}
"""


def _write(root: Path, files: dict) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


def _sites(root: Path):
    return [s for s in discover(root)["call_sites"] if not s["is_test"]]


def test_mapper_xml_variants_and_calls(tmp_path):
    _write(tmp_path, {
        "src/main/resources/com/acme/mapper/UserMapper.xml": MAPPER_XML,
        "src/main/java/com/acme/mapper/UserMapper.java": USER_MAPPER,
        "src/main/java/com/acme/User.java": USER,
        "src/main/java/com/acme/service/UserService.java": SERVICE,
    })
    sites = _sites(tmp_path)
    xml = [s for s in sites if s["file"].endswith(".xml")]
    q = [s["sql"] for s in xml if s["sink"].endswith("queryByIds")]
    # base (no name filter) and the variant with it; the id list is one value list; ${} is a run-time part
    assert "select id, name, status from t_user WHERE id in («ids») order by «orderCol»" in q
    assert any("name = «name» and id in («ids»)" in x for x in q)
    upd = [s["sql"] for s in xml if s["sink"].endswith("updateSelective")]
    assert "update t_user SET name = «name», status = «status» where id = «id»" in upd
    assert all(not x.startswith("update t_user where") for x in upd)       # the empty SET is not a statement
    assert all(s["orm"]["library"] == "mybatis" for s in xml)

    calls = [s for s in sites if s["file"].endswith("UserService.java")]
    by = {}
    for s in calls:
        by.setdefault(s["sink"].split(".")[-1], []).append(s["sql"])
    assert set(by["queryByIds"]) == set(q)                                   # the call sends the XML statement's family
    assert by["countByStatus"] == ["SELECT count(*) FROM t_user WHERE status = #{status}"] or \
        any("t_user" in x for x in by["countByStatus"])
    assert by["selectById"] == ["SELECT id, user_name, status FROM t_user WHERE id = «id»"]
    assert by["selectList"] == ["SELECT id, user_name, status FROM t_user WHERE user_name = «name» ORDER BY id DESC"]


def test_r2dbc_stringtemplate(tmp_path):
    _write(tmp_path, {"src/main/java/com/acme/dao/EventDAO.java": R2DBC})
    sites = [s for s in _sites(tmp_path) if s["sink"].endswith("createStatement")]
    assert sites and sites[0]["sql"].startswith("SELECT * FROM events WHERE workspace_id = :ws")
    assert "<if(" not in sites[0]["sql"]
