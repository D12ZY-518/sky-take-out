"""Request retries and trustworthy tool outcomes; real dispatch, local fake replies."""

import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
from fastapi.testclient import TestClient
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver

with patch("dotenv.load_dotenv", return_value=False):
    import agent
    import main
    import tools
    from request_state import (RequestCapacityError, RequestConflict, RequestReleased,
                               RequestStateCache)

from test_agent_recovery import ProtocolCheckingModel


class LocalToolChatModel(FakeMessagesListChatModel):
    def bind_tools(self, tool_list, **kwargs):
        return self


def tool_call(name, arguments, call_id):
    return AIMessage(content="", tool_calls=[{
        "name": name, "args": arguments, "id": call_id,
    }])


def response(body, status_code=200):
    result = Mock(status_code=status_code)
    result.json.return_value = body
    return result


def request_replies(replies, *, message="转人工登记少送菜", count=1, graph=None):
    if graph is None:
        graph = agent.create_agent(
            model=LocalToolChatModel(responses=replies), tools=agent._TOOLS,
            middleware=[agent._RequestBudgetMiddleware()],
            checkpointer=InMemorySaver(), context_schema=tools.UserContext,
        )
    with (patch.object(main.c, "DEEPSEEK_API_KEY", "offline-test-key"),
          patch.object(main.c, "INTERNAL_TOKEN", "offline-test-token"),
          patch.object(tools.c, "MOCK_JAVA", False),
          patch.object(main, "_request_states", RequestStateCache(600, 100)),
          patch.object(agent, "_get_agent", return_value=graph)):
        client = TestClient(main.app)
        bodies = []
        for _ in range(count):
            result = client.post(
                "/agent/chat", headers={"X-Internal-Token": "offline-test-token"},
                json={"userId": 1, "sessionId": "followup-proof",
                      "message": message, "requestId": "same-send-0001"},
            )
            if result.status_code != 200:
                raise AssertionError(f"unexpected HTTP status: {result.status_code}")
            bodies.append(result.json())
    return bodies


