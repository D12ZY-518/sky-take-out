# 架构说明（简版）

两个服务、两个存储，职责边界刻意拉直：**业务事实只在 Java + MySQL，对话与检索在 Python Agent**。

## 组件职责

- **Java（Spring Boot，宿主 8080）**：订单、工单、用户身份的唯一事实来源；MySQL 是唯一的业务存储。同时托管全部静态演示页（`mobile-*.html`、`service-agent.html`）。Python 需要业务数据时，只能走 Java 暴露的 `/internal/**` 接口。
- **Python Agent（FastAPI + LangChain，仅回环 8000）**：售后对话编排。LangChain Agent + DeepSeek，五个工具（查单、查明细、建单、查单进度、FAQ 检索）；FAQ 走仓库内规则数据 + Chroma 向量索引（bge-m3，本地挂载）。会话记忆默认进程内（InMemorySaver），可配置 Redis 后端持久化。
- **MySQL**：业务事实。工单幂等靠 `UNIQUE(user_id, request_id)` 兜底，Java 写库，Python 不直接碰。
- **Redis**：Java 的业务缓存，以及（配置开启时）Agent 会话检查点。缓存丢了可以重建，不承载事实。

调用方向是单向的：页面 → Java → Python →（带着 `INTERNAL_TOKEN` 回调）Java → MySQL。Python 永远不直连 MySQL，这样订单规则变更只改 Java 一处。

## 鉴权：演示登录 vs 微信登录的取舍

真实微信登录需要 appid/secret 与真实微信客户端回调 `jscode2session`，本地演示环境跑不通，也没有可信的用户体系可签发。所以演示环境用「选账号登录」替代：`POST /user/demo/login` 用 userId 换一张**与微信登录同一套签发逻辑、同一密钥**的真实用户 JWT——JWT 验证层完全复用，只是「用户是谁」这一步从微信回调换成了演示选择。

这组接口整体挂在 `sky.ai.demo-enabled` 之下：生产 profile 该值为 `false`，两个端点全部拒绝，不构成后门。另外有一个独立的 `sky.ai.anonymous-demo-enabled`（默认 false）控制「未登录请求是否降级成演示用户 1」——默认关掉，未登录直接 401，避免掩盖前端的登录态错误。

这个方案是**演示替代品，不是生产登录**：任何能访问 8080 的人都能用 demo 接口拿到真实用户的 JWT，因此 demo-enabled 只允许在隔离环境打开。
