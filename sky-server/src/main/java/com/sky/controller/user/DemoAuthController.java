package com.sky.controller.user;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

import javax.servlet.http.HttpServletRequest;

import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

import com.sky.constant.JwtClaimsConstant;
import com.sky.entity.User;
import com.sky.mapper.UserMapper;
import com.sky.properties.JwtProperties;
import com.sky.result.Result;
import com.sky.utils.JwtUtil;

import io.swagger.annotations.Api;
import lombok.extern.slf4j.Slf4j;

/**
 * 演示账号登录（仅开发演示环境可用）。
 *
 * <p>【解决什么问题】售后 Agent 页面以前不带登录态，后端 demo-enabled 会把所有匿名请求
 * 当成固定的演示用户 1 —— 于是"谁在提问"这件事根本不存在，无法演示跨用户隔离，
 * 看起来就像一个测试工具而不是产品。</p>
 *
 * <p>【为什么单独做这个接口而不是接微信登录】本地跑不通微信 jscode2session
 * （需要真实 appid/secret 和微信客户端）。演示环境用一个"选账号"的入口签发**真实用户 JWT**，
 * 走的仍是 UserServiceImpl 同一条签发逻辑、同一个密钥和 header（authentication），
 * 因此下游 /user/** 的鉴权、AiUserResolver 的解析、Python 侧的 userId 注入全部不变，
 * 只是把"我是谁"这件事变得显式且可切换。</p>
 *
 * <p>【安全边界】整组接口挂在 sky.ai.demo-enabled 之下：生产 profile 该值为 false，
 * 两个端点全部拒绝，不会成为后门。</p>
 */
@RestController
@RequestMapping("/user/demo")
@Slf4j
@Api(tags = "演示账号登录（仅 demo-enabled 时可用）")
public class DemoAuthController {

    @Autowired
    private JwtProperties jwtProperties;

    @Autowired
    private UserMapper userMapper;

    @Value("${sky.ai.demo-enabled:false}")
    private boolean demoEnabled;

    /** 可选的演示账号列表：只暴露 id、昵称和脱敏手机号，不返回 openid 等标识。 */
    @GetMapping("/users")
    public Result<List<Map<String, Object>>> users() {
        if (!demoEnabled) {
            return Result.error("演示登录未开启");
        }
        List<Map<String, Object>> result = new ArrayList<>();
        for (User user : userMapper.listDemoUsers()) {
            Map<String, Object> item = new HashMap<>();
            item.put("id", user.getId());
            item.put("name", user.getName() == null ? "用户" + user.getId() : user.getName());
            item.put("phone", maskPhone(user.getPhone()));
            result.add(item);
        }
        return Result.success(result);
    }

    /** 用指定演示账号签发用户 JWT；返回结构与微信登录一致（token + userId + name）。 */
    @PostMapping("/login")
    public Result<Map<String, Object>> login(@RequestBody Map<String, Object> body,
                                             HttpServletRequest request) {
        if (!demoEnabled) {
            return Result.error("演示登录未开启");
        }
        Object raw = body == null ? null : body.get("userId");
        if (raw == null) {
            return Result.error("userId 不能为空");
        }
        Long userId;
        try {
            userId = Long.valueOf(String.valueOf(raw));
        } catch (NumberFormatException e) {
            return Result.error("userId 格式不合法");
        }
        User user = userMapper.getById(userId);
        if (user == null) {
            return Result.error("账号不存在");
        }
        Map<String, Object> claims = new HashMap<>();
        claims.put(JwtClaimsConstant.USER_ID, user.getId());
        String token = JwtUtil.createJWT(jwtProperties.getUserSecretKey(),
                jwtProperties.getUserTtl(), claims);
        Map<String, Object> data = new HashMap<>();
        data.put("token", token);
        data.put("tokenName", jwtProperties.getUserTokenName());
        data.put("userId", user.getId());
        data.put("name", user.getName() == null ? "用户" + user.getId() : user.getName());
        log.info("演示账号登录：userId={} ip={}", user.getId(), request.getRemoteAddr());
        return Result.success(data);
    }

    private String maskPhone(String phone) {
        if (phone == null || phone.length() < 7) {
            return "";
        }
        return phone.substring(0, 3) + "****" + phone.substring(phone.length() - 4);
    }
}