class RetryFollowupTest(unittest.TestCase):
    def test_same_request_cannot_clear_unknown_without_a_receipt(self):
        # The write was sent; losing its response makes the first outcome unknown.
        # The next HTTP request creates a fresh UserContext and can lose that fact.
        with patch.object(tools.httpx, "post", side_effect=httpx.ReadTimeout("lost receipt")) as post:
            first, retried = request_replies([
                tool_call("create_ticket", {"category": "配送", "content": "少送菜"}, "first-write"),
                AIMessage(content="结果尚未确认"),
                AIMessage(content="已为你登记，等待客服联系即可。"),
            ], count=2)
        self.assertEqual(first["outcome"], "unknown")
        self.assertEqual(post.call_count, 1)
        self.assertEqual(retried["toolCalls"], [])
        self.assertEqual(retried["outcome"], "unknown")

    def test_same_message_retry_blocks_rewording_and_recovers_with_original_payload(self):
        stored_payload = None
        sent_payloads = []

        def fake_java(*args, json, **kwargs):
            nonlocal stored_payload
            sent_payloads.append(json.copy())
            if stored_payload is None:
                stored_payload = json.copy()
                raise httpx.ReadTimeout("database committed; response lost")
            if json != stored_payload:
                return response({"code": 0, "msg": "requestId 已用于另一条工单诉求",
                                 "data": {"outcome": "unknown"}})
            return response({"code": 1, "data": {"ticketNo": "TKpersisted"}})

        with patch.object(tools.httpx, "post", side_effect=fake_java):
            first, changed, retried = request_replies([
                tool_call("create_ticket", {"category": "配送", "content": "少送菜"}, "original"),
                AIMessage(content="结果尚未确认"),
                tool_call("create_ticket", {"category": "配送", "content": "用户反映缺少菜品"}, "reworded"),
                AIMessage(content="无法确认原工单"),
                tool_call("create_ticket", {"category": "配送", "content": "少送菜"}, "retry-original"),
                AIMessage(content="已登记"),
            ], count=3)
        self.assertEqual(first["outcome"], "unknown")
        self.assertEqual(len(sent_payloads), 2)
        self.assertEqual(sent_payloads[0]["requestId"], sent_payloads[1]["requestId"])
        self.assertEqual(sent_payloads[0], sent_payloads[1])
        self.assertEqual(changed["outcome"], "unknown")
        self.assertIn("TKpersisted", retried["reply"])
        self.assertEqual(retried["outcome"], "completed")

    def test_confirmed_ticket_rejection_cannot_be_described_as_success(self):
        with patch.object(tools.httpx, "post", return_value=response({
            "code": 0, "msg": "未找到可关联的订单，请核对订单号。",
        })) as post:
            body, = request_replies([
                tool_call("create_ticket", {
                    "category": "配送", "content": "少送菜", "order_number": "other-order",
                }, "rejected-ticket"),
                AIMessage(content="已为你创建人工工单 TKfabricated，客服会尽快联系你。"),
            ])
        self.assertEqual(post.call_count, 1)
        self.assertEqual(body["toolCalls"], ["create_ticket"])
        # completed only means this turn ended; the unsupported receipt is the bug.
        self.assertNotIn("TKfabricated", body["reply"])

    def test_denied_order_lookup_cannot_return_fabricated_order_details(self):
        with patch.object(tools.httpx, "get", return_value=response({}, status_code=403)) as get:
            body, = request_replies([
                tool_call("query_order_detail", {"order_number": "other-order"}, "denied-order"),
                AIMessage(content="订单 other-order 已送达，金额 ¥99.99，包含两份牛肉饭。"),
            ], message="帮我查 other-order 的订单明细")
        self.assertEqual(get.call_args.kwargs["params"], {"userId": 1})
        self.assertEqual(body["toolCalls"], ["query_order_detail"])
        self.assertNotIn("99.99", body["reply"])

    def test_schema_rejected_ticket_arguments_cannot_fabricate_a_receipt(self):
        with patch.object(tools.httpx, "post") as post:
            body, = request_replies([
                tool_call("create_ticket", {"category": "配送", "content": ""}, "invalid-ticket"),
                AIMessage(content="已创建 TKfabricated 工单"),
            ])
        post.assert_not_called()
        self.assertEqual(body["toolCalls"], ["create_ticket"])
        self.assertNotIn("TKfabricated", body["reply"])

    def test_ticket_receipt_has_priority_over_a_later_denied_query(self):
        with (patch.object(tools.httpx, "post", return_value=response({
                  "code": 1, "data": {"ticketNo": "TKconfirmed"}})),
              patch.object(tools.httpx, "get", return_value=response({}, status_code=403))):
            body, = request_replies([
                tool_call("create_ticket", {"category": "配送", "content": "少送菜"}, "created"),
                tool_call("query_order_detail", {"order_number": "other-order"}, "denied-after-write"),
                AIMessage(content="订单金额 ¥99.99"),
            ])
        self.assertIn("TKconfirmed", body["reply"])
        self.assertNotIn("99.99", body["reply"])
        self.assertEqual(body["outcome"], "completed")

    def test_normal_order_query_does_not_claim_a_ticket(self):
        with patch.object(tools.httpx, "get", return_value=response({
            "code": 1, "data": [{"number": "own-order", "status": 5,
                                    "amount": "10.00", "orderTime": "2026-09-01 10:00:00"}],
        })):
            body, = request_replies([
                tool_call("query_orders", {}, "own-orders"),
                AIMessage(content="你的订单 own-order 已完成，金额 ¥10.00。"),
            ], message="查我的订单")
        self.assertEqual(body["reply"], "你的订单 own-order 已完成，金额 ¥10.00。")
        self.assertEqual(body["toolCalls"], ["query_orders"])

    def test_fact_reply_is_shared_by_http_checkpoint_and_next_model_input(self):
        cases = [
            ("rejected", response({"code": 0, "msg": "未找到可关联的订单，请核对订单号。"}),
             "未找到可关联的订单", "completed"),
            ("confirmed", response({"code": 1, "data": {"ticketNo": "TKconfirmed"}}),
             "TKconfirmed", "completed"),
            ("unknown", httpx.ReadTimeout("lost receipt"), "无法确认", "unknown"),
        ]
        for name, java_result, expected, outcome in cases:
            with self.subTest(case=name):
                first_turn_responses = [tool_call(
                    "create_ticket", {"category": "配送", "content": "少送菜"},
                    f"call-{name}")]
                if name != "confirmed":
                    first_turn_responses.append(
                        AIMessage(content="已创建 TKfabricated 工单", id=f"final-{name}"))
                model = ProtocolCheckingModel(responses=[
                    *first_turn_responses, AIMessage(content="好的，我记住了。"),
                ])
                graph = agent.create_agent(
                    model=model, tools=agent._TOOLS,
                    middleware=[agent._RequestBudgetMiddleware()],
                    checkpointer=InMemorySaver(), context_schema=tools.UserContext,
                )
                with patch.object(tools.httpx, "post", side_effect=[java_result]) as post:
                    body, = request_replies([], graph=graph)
                    self.assertIn(expected, body["reply"])
                    self.assertNotIn("TKfabricated", body["reply"])
                    self.assertEqual(body["outcome"], outcome)

                    config = {"configurable": {"thread_id": "user-1:followup-proof"}}
                    messages = graph.get_state(config).values["messages"]
                    self.assertIn(expected, messages[-1].content)
                    self.assertNotIn("TKfabricated", messages[-1].content)
                    self.assertIsNotNone(messages[-1].id)
                    if name != "confirmed":
                        self.assertEqual(messages[-1].id, f"final-{name}")
                    self.assertFalse(messages[-1].tool_calls)

                    with (patch.object(main.c, "DEEPSEEK_API_KEY", "offline-test-key"),
                          patch.object(main.c, "INTERNAL_TOKEN", "offline-test-token"),
                          patch.object(main, "_request_states", RequestStateCache(600, 100)),
                          patch.object(agent, "_get_agent", return_value=graph)):
                        followup = TestClient(main.app).post(
                            "/agent/chat", headers={"X-Internal-Token": "offline-test-token"},
                            json={"userId": 1, "sessionId": "followup-proof",
                                  "message": "我的工单怎么样了", "requestId": f"next-{name}-001"},
                        )
                    self.assertEqual(followup.status_code, 200)
                    self.assertEqual(followup.json()["reply"], "好的，我记住了。")
                    model_input = model.seen[-1]
                    self.assertEqual(model_input[-1].type, "human")
                    self.assertEqual(model_input[-2].type, "ai")
                    self.assertIn(expected, model_input[-2].content)
                    self.assertNotIn("TKfabricated", str([m.content for m in model_input]))
                    self.assertEqual(model.index, 3 if name != "confirmed" else 2)
                    self.assertEqual(post.call_count, 1)


