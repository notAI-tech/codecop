"""JVM ORM and builder libraries: MyBatis mapper XML, mapper calls (XML, annotations, MyBatis-Plus BaseMapper), R2DBC + StringTemplate."""

from pathlib import Path

from codecop.discover import discover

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
