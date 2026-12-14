# 禾巷餐饮 · 智能点餐与售后平台

**顾客说“汤洒了，帮我登记”，页面却超时了。再次点击，会建两张工单吗？**

禾巷把一次售后请求和一个请求 ID 绑定。页面重试时先查原工单，Java 服务校验用户和诉求，数据库用联合唯一约束阻止重复写入。登记成功只说明商家收到了问题，退款仍需单独处理。

## 从一张工单读懂项目

| 环节 | 代码入口 | 重点看什么 |
| --- | --- | --- |
| 用户重试 | [售后页面](sky-server/src/main/resources/static/service-agent.html#L432-L445) | 用原请求 ID 先查回执 |
| Agent 选择工具 | [五个业务工具](python-agent/tools.py) · [最终回复](python-agent/agent.py#L267-L281) | 查规则、查订单与真实写入各有不同的数据来源 |
| 并发建单 | [Java 工单服务](sky-server/src/main/java/com/sky/service/impl/InternalApiServiceImpl.java#L142-L154) · [唯一约束](sky-take-out.sql#L209-L215) | 插入冲突后能否找回原工单，还要核对请求内容 |
| 断线恢复 | [Redis 检查点](python-agent/redis_memory.py#L78-L92) · [恢复测试](python-agent/eval/test_memory_recovery.py) | 避免旧快照覆盖断连期间的新消息 |

**四轮重试怎么验证？** [连续重试测试](python-agent/eval/test_retry_followup.py#L801)依次模拟回执丢失、等待超时、取回工单号和直接回放。累计建单请求为 **1 → 1 → 2 → 2**。第四轮还断言聊天执行函数未被调用。这里使用模拟服务统计请求次数，实际落库约束由 MySQL 保证。

[快速开始](#快速开始) · [系统架构](ARCHITECTURE.md) · [已知限制](#已知限制)

## 项目来源与范围

“禾巷餐饮”是本项目的**演示品牌名**，不是对源码来源的重新归属：项目以黑马程序员《苍穹外卖》课程后端为学习基础，并复用了资料中的旧“瑞吉外卖”前端编译产物；在此基础上扩展了 Java/Python 售后 Agent、工单、FAQ 检索、评测与本地演示页面。Java 服务负责订单、工单、用户身份及数据库访问；Python 服务用 LangChain Agent 调用售后工具，并通过 FAQ 向量检索回答通用规则问题。

项目面向学习和实习面试展示，**不是生产就绪系统**。默认账号、令牌和数据库密码只用于本地演示，不应直接用于公网部署。

## 功能概述

**点餐与订单（Java）**

- 菜品分类、菜品列表、购物车、下单与订单查询，数据以 Java + MySQL 为准。
- 演示账号登录：`GET /user/demo/users` 列出可选演示账号（只返回 id、昵称、脱敏手机号），`POST /user/demo/login` 用 `userId` 换一张**真实用户 JWT**（与微信登录同一套签发逻辑、同一密钥、同一 header `authentication`）。整组接口挂在 `sky.ai.demo-enabled` 之下，生产 profile 该值为 `false`，两个端点全部拒绝，不会成为后门。
- 身份解析：`AiUserResolver` 统一处理 AI 接口的调用者身份。没带 token 时，只有 `sky.ai.anonymous-demo-enabled=true` 才会降级到演示用户 1；默认 `false`，未登录直接返回 **401**。带了 token 但解析失败一律拒绝，不会静默降级成演示账号——否则会掩盖前端登录态错误。

**售后 Agent（Python）**

- LangChain Agent + DeepSeek，五个工具：`query_orders`、`query_order_detail`、`create_ticket`、`query_ticket`、`query_faq`；`query_ticket` 让「建单 → 查单」在对话内闭环。
- 订单与工单以 Java/MySQL 为事实来源，Python 通过 `/internal/**` 携带共享令牌访问；FAQ 来自仓库内的规则数据与 Chroma 索引（bge-m3，本地挂载，不打进镜像）。
- 工单写入幂等：客户端传 `requestId`，MySQL `UNIQUE(user_id, request_id)` 兜底；同 ID 同载荷优先恢复原工单，同 ID 不同载荷返回冲突。重试前先调只读的 `GET /user/service/ticket-result?requestId=原ID`，命中 `outcome=completed` 时直接返回原结果，不重跑模型。

**演示页面（静态资源，由 Java 服务直接托管）**

| 页面 | 地址 | 说明 |
| --- | --- | --- |
| 点单 | `http://localhost:8080/mobile-order.html` | 分类浏览、加购、下单；下单成功后引导到售后 |
| 订单 | `http://localhost:8080/mobile-orders.html` | 当前账号的订单列表与明细 |
| 售后 Agent | `http://localhost:8080/service-agent.html` | 先选账号登录，再对话；保留请求 ID 与「重试上一条」 |
| 手机壳演示 | `http://localhost:8080/mobile-demo.html` | 电脑上演示用：左侧讲解步骤，右侧是手机大小的真实 iframe |

三个手机页面底部共用「点单 / 订单 / 售后」三个 tab；在手机壳的 iframe 里通过 `postMessage` 与父页面同步地址。售后页是移动优先布局，登录态存 `localStorage`，401 时清空并要求重新选账号。

## 架构

```mermaid
flowchart LR
  U[用户 / 手机页面] --> J[Java /user/service/chat-python]
  J --> P[Python /agent/chat]
  P --> A[LangChain Agent / DeepSeek]
  A --> T[tools.py]
  T -->|订单/工单 HTTP| I[Java /internal/**]
  I --> DB[(MySQL)]
  T -->|通用规则检索| R[faq_rag.py / Chroma]
  J --> C[(Redis：Java 业务缓存)]
  P --> M[InMemorySaver：会话状态]
```

身份链路：手机页面 → `/user/demo/login` 拿 JWT → 每个请求带 `authentication` 头 → Java `AiUserResolver` 解析出 userId → 转发给 Python 时注入可信 userId → Python 调 `/internal/**` 时携带 `INTERNAL_TOKEN`。

## 快速开始

需要 Docker Desktop / Docker Compose；首次构建 Python 镜像并准备 bge-m3 模型需要较多磁盘空间与下载时间。以下命令在仓库根目录执行：

```powershell
Copy-Item python-agent/.env.example python-agent/.env
```

编辑 `python-agent/.env`，填写你自己的 `DEEPSEEK_API_KEY`（示例一律用 `sk-xxx` 占位，`.env` 已被 Git 忽略，不要提交）。Compose 会把 `JAVA_BASE_URL` 改为容器服务地址、把 `MOCK_JAVA` 改为 `0`；`INTERNAL_TOKEN` 必须与 Java 服务一致，模板值仅用于本地演示。

```powershell
docker compose config --quiet
docker compose up -d --build
docker compose ps
```

端口：Java `http://localhost:8080`（含全部演示页面），Python Agent `127.0.0.1:8000`（仅回环），MySQL 宿主 `3307`，Redis 宿主 `6379`。检查 Agent 存活：

```powershell
Invoke-RestMethod http://127.0.0.1:8000/health
```

体验路径：打开 http://localhost:8080/mobile-demo.html → 点「打开点单页」→ 下单 → 跳转售后 → 选账号登录 → 提问「我的订单有哪些？」。提问会调用真实模型并产生费用；未配置密钥时 Python 返回配置提示。

演示数据只在 MySQL 数据卷**首次为空**时依次由 `sky-take-out.sql`、`docker/seed/02-sample-data.sql`、`docker/seed/03-legacy-catalog.sql` 初始化（第三个脚本只追加旧菜品目录，不导入旧用户或订单）。普通停止用 `docker compose down` 保留数据；`docker compose down -v` 会删除数据卷，不要为「重置演示」随手执行。

**验证与评测**

```powershell
mvn test                                              # Java 测试（需本机 Maven/JDK）
docker compose exec python-agent python selftest.py   # Python 自检（内部 Mock，不写真实工单）
docker compose exec python-agent python test_faq_rag.py  # FAQ 检索烟雾测试（首次加载 bge-m3 较慢）
python python-agent/eval/run_eval.py --validate       # 评测集结构校验，不调用模型
python -m unittest discover -s python-agent/eval -p "test_*.py" -v
```

真实模型评测需本机 Python 环境与 `python-agent/.env` 中的密钥，脚本强制 `MOCK_JAVA=1`，不调用 Java、不写 MySQL，但会产生模型调用费用；报告落在被 Git 忽略的 `python-agent/eval/runs/`。真实 Java/MySQL 联调步骤见 [评测说明](python-agent/eval/README.md)；`python-agent/eval/real_chat_smoke.py` 能从 Java 用户入口复现「查单 → 追问明细」两轮真实链路，只适合隔离演示环境。旧的 `python-agent/accept_e2e.py` 写死历史订单号且会写工单，现默认拒绝运行。

若容器内 Maven 首次下载依赖很慢，而本机已有依赖，可先 `mvn -pl sky-server -am package -DskipTests`，再用 `Dockerfile.java.local` 构建并 `--no-build --force-recreate` 重启 Java 服务。这是**联调捷径**，不替代默认 `Dockerfile.java` 的可复现构建；改了 Java 源码必须重新编译并打镜像。

## 持续集成

`.github/workflows/ci.yml`：JDK 17 + Maven，先 `mvn -B -DskipTests package` 作为构建门禁，再 `mvn -B test`。单元测试全部是纯 Mockito 用例，**不连 MySQL/Redis**，所以 CI 不需要 service container。本地复现同样步骤：

```bash
bash scripts/ci-local.sh   # WSL/Linux；一次性 Maven 容器执行，.m2 缓存在具名卷里
```

## 架构说明

组件职责与「演示登录 vs 微信登录」的取舍见 [ARCHITECTURE.md](ARCHITECTURE.md)。

## 目录说明

| 路径 | 用途 |
| --- | --- |
| `sky-server/` | Spring Boot 接口与业务：`controller/user/`（含 `DemoAuthController`）、`security/AiUserResolver.java`、`resources/static/`（四个演示页面）、Java 测试 |
| `sky-common/`、`sky-pojo/` | 公共工具与数据对象 |
| `python-agent/` | FastAPI 入口 `main.py`、Agent `agent.py`、工具 `tools.py`、FAQ RAG `faq_rag.py`、记忆 `redis_memory.py` / `managed_memory.py` |
| `python-agent/eval/` | 版本化评测集、评测脚本、Bad Case 工作流 |
| `python-agent/models/`、`chroma_data/` | bge-m3 权重与 Chroma 持久化目录（挂载，不进镜像） |
| `frontend/` | 旧小程序工作副本、商家工单页 `admin-tickets.html`、本地演示说明；不是生产前端 |
| `docker/`、`docker-compose.yml` | 镜像构建与演示种子数据 |
| `docs/agent-learning/` | 可离线打开的 Agent 源码学习工作台与复盘材料 |

仓库目录、Maven 模块、Java 包、Docker 服务与数据库仍保留原有 `sky-*` 技术标识，以免破坏既有部署和历史学习记录；品牌改名不等于技术标识迁移。

## 已知限制

- **未实现**微信登录：本地跑不通 `jscode2session`（需要真实 appid/secret 与微信客户端），演示环境用「选账号」换真实 JWT 替代；这不是生产登录方案。
- `InMemorySaver` 只保存当前 Python 进程的会话状态，进程重启后聊天历史丢失；Chroma 持久化的是 FAQ 索引，不是聊天记忆。
- 工单幂等依赖**客户端复用 `requestId`**：未传时每次由 Java 生成新值，无法防跨请求重复；同 ID 不同内容返回冲突。真实支付/退款不在幂等范围内。
- `outcome=completed` 只表示本轮处理结束，不表示退款或补送成功。
- FAQ 只覆盖 13 条保守问答，原 30 条演示 FAQ 的若干政策与后端能力不符或无法证实，已替换；真实运营政策仍需业务方确认，不能把「后端没找到」当成最终政策。
- 尚未完成真实微信登录联调、真实网络丢包/并发故障、完整业务政策审核与生产级监控；`needs_review` 不能算自动通过。
- 本仓库默认口令、`INTERNAL_TOKEN`、数据库密码均为演示值；正式部署前必须移除默认凭据并轮换任何真实密钥。
- 演示前端页面（`mobile-*.html`、`service-agent.html`）是为演示构造的移动端页面，**不是小程序原版**；旧后台页面来自课程资料编译产物，未从这里重新开发。

## 展示分支说明

此分支是 2026-11-08 本地项目的完整源码展示快照，独立于旧版提交历史，之后继续迭代了 Agent 鉴权、演示登录与移动端页面。仓库未包含本地 `.env`、模型权重、向量缓存及原始运行记录。开发配置中的微信与对象存储凭据改为读取 `WECHAT_SECRET`、`OSS_ACCESS_KEY_ID`、`OSS_ACCESS_KEY_SECRET` 环境变量，使用相应功能前需自行配置。本次发布仅核对源码和配置，不代表重新完成真实模型或生产部署验收。