class RequestStateCacheTest(unittest.TestCase):
    def test_requests_without_reusable_id_do_not_consume_retry_cache(self):
        request = main.ChatReq(userId=1, sessionId="uncached", message="你好")
        cache = RequestStateCache(600, 1)
        with (patch.object(main.c, "DEEPSEEK_API_KEY", "offline-key"),
              patch.object(main.c, "INTERNAL_TOKEN", "offline-token"),
              patch.object(main, "_request_states", cache),
              patch.object(main.agent_module, "run", return_value=("回复", [])) as run):
            self.assertEqual(main.chat(request, "offline-token").outcome, "completed")
            self.assertEqual(main.chat(request, "offline-token").outcome, "completed")
        self.assertEqual(run.call_count, 2)
        self.assertNotEqual(run.call_args_list[0].kwargs["context"].request_id,
                            run.call_args_list[1].kwargs["context"].request_id)
        with cache.lease(1, "slot-still-free", "session", "hello"):
            pass

    def test_completed_response_is_replayed_without_model_or_history_updates(self):
        request = main.ChatReq(userId=1, sessionId="cached", message="你好", requestId="cache-send-001")
        with (patch.object(main.c, "DEEPSEEK_API_KEY", "offline-key"),
              patch.object(main.c, "INTERNAL_TOKEN", "offline-token"),
              patch.object(main, "_request_states", RequestStateCache(600, 10)),
              patch.object(main.agent_module, "run", return_value=("原回复", [])) as run):
            first = main.chat(request, "offline-token")
            duplicate = main.chat(request, "offline-token")
        self.assertEqual(first, duplicate)
        self.assertEqual(run.call_count, 1)

    def test_read_only_failure_can_recover_on_same_id_without_ticket_receipt(self):
        request = main.ChatReq(userId=1, sessionId="read-only", message="查订单", requestId="read-send-001")
        with (patch.object(main.c, "DEEPSEEK_API_KEY", "offline-key"),
              patch.object(main.c, "INTERNAL_TOKEN", "offline-token"),
              patch.object(main, "_request_states", RequestStateCache(600, 10)),
              patch.object(main.traceback, "print_exc"),
              patch.object(main.agent_module, "run", side_effect=[
                  RuntimeError("model unavailable before any write"),
                  ("你的订单已完成。", ["query_orders"]),
              ]) as run):
            first = main.chat(request, "offline-token")
            retried = main.chat(request, "offline-token")
        self.assertEqual(first.outcome, "unknown")
        self.assertEqual(retried.outcome, "completed")
        self.assertEqual(retried.reply, "你的订单已完成。")
        self.assertEqual(run.call_count, 2)

    def test_changed_input_cannot_replace_unknown_original_state(self):
        request = main.ChatReq(userId=1, sessionId="original", message="转人工", requestId="cache-send-001")
        contexts = []

        def invoke(*args, context, **kwargs):
            contexts.append(context)
            context.write_result_unknown = True
            return "模型声称已登记", ["create_ticket"]

        with (patch.object(main.c, "DEEPSEEK_API_KEY", "offline-key"),
              patch.object(main.c, "INTERNAL_TOKEN", "offline-token"),
              patch.object(main, "_request_states", RequestStateCache(600, 10)),
              patch.object(main.agent_module, "run", side_effect=invoke) as run):
            self.assertEqual(main.chat(request, "offline-token").outcome, "unknown")
            for changed in (request.model_copy(update={"message": "修改诉求"}),
                            request.model_copy(update={"sessionId": "different"})):
                self.assertIn("已绑定", main.chat(changed, "offline-token").reply)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(main.chat(request, "offline-token").outcome, "unknown")
        self.assertIs(contexts[0], contexts[1])

    def test_different_users_do_not_share_request_state(self):
        cache = RequestStateCache(600, 10)
        with cache.lease(1, "same-id-001", "same", "hello") as first:
            first.context.write_result_unknown = True
        with cache.lease(2, "same-id-001", "same", "hello") as second:
            self.assertFalse(second.context.write_result_unknown)
            self.assertIsNot(first.context, second.context)

    def test_concurrent_duplicates_run_once(self):
        request = main.ChatReq(userId=1, sessionId="cached", message="你好", requestId="cache-send-001")
        entered, release = Event(), Event()

        def invoke(*args, **kwargs):
            entered.set()
            if not release.wait(3):
                raise AssertionError("test did not release pending request")
            return "原回复", []

        with (patch.object(main.c, "DEEPSEEK_API_KEY", "offline-key"),
              patch.object(main.c, "INTERNAL_TOKEN", "offline-token"),
              patch.object(main, "_request_states", RequestStateCache(600, 10)),
              patch.object(main.agent_module, "run", side_effect=invoke) as run,
              ThreadPoolExecutor(max_workers=2) as executor):
            first = executor.submit(main.chat, request, "offline-token")
            try:
                self.assertTrue(entered.wait(3))
                duplicate = executor.submit(main.chat, request, "offline-token")
            finally:
                release.set()
            self.assertEqual(first.result(timeout=3), duplicate.result(timeout=3))
        self.assertEqual(run.call_count, 1)

    def test_capacity_preserves_unexpired_unknown_state(self):
        cache = RequestStateCache(600, 1)
        with cache.lease(1, "first-id-001", "same", "hello") as original:
            original.context.write_result_unknown = True
        with self.assertRaises(RequestCapacityError):
            with cache.lease(1, "second-id-001", "same", "hello"):
                self.fail("capacity limit was bypassed")
        with cache.lease(1, "first-id-001", "same", "hello") as retried:
            self.assertIs(original, retried)
            self.assertTrue(retried.context.write_result_unknown)

    def test_active_request_is_never_expired_and_idle_expired_request_is_removed(self):
        now = [0.0]
        cache = RequestStateCache(10, 1, clock=lambda: now[0])
        with cache.lease(1, "first-id-001", "same", "hello") as original:
            now[0] = 20
            with self.assertRaises(RequestCapacityError):
                with cache.lease(1, "second-id-001", "same", "hello"):
                    self.fail("active request was evicted")
        now[0] = 31
        with cache.lease(1, "second-id-001", "same", "hello") as replacement:
            self.assertIsNot(original, replacement)

    def test_conflict_does_not_overwrite_original_input(self):
        cache = RequestStateCache(600, 2)
        with cache.lease(1, "first-id-001", "original", "hello") as original:
            pass
        with self.assertRaises(RequestConflict):
            with cache.lease(1, "first-id-001", "changed", "hello"):
                self.fail("request input was changed")
        with cache.lease(1, "first-id-001", "original", "hello") as retried:
            self.assertIs(original, retried)

    def test_1000_completed_read_only_requests_release_capacity_for_1001st(self):
        now = [0.0]
        cache = RequestStateCache(600, 1000, clock=lambda: now[0])
        completed = main.ChatResp(reply="查询完成", toolCalls=[], outcome="completed")
        for user_id in range(1, 101):
            for index in range(10):
                now[0] = (user_id - 1) * 5.0 + index * 0.5
                request_id = f"read-{user_id:03d}-{index:02d}"
                with cache.lease(user_id, request_id, "orders", "查订单") as state:
                    state.response = completed
        now[0] = 500.0
        with cache.lease(1, "new-id-1001", "orders", "查订单") as state:
            self.assertEqual(state.active, 1)
        self.assertLess(now[0] - 0.0, 600)

    def test_lru_read_only_is_released_and_recent_response_still_replays(self):
        now = [0.0]
        cache = RequestStateCache(600, 2, clock=lambda: now[0])
        response = main.ChatResp(reply="查询完成", toolCalls=[], outcome="completed")
        with cache.lease(1, "oldest-id-001", "same", "oldest") as oldest:
            oldest.response = response
        now[0] = 1.0
        with cache.lease(1, "recent-id-001", "same", "recent") as recent:
            recent.response = response
        now[0] = 2.0
        with cache.lease(1, "new-id-0001", "same", "new"):
            pass
        with cache.lease(1, "recent-id-001", "same", "recent") as retried:
            self.assertIs(recent, retried)
            self.assertEqual(retried.response, response)

    def test_released_markers_are_bounded_and_expire_with_original_ttl(self):
        now = [0.0]
        cache = RequestStateCache(600, 2, clock=lambda: now[0])
        response = main.ChatResp(reply="查询完成", toolCalls=[], outcome="completed")
        for index, request_id in enumerate(("old-a-001", "old-b-001", "old-c-001", "old-d-001")):
            now[0] = float(index)
            with cache.lease(1, request_id, "same", "查订单") as state:
                state.response = response
        self.assertEqual(set(cache._released), {
            (1, "old-a-001"), (1, "old-b-001")})
        now[0] = 604.0
        with cache.lease(1, "new-e-001", "same", "查订单"):
            pass
        self.assertEqual(cache._released, {})

    def test_released_marker_table_full_does_not_evict_unexpired_id(self):
        # R3-02: 标记表满且所有标记都还在原 TTL 内时，不能提前驱逐最早标记；
        # 否则旧 ID 会被当作全新请求放行，重新进入写工具造成二次建单。
        now = [0.0]
        cache = RequestStateCache(600, 1, clock=lambda: now[0])
        response = main.ChatResp(reply="查询完成", toolCalls=[], outcome="completed")
        with cache.lease(1, "protected-a-001", "same", "查订单") as state:
            state.response = response
        now[0] = 100.0
        with cache.lease(1, "pressure-b-001", "same", "查订单") as state:
            state.response = response
        # 两个标记都还未过期（expires_at = last_used + 600），容量 1 已被占满。
        self.assertEqual(len(cache._released), 1)
        with self.assertRaises(RequestCapacityError):
            with cache.lease(1, "pressure-c-001", "same", "查订单"):
                self.fail("capacity was bypassed by evicting an unexpired marker")
        # 旧 ID A 的只读约束仍然有效，不能重新进入 agent/写工具。
        with self.assertRaises(RequestReleased):
            with cache.lease(1, "protected-a-001", "same", "查订单"):
                self.fail("unexpired read-only marker was evicted")

    def test_default_capacity_pressure_keeps_first_read_only_id(self):
        # R3-02 默认容量口径：在 TTL 内持续用不同 ID 施加只读压力时，
        # 标记表满且无过期项必须明确报容量不足；首个 ID 的只读约束不得被驱逐。
        # 旧断言固化了错误行为：它假定 2001 个不同 ID 都能完成，且首个 ID 会抛
        # RequestCapacityError。修复后的语义是"容量耗尽即拒绝，已释放 ID 抛
        # RequestReleased"，因此更新断言以匹配真实、正确的行为。
        now = [0.0]
        cache = RequestStateCache(600, 1000, clock=lambda: now[0])
        response = main.ChatResp(reply="查询完成", toolCalls=[], outcome="completed")
        with cache.lease(1, "default-first-001", "same", "查订单") as state:
            state.response = response
        capacity_reached = False
        for index in range(2001):
            now[0] = 400.0 * index / 2000.0
            try:
                with cache.lease(1, f"pressure-{index:05d}", "same", "查订单") as state:
                    state.response = response
            except RequestCapacityError:
                capacity_reached = True
                break
        self.assertTrue(capacity_reached, "容量上限未在压力下生效（未驱逐即被放行）")
        # 首个只读 ID 的约束仍在：已进入标记表，不得重新进入 agent/写工具。
        with self.assertRaises(RequestReleased):
            with cache.lease(1, "default-first-001", "same", "查订单"):
                self.fail("first read-only ID was re-admitted under pressure")

    def test_write_and_unknown_facts_are_never_evicted_for_capacity(self):
        for kind in ("unknown", "ticket-no", "ticket-error", "frozen-payload", "ticket-tool"):
            with self.subTest(kind=kind):
                cache = RequestStateCache(600, 1)
                with cache.lease(1, "protected-001", "same", "转人工") as state:
                    state.response = main.ChatResp(
                        reply="结果", toolCalls=["create_ticket"] if kind == "ticket-tool" else [],
                        outcome="unknown" if kind == "unknown" else "completed")
                    if kind == "unknown":
                        state.context.write_result_unknown = True
                    elif kind == "ticket-no":
                        state.context.ticket_no = "TKconfirmed"
                    elif kind == "ticket-error":
                        state.context.ticket_error = "明确拒绝"
                    elif kind == "frozen-payload":
                        state.context._ticket_payload = {"requestId": "protected-001"}
                with self.assertRaises(RequestCapacityError):
                    with cache.lease(1, "new-id-0001", "same", "新请求"):
                        self.fail(f"{kind} state was evicted")

    def test_evicted_read_only_id_does_not_reenter_agent_or_regenerate_write(self):
        request = main.ChatReq(userId=1, sessionId="same", message="查订单",
                               requestId="evict-old-001")
        cache = RequestStateCache(600, 1)
        with (patch.object(main.c, "DEEPSEEK_API_KEY", "offline-key"),
              patch.object(main.c, "INTERNAL_TOKEN", "offline-token"),
              patch.object(main, "_request_states", cache),
              patch.object(main.agent_module, "run", return_value=("只读回复", [])) as run):
            first = main.chat(request, "offline-token")
            second = main.chat(request.model_copy(update={"requestId": "evict-new-001"}),
                               "offline-token")
            self.assertEqual(first.outcome, "completed")
            self.assertEqual(second.outcome, "completed")
            old_retry = main.chat(request, "offline-token")
            changed = main.chat(request.model_copy(update={"message": "改写成转人工"}),
                                "offline-token")
        self.assertIn("重新发起", old_retry.reply)
        self.assertNotEqual(old_retry.reply, "只读回复")
        self.assertIn("已绑定", changed.reply)
        self.assertEqual(run.call_count, 2)

    def test_lock_wait_uses_remaining_budget_and_times_out_without_running(self):
        now = [100.0]

        def wait_until(lock, timeout):
            now[0] += timeout
            return False

        cache = RequestStateCache(600, 2, clock=lambda: now[0], lock_wait=wait_until)
        request = main.ChatReq(userId=1, sessionId="same", message="查订单",
                               requestId="budget-lock-001")
        with (patch.object(main.c, "DEEPSEEK_API_KEY", "offline-key"),
              patch.object(main.c, "INTERNAL_TOKEN", "offline-token"),
              patch.object(main, "_request_states", cache),
              patch.object(main.agent_module, "run") as run):
            with cache.lease(1, request.requestId, request.sessionId, request.message):
                with patch.object(main, "_new_deadline",
                                  return_value=FakeBudget(5, lambda: now[0])):
                    response = main.chat(request, "offline-token")
        self.assertEqual(response.outcome, "unknown")
        self.assertIn("请求较多", response.reply)
        run.assert_not_called()

    def test_retry_gets_a_fresh_deadline_but_keeps_unknown_fact(self):
        now = [100.0]
        observed = []
        request = main.ChatReq(userId=1, sessionId="same", message="转人工",
                               requestId="budget-retry-001")
        cache = RequestStateCache(600, 2, clock=lambda: now[0])

        def invoke(*args, context, **kwargs):
            observed.append((context.deadline.started_at, context.deadline.remaining()))
            context.write_result_unknown = True
            now[0] += 10
            return "未知", ["create_ticket"]

        with (patch.object(main.c, "DEEPSEEK_API_KEY", "offline-key"),
              patch.object(main.c, "INTERNAL_TOKEN", "offline-token"),
              patch.object(main, "_request_states", cache),
              patch.object(main, "_new_deadline",
                           side_effect=lambda: FakeBudget(55, lambda: now[0])),
              patch.object(main.agent_module, "run", side_effect=invoke)):
            first = main.chat(request, "offline-token")
            second = main.chat(request, "offline-token")
        self.assertEqual(first.outcome, "unknown")
        self.assertEqual(second.outcome, "unknown")
        self.assertEqual(len(observed), 2)
        self.assertEqual([started for started, _ in observed], [100.0, 110.0])
        self.assertEqual(observed[0][1], 55.0)
        self.assertEqual(observed[1][1], 55.0)
        with cache.lease(1, request.requestId, request.sessionId, request.message) as state:
            self.assertTrue(state.context.write_result_unknown)

    def test_concurrent_request_budgets_are_independent(self):
        first_entered, second_entered, release = Event(), Event(), Event()
        observed = {}

        def invoke(user_id, session_id, message, *, context, **kwargs):
            observed[context.request_id] = context.deadline
            if context.request_id == "parallel-budget-001":
                first_entered.set()
                self.assertTrue(second_entered.wait(2))
                release.wait(2)
            else:
                second_entered.set()
                self.assertTrue(first_entered.wait(2))
            return "完成", []

        with (patch.object(main.c, "DEEPSEEK_API_KEY", "offline-key"),
              patch.object(main.c, "INTERNAL_TOKEN", "offline-token"),
              patch.object(main, "_request_states", RequestStateCache(600, 10)),
              patch.object(main.agent_module, "run", side_effect=invoke),
              ThreadPoolExecutor(max_workers=2) as pool):
            first_future = pool.submit(main.chat, main.ChatReq(
                userId=1, sessionId="one", message="查订单", requestId="parallel-budget-001"),
                "offline-token")
            second_future = pool.submit(main.chat, main.ChatReq(
                userId=2, sessionId="two", message="查订单", requestId="parallel-budget-002"),
                "offline-token")
            second_future.result(timeout=3)
            release.set()
            first_future.result(timeout=3)
        first_budget = observed["parallel-budget-001"]
        second_budget = observed["parallel-budget-002"]
        self.assertIsNot(first_budget, second_budget)
        self.assertLess(abs(first_budget.started_at - second_budget.started_at), 5.0)
        self.assertGreater(first_budget.remaining(), 0)
        self.assertGreater(second_budget.remaining(), 0)


