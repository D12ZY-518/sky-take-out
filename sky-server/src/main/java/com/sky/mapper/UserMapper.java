package com.sky.mapper;

import java.time.LocalDate;
import java.time.LocalDateTime;
import java.util.List;
import java.util.Map;

import org.apache.ibatis.annotations.Insert;
import org.apache.ibatis.annotations.Mapper;
import org.apache.ibatis.annotations.Select;

import com.sky.entity.User;

@Mapper
public interface UserMapper {

    /**
     * 根据 openid 查询用户（微信登录用）
     */
    @Select("select * from user where openid = #{openid}")
    User getByOpenid(String openid);

    /**
     * 新增用户（微信首次登录自动注册）
     */
    @Insert("insert into user (openid, name, phone, sex, avatar, create_time) " +
            "values (#{openid}, #{name}, #{phone}, #{sex}, #{avatar}, #{createTime})")
    void insert(User user);

    /**
     * 按主键查用户
     */
    @Select("select * from user where id = #{id}")
    User getById(Long id);

    /**
     * 每日新增用户数（统计报表用）
     */
    List<Map<String, Object>> getNewUserByDate(LocalDate begin, LocalDate end);

    /**
     * 截止 begin（不含当天）的总用户数——用户统计的累计基准
     */
    @Select("select count(*) from user where create_time < #{begin}")
    Integer countTotalBefore(LocalDate begin);

    /**
     * 演示用：列出可切换的账号（最多 10 个）。
     * 只被 DemoAuthController 使用，不参与任何业务查询；生产环境该接口整体被 demo-enabled 关掉。
     */
    @Select("select id, name, phone from user order by id limit 10")
    List<User> listDemoUsers();
}