class FakeBudget:
    def __init__(self, seconds, clock):
        self.started_at = clock()
        self.deadline = self.started_at + seconds
        self.clock = clock

    def remaining(self):
        return max(0.0, self.deadline - self.clock())


class DeadlineModel(ProtocolCheckingModel):
    last_timeout: float | None = None

    def _generate(self, messages, **kwargs):
        self.last_timeout = kwargs.get("timeout")
        return super()._generate(messages, **kwargs)


class RequestDeadlineTest(unittest.TestCase):
    def test_confirmed_ticket_skips_second_model_and_uses_fact_reply(self):
        now = [100.0]
        model = DeadlineModel(responses=[
            tool_call("create_ticket", {"category": "配送", "content": "少送菜"}, "slow-write"),
            AIMessage(content="模型总结"),
        ])
        graph = agent.create_agent(model=model, tools=agent._TOOLS,
                                   middleware=[agent._RequestBudgetMiddleware()],
                                   checkpointer=InMemorySaver(), context_schema=tools.UserContext)
        context = tools.UserContext(1, "slow-ticket-001")
        context.deadline = FakeBudget(55, lambda: now[0])

        def slow_model(*args, **kwargs):
            now[0] += 28
            return original_model(*args, **kwargs)

        def slow_post(*args, **kwargs):
            now[0] += 6
            return response({"code": 1, "data": {"ticketNo": "TKslow"}})

        original_model = model._generate
        with (patch.object(agent, "_get_agent", return_value=graph),
              patch.object(tools.c, "MOCK_JAVA", False),
              patch.object(tools.httpx, "post", side_effect=slow_post) as post,
              patch.object(model, "_generate", side_effect=slow_model)):
            reply, calls = agent.run(1, "deadline-ticket", "转人工", context=context)
        self.assertIn("TKslow", reply)
        self.assertEqual(calls, ["create_ticket"])
        self.assertEqual(model.index, 1)
        self.assertEqual(post.call_count, 1)
        self.assertEqual(now[0], 134.0)
        self.assertEqual(context.ticket_no, "TKslow")
        self.assertFalse(context.write_result_unknown)

    def test_remaining_budget_is_passed_per_java_call_without_changing_default(self):
        now = [0.0]
        context = tools.UserContext(1, "java-budget-001")
        context.deadline = FakeBudget(55, lambda: now[0])
        now[0] = 51.0
        runtime = SimpleNamespace(context=context)
        with (patch.object(tools.c, "MOCK_JAVA", False),
              patch.object(tools.httpx, "post", side_effect=httpx.ReadTimeout("budget")) as post):
            result = tools.create_ticket.func("配送", "少送菜", runtime=runtime)
        self.assertIn("无法确认", result)
        timeout = post.call_args.kwargs["timeout"]
        self.assertLessEqual(float(timeout.read), 4.0)
        self.assertEqual(tools._TIMEOUT.read, 10.0)

    def test_unknown_write_is_not_posted_twice_within_same_run_budget(self):
        context = tools.UserContext(1, "unknown-once-run-001")
        context.deadline = FakeBudget(55, lambda: 0)
        context._ticket_run_token = object()
        runtime = SimpleNamespace(context=context)
        with (patch.object(tools.c, "MOCK_JAVA", False),
              patch.object(tools.httpx, "post", side_effect=httpx.ReadTimeout("lost")) as post):
            first = tools.create_ticket.func("配送", "少送菜", runtime=runtime)
            second = tools.create_ticket.func("配送", "少送菜", runtime=runtime)
        self.assertIn("无法确认", first)
        self.assertIn("请勿重复创建", second)
        self.assertEqual(post.call_count, 1)
        self.assertTrue(context.write_result_unknown)

        # 新的HTTP重试刷新deadline，但保留原requestId/载荷；允许一次幂等取回，
        # 收到明确票号后解除unknown，后续同轮调用直接复用票号。
        context.deadline = FakeBudget(55, lambda: 1)
        context._ticket_run_token = object()  # 下一次agent.run/HTTP重试
        successful = response({"code": 1, "data": {"ticketNo": "TKidempotent"}})
        with (patch.object(tools.c, "MOCK_JAVA", False),
              patch.object(tools.httpx, "post", return_value=successful) as post):
            third = tools.create_ticket.func("配送", "少送菜", runtime=runtime)
            fourth = tools.create_ticket.func("配送", "少送菜", runtime=runtime)
        self.assertIn("TKidempotent", third)
        self.assertIn("TKidempotent", fourth)
        self.assertEqual(post.call_count, 1)
        self.assertEqual(post.call_args.kwargs["json"]["requestId"], "unknown-once-run-001")
        self.assertFalse(context.write_result_unknown)

    def test_preflight_budget_expiry_does_not_block_new_retry_boundary(self):
        now = [0.0]
        context = tools.UserContext(1, "not-sent-yet-001")
        context.deadline = FakeBudget(5, lambda: now[0])
        now[0] = 20.0
        runtime = SimpleNamespace(context=context)
        with (patch.object(tools.c, "MOCK_JAVA", False),
              patch.object(tools.httpx, "post") as post):
            first = tools.create_ticket.func("配送", "少送菜", runtime=runtime)
            post.assert_not_called()
            self.assertIn("核对", first)
            self.assertFalse(context._ticket_posted)
            now[0] = 0.0
            context.deadline = FakeBudget(55, lambda: now[0])
            with patch.object(tools.httpx, "post", return_value=response(
                    {"code": 1, "data": {"ticketNo": "TKnew"}})) as retry_post:
                second = tools.create_ticket.func("配送", "少送菜", runtime=runtime)
        self.assertIn("TKnew", second)
        post.assert_not_called()
        self.assertEqual(retry_post.call_count, 1)

    def test_expired_budget_blocks_write_before_http_post(self):
        now = [10.0]
        context = tools.UserContext(1, "expired-write-001")
        context.deadline = FakeBudget(5, lambda: now[0])
        now[0] = 20.0
        runtime = SimpleNamespace(context=context)
        with (patch.object(tools.c, "MOCK_JAVA", False),
              patch.object(tools.httpx, "post") as post):
            result = tools.create_ticket.func("配送", "少送菜", runtime=runtime)
        self.assertIn("核对", result)
        post.assert_not_called()
        # 本轮从未发出 POST：不能凭空宣称“写入结果未知”，也不留冻结载荷。
        # 旧实现把 write_result_unknown 置真，下一轮裁决会先于真实回执返回 unknown。
        self.assertFalse(context.write_result_unknown)
        self.assertIsNone(context._ticket_payload)

    def test_same_id_retry_after_explicit_rejection_is_reportable_not_unknown(self):
        # R3-01: 上一轮真实 POST 被 Java 明确拒绝（订单不存在）后，
        # 新一轮首次调用必须原样重发并把同一拒绝如实告知用户，而不是沿用 unknown 文案。
        now = [0.0]
        context = tools.UserContext(1, "retry-after-reject-001")
        context.deadline = FakeBudget(55, lambda: now[0])
        context._ticket_run_token = object()
        runtime = SimpleNamespace(context=context)
        rejected = response({"code": 0, "msg": "订单不存在，请核对订单号。"})
        with (patch.object(tools.c, "MOCK_JAVA", False),
              patch.object(tools.httpx, "post", return_value=rejected) as post):
            first = tools.create_ticket.func("配送", "少送菜", "missing-order", runtime=runtime)
            self.assertEqual(post.call_count, 1)
            self.assertIn("订单不存在", first)
            self.assertFalse(context.write_result_unknown)
            self.assertEqual(context.ticket_error, "订单不存在，请核对订单号。")
            # 新一轮 HTTP 边界：新的 UserContext 只保留 requestId/载荷时，
            # 重试必须是可报告的明确拒绝，而不是通用 unknown。
            context2 = tools.UserContext(1, "retry-after-reject-001")
            context2.deadline = FakeBudget(55, lambda: now[0])
            context2._ticket_run_token = object()
            context2._ticket_payload = {"userId": 1, "category": "配送", "content": "少送菜",
                                        "orderNumber": "missing-order",
                                        "requestId": "retry-after-reject-001"}
            runtime2 = SimpleNamespace(context=context2)
            second = tools.create_ticket.func("配送", "少送菜", "missing-order", runtime=runtime2)
        self.assertEqual(post.call_count, 2)
        self.assertIn("订单不存在", second)
        self.assertFalse(context2.write_result_unknown)
        reply, outcome = agent.adjudicate_reply("", [], context2)
        self.assertIn("订单不存在", reply)
        self.assertEqual(outcome, "completed")

    def test_ticket_lock_wait_exhaustion_does_not_send_second_write(self):
        now = [0.0]
        context = tools.UserContext(1, "ticket-lock-budget-001")
        context.deadline = FakeBudget(5, lambda: now[0])
        lock = Mock()
        lock.acquire.side_effect = lambda timeout: now.__setitem__(0, 10) or False
        context._ticket_lock = lock
        with (patch.object(tools.c, "MOCK_JAVA", False),
              patch.object(tools.httpx, "post") as post):
            result = tools.create_ticket.func(
                "配送", "少送菜", runtime=SimpleNamespace(context=context))
        self.assertIn("等待时间已用尽", result)
        lock.release.assert_not_called()
        post.assert_not_called()
        # 同轮并发等待超时期间同样没有发出 POST：不能凭空写入 unknown 事实。
        self.assertFalse(context.write_result_unknown)
        self.assertIsNone(context._ticket_payload)

    def test_ticket_lock_timeout_keeps_concurrent_confirmed_receipt(self):
        context = tools.UserContext(1, "ticket-lock-receipt-001")
        context.deadline = FakeBudget(5, lambda: 0)
        context.ticket_no = "TKalready"
        lock = Mock()
        lock.acquire.return_value = False
        context._ticket_lock = lock
        result = tools.create_ticket.func(
            "配送", "少送菜", runtime=SimpleNamespace(context=context))
        self.assertIn("TKalready", result)
        self.assertFalse(context.write_result_unknown)

    def test_confirmed_retry_reuses_fact_before_any_model_or_java_call(self):
        model = ProtocolCheckingModel(responses=[])
        graph = agent.create_agent(
            model=model, tools=agent._TOOLS,
            middleware=[agent._RequestBudgetMiddleware()],
            checkpointer=InMemorySaver(), context_schema=tools.UserContext)
        context = tools.UserContext(1, "confirmed-retry-001")
        context.deadline = FakeBudget(55, lambda: 0)
        context.ticket_no = "TKreused"
        with (patch.object(agent, "_get_agent", return_value=graph),
              patch.object(tools.httpx, "post") as post):
            reply, calls = agent.run(1, "confirmed-retry", "转人工", context=context)
        self.assertIn("TKreused", reply)
        self.assertEqual(calls, [])
        self.assertEqual(model.index, 0)
        post.assert_not_called()


class ContinuousTicketRetryTest(unittest.TestCase):
    """同一工单连续四轮：回执丢失 → 预算耗尽 → 原载荷取回 → 重复回放。

    全程只用一个 requestId + 一份 RequestStateCache（不每轮新建 UserContext），
    第一轮不预塞成功回执，第三轮才由模拟 Java 返回真实工单号。
    """

    def test_four_round_ticket_retry_keeps_single_write_and_one_idempotent_recovery(self):
        now = [0.0]                 # 受控单调时钟
        payloads = []               # 真实到达模拟 Java 的业务载荷

        def fake_post(*args, json, **kwargs):
            payloads.append(json.copy())
            if len(payloads) == 1:
                # 第一轮：数据库已落库，但回执在返回途中丢失。
                raise httpx.ReadTimeout("database committed; receipt lost")
            if json != payloads[0]:
                # 若第二轮被错误重发且载荷漂移，明确拒绝而不是再建一单。
                return response({"code": 0, "msg": "requestId 已用于另一条工单诉求",
                                 "data": {"outcome": "unknown"}})
            return response({"code": 1, "data": {"ticketNo": "TKreal"}})

        model = ProtocolCheckingModel(responses=[
            # 第一轮：建单 POST 已发出、回执丢失；模型随后给出不可信总结。
            tool_call("create_ticket", {"category": "配送", "content": "少送菜"}, "round1-call"),
            AIMessage(content="结果尚未确认"),
            # 第二轮：同一诉求再次触发工具，但本轮预算已在模型决策后耗尽。
            tool_call("create_ticket", {"category": "配送", "content": "少送菜"}, "round2-call"),
            # 第三轮：同一诉求用原载荷做幂等取回。
            tool_call("create_ticket", {"category": "配送", "content": "少送菜"}, "round3-call"),
        ])
        graph = agent.create_agent(
            model=model, tools=agent._TOOLS,
            middleware=[agent._RequestBudgetMiddleware()],
            checkpointer=InMemorySaver(), context_schema=tools.UserContext,
        )
        original_generate = model._generate

        def generate(messages, **kwargs):
            # 第二轮第一次模型决策（index==2）前把时钟推过本轮预算，
            # 使工具在拿到锁之前就看到剩余预算为 0，从而拒绝重发。
            if model.index == 2:
                now[0] = 60.0
            return original_generate(messages, **kwargs)

        cache = RequestStateCache(600, 100)
        request_id = "continuous-0001"
        session_id = "continuous-ticket"
        message = "转人工登记少送菜"
        config = {"configurable": {"thread_id": f"user-1:{session_id}"}}
        headers = {"X-Internal-Token": "offline-test-token"}
        body = {"userId": 1, "sessionId": session_id,
                "message": message, "requestId": request_id}

        with (patch.object(main.c, "DEEPSEEK_API_KEY", "offline-test-key"),
              patch.object(main.c, "INTERNAL_TOKEN", "offline-test-token"),
              patch.object(tools.c, "MOCK_JAVA", False),
              patch.object(main, "_request_states", cache),
              patch.object(main, "_new_deadline",
                           side_effect=lambda: FakeBudget(55, lambda: now[0])),
              patch.object(agent, "_get_agent", return_value=graph),
              patch.object(main.traceback, "print_exc"),
              patch.object(tools.httpx, "post", side_effect=fake_post) as post,
              patch.object(model, "_generate", side_effect=generate)):
            client = TestClient(main.app)

            def send():
                result = client.post("/agent/chat", headers=headers, json=body)
                self.assertEqual(result.status_code, 200)
                return result.json()

            # ---- 第一轮：回执丢失，结果未知，累计 POST=1 ----
            first = send()
            self.assertEqual(first["outcome"], "unknown")
            self.assertEqual(first["toolCalls"], ["create_ticket"])
            self.assertEqual(post.call_count, 1)
            self.assertEqual(len(payloads), 1)

            # ---- 第二轮：预算耗尽不重发，保留“此前已发送未知”事实 ----
            second = send()
            self.assertEqual(second["outcome"], "unknown")
            self.assertEqual(post.call_count, 1)     # 没有第二次 POST
            self.assertEqual(len(payloads), 1)
            stored = cache._entries[(1, request_id)].context
            self.assertTrue(stored.write_result_unknown)   # 未知事实未被抹去
            self.assertIsNone(stored.ticket_no)
            stopped = graph.get_state(config).values["messages"][-1]
            self.assertEqual(stopped.type, "tool")          # 预算耗尽允许图停在工具消息
            self.assertIn("核对", stopped.content)           # 仍然是“结果待核对”
            self.assertNotIn("尚未提交", stopped.content)    # 不能把已发送未知说成未提交

            # ---- 第三轮：用原始业务载荷取回 TKreal，累计 POST=2 ----
            third = send()
            self.assertEqual(post.call_count, 2)
            self.assertEqual(len(payloads), 2)
            self.assertEqual(payloads[0], payloads[1])       # 两次真实 POST 载荷完全一致
            self.assertEqual(payloads[0]["requestId"], request_id)
            self.assertIsNone(payloads[0]["orderNumber"])
            self.assertIn("TKreal", third["reply"])          # HTTP 含真实工单号
            self.assertEqual(third["outcome"], "completed")
            checkpoint = graph.get_state(config).values["messages"]
            self.assertIn("TKreal", checkpoint[-1].content)  # 检查点同样含真实工单号

            # ---- 第四轮：重复同一请求直接回放，POST 与模型调用都不增加 ----
            index_before = model.index
            with patch.object(main, "_run_chat", wraps=main._run_chat) as run_chat:
                fourth = send()
            run_chat.assert_not_called()
            self.assertEqual(fourth, third)
            self.assertEqual(fourth["outcome"], "completed")
            self.assertIn("TKreal", fourth["reply"])
            self.assertEqual(post.call_count, 2)
            self.assertEqual(len(payloads), 2)
            self.assertEqual(model.index, index_before)


if __name__ == "__main__":
    unittest.main()
