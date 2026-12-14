"""容量压缩与失败恢复联合回归：真实图、真实 pending_writes，模型和 HTTP 离线。"""

import pickle
from threading import Event
import unittest
from unittest.mock import patch

from langchain.agents import create_agent
from langchain.tools import tool
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

import agent
from managed_memory import ManagedMemorySaver
from redis_memory import RedisBackedMemorySaver
from test_agent_recovery import ProtocolCheckingModel, ticket_response, validate_tool_protocol
import tools
from tools import UserContext


class FakeRedis:
    """共享字节存储，只实现快照使用的 Redis 命令；不连接真实 Redis。"""

    def __init__(self, shared=None):
        self.data = {} if shared is None else shared

    @classmethod
    def from_url(cls, url, **kwargs):
        raise AssertionError("test must inject the shared fake redis")

    def get(self, key):
        return self.data.get(key)

    def setex(self, key, ttl, value):
        self.data[key] = value

    def delete(self, key):
        self.data.pop(key, None)


class MemoryRecoveryTest(unittest.TestCase):
    def exercise_partial_failure(self, *, old_turn=False, compactions=1, redis_shared=None):
        written = Event()
        failure_calls = []

        @tool
        def failing_tool() -> str:
            """离线模拟并行工具已完成写入后的另一工具异常。"""
            failure_calls.append("called")
            if not written.wait(timeout=2):
                raise AssertionError("ticket write did not start")
            raise RuntimeError("offline partial tool failure")

        scripted = [AIMessage(content="", tool_calls=[
            {"name": "create_ticket", "args": {"category": "配送", "content": "配送一直未到"},
             "id": "completed-ticket"},
            {"name": "failing_tool", "args": {}, "id": "interrupted-tool"},
        ]), AIMessage(content="工单已登记，请等待人工处理")]
        if old_turn:
            scripted.insert(0, AIMessage(content="欢迎咨询"))
        model = ProtocolCheckingModel(responses=scripted)
        if redis_shared is None:
            memory = ManagedMemorySaver(max_sessions=2, max_turns=1, ttl_seconds=60)
        else:
            with patch("redis.Redis.from_url", return_value=FakeRedis(redis_shared)):
                memory = RedisBackedMemorySaver(max_sessions=2, max_turns=1, ttl_seconds=60,
                                                redis_url="redis://offline-test/0")
        graph = create_agent(model=model, tools=[tools.create_ticket, failing_tool],
                             checkpointer=memory, context_schema=UserContext)
        thread = "user-1:compact-partial-failure"
        graph_config = {"configurable": {"thread_id": thread}}
        first_context = UserContext(1, "first-request-001")
        next_context = UserContext(1, "second-request-002")

        def post_response(*args, **kwargs):
            written.set()
            return ticket_response()

        agent_graph = graph
        with (patch.object(agent, "_get_agent", side_effect=lambda: agent_graph),
              patch.object(tools.c, "MOCK_JAVA", False),
              patch.object(tools.httpx, "post", side_effect=post_response) as post):
            with memory.session(thread):
                if old_turn:
                    graph.invoke({"messages": [HumanMessage("较早的咨询")]},
                                 context=UserContext(1, "older-request-000"), config=graph_config)
                    memory.compact(thread)
                with self.assertRaisesRegex(RuntimeError, "offline partial tool failure"):
                    graph.invoke({"messages": [HumanMessage("帮我转人工")]},
                                 context=first_context, config=graph_config)
                self.assertEqual(first_context.ticket_no, "TKconfirmed")
                self.assertTrue(memory.get_tuple(graph_config).pending_writes)
                before = graph.get_state(graph_config)
                for _ in range(compactions):
                    memory.compact(thread)
                after = graph.get_state(graph_config)
                self.assertEqual(before.next, after.next)
                # max_turns=1 时只删除较早完整轮，失败轮与 pending 的成功回执应保留。
                last_human = max(index for index, message in enumerate(before.values["messages"])
                                 if message.type == "human")
                self.assertEqual(before.values["messages"][last_human:], after.values["messages"])
                self.assertTrue(any(isinstance(message, ToolMessage)
                                    and message.tool_call_id == "completed-ticket"
                                    and "TKconfirmed" in message.content
                                    for message in after.values["messages"]))
                expected_pending = list(memory.get_tuple(graph_config).pending_writes)
                if redis_shared is not None:
                    foreign_key = ("user-2:other-session", "", "other-checkpoint")
                    memory.writes[foreign_key] = {"foreign": ("foreign", "x", b"value", "")}
                    memory._persist(thread)
                    raw = redis_shared[memory._key(thread)]
                    snapshot = pickle.loads(raw)
                    self.assertNotIn("user-2:other-session", str(snapshot["writes"].keys()))

                    with patch("redis.Redis.from_url", return_value=FakeRedis(redis_shared)):
                        restored_memory = RedisBackedMemorySaver(
                            max_sessions=2, max_turns=1, ttl_seconds=60,
                            redis_url="redis://offline-test/0")
                    restored_graph = create_agent(
                        model=model, tools=[tools.create_ticket, failing_tool],
                        checkpointer=restored_memory, context_schema=UserContext)
                    agent_graph = restored_graph
                    with restored_memory.session(thread):
                        restored_tuple = restored_memory.get_tuple(graph_config)
                        self.assertEqual(list(restored_tuple.pending_writes), expected_pending)
                        self.assertEqual(restored_graph.get_state(graph_config).values["messages"],
                                         after.values["messages"])
                        self.assertIn("completed-ticket", str(restored_tuple.pending_writes))
                        self.assertIn("TKconfirmed", str(restored_tuple.pending_writes))
                        self.assertFalse(any(
                            key[0] != thread for key in restored_memory.writes))
            self.assertEqual(agent.run(1, "compact-partial-failure", "工单登记了吗", context=next_context),
                             ("工单已登记，请等待人工处理", []))

        self.assertEqual(post.call_count, 1)
        self.assertEqual(failure_calls, ["called"])
        self.assertIsNone(next_context.ticket_no)
        validate_tool_protocol(model.seen[-1])
        receipts = [message for message in model.seen[-1] if isinstance(message, ToolMessage)]
        self.assertEqual(len(receipts), 2)
        by_call = {message.tool_call_id: message for message in receipts}
        self.assertEqual(by_call["completed-ticket"].status, "success")
        self.assertIn("TKconfirmed", by_call["completed-ticket"].content)
        self.assertEqual(by_call["interrupted-tool"].status, "error")
        self.assertIn("无法确认", by_call["interrupted-tool"].content)

    def test_compaction_preserves_partial_success_without_replaying_tools(self):
        self.exercise_partial_failure()

    def test_repeated_compaction_trims_old_turn_but_preserves_pending_receipt(self):
        self.exercise_partial_failure(old_turn=True, compactions=3)

    def test_redis_snapshot_round_trip_preserves_pending_receipts_for_new_saver(self):
        self.exercise_partial_failure(redis_shared={})

    def test_reconnect_does_not_overwrite_local_turns_written_while_disconnected(self):
        # R3-10: A 已持久化到 Redis；断连期间 B 只写内存；恢复连接后处理 C 时，
        # _restore 不得用旧快照（只有 A）静默覆盖本地较新的 B 轮次。
        # 不自动重放任何写工具——只验证记忆状态优先级。
        shared = {}
        thread = "user-1:reconnect-local"
        cfg = {"configurable": {"thread_id": thread}}

        with patch("redis.Redis.from_url", return_value=FakeRedis(shared)):
            saver_a = RedisBackedMemorySaver(
                max_sessions=4, max_turns=10, ttl_seconds=60, redis_url="redis://offline-test/0")
        graph_a = create_agent(
            model=ProtocolCheckingModel(responses=[AIMessage(content="答复A")]),
            tools=[tools.create_ticket], checkpointer=saver_a, context_schema=UserContext)
        with saver_a.session(thread):
            graph_a.invoke({"messages": [HumanMessage("轮次A")]},
                           context=UserContext(1, "req-A-0001"), config=cfg)
            saver_a.compact(thread)   # 持久化 A 到共享 Redis
        self.assertIn(saver_a._key(thread), shared)

        # 模拟重启后的新 saver，且此刻 Redis 断连：B 只能写内存。
        with patch("redis.Redis.from_url", return_value=FakeRedis(shared)):
            saver_b = RedisBackedMemorySaver(
                max_sessions=4, max_turns=10, ttl_seconds=60, redis_url="redis://offline-test/0")
        graph_b = create_agent(
            model=ProtocolCheckingModel(responses=[AIMessage(content="答复B")]),
            tools=[tools.create_ticket], checkpointer=saver_b, context_schema=UserContext)
        with (patch.object(saver_b._redis, "get", side_effect=Exception("offline")),
              patch.object(saver_b._redis, "setex", side_effect=Exception("offline"))):
            with saver_b.session(thread):
                graph_b.invoke({"messages": [HumanMessage("轮次B")]},
                               context=UserContext(1, "req-B-0002"), config=cfg)
                saver_b.compact(thread)   # 断连：persist 静默失败，B 仅存内存
        # 断连失败后该 thread 未被标记为已恢复，下次进入会再次尝试 _restore。
        self.assertNotIn(thread, saver_b._restored)
        # 恢复连接后进入会话（处理 C 前读取状态）：本地 B 不得被旧快照覆盖。
        with saver_b.session(thread):
            before = [m.content for m in graph_b.get_state(cfg).values["messages"]
                      if m.type == "human"]
        self.assertIn("轮次B", before,
                      "恢复连接时旧快照覆盖了断连期间仅写内存的 B 轮次")

    def test_restore_preserves_confirmed_ticket_receipt_after_reconnect(self):
        # R3-10: 断连期间写入的已确认工单回执（pending_writes）在恢复后同样不得丢失。
        shared = {}
        thread = "user-1:reconnect-receipt"
        cfg = {"configurable": {"thread_id": thread}}
        with patch("redis.Redis.from_url", return_value=FakeRedis(shared)):
            saver_a = RedisBackedMemorySaver(
                max_sessions=4, max_turns=10, ttl_seconds=60, redis_url="redis://offline-test/0")
        graph_a = create_agent(
            model=ProtocolCheckingModel(responses=[AIMessage(content="答复A")]),
            tools=[tools.create_ticket], checkpointer=saver_a, context_schema=UserContext)
        with saver_a.session(thread):
            graph_a.invoke({"messages": [HumanMessage("轮次A")]},
                           context=UserContext(1, "req-ra-0001"), config=cfg)
            saver_a.compact(thread)
        with patch("redis.Redis.from_url", return_value=FakeRedis(shared)):
            saver_b = RedisBackedMemorySaver(
                max_sessions=4, max_turns=10, ttl_seconds=60, redis_url="redis://offline-test/0")
        graph_b = create_agent(
            model=ProtocolCheckingModel(responses=[AIMessage(content="答复B")]),
            tools=[tools.create_ticket], checkpointer=saver_b, context_schema=UserContext)
        with (patch.object(saver_b._redis, "get", side_effect=Exception("offline")),
              patch.object(saver_b._redis, "setex", side_effect=Exception("offline"))):
            with saver_b.session(thread):
                graph_b.invoke({"messages": [HumanMessage("轮次B")]},
                               context=UserContext(1, "req-rb-0002"), config=cfg)
                saver_b.compact(thread)
        with saver_b.session(thread):
            human = [m.content for m in graph_b.get_state(cfg).values["messages"]
                     if m.type == "human"]
        self.assertIn("轮次B", human)

    def test_restore_accepts_missing_or_empty_legacy_writes_without_fabrication(self):
        for legacy_writes in (None, {}):
            with self.subTest(legacy_writes=legacy_writes):
                shared = {}
                with patch("redis.Redis.from_url", return_value=FakeRedis(shared)):
                    memory = RedisBackedMemorySaver(max_sessions=2, max_turns=1, ttl_seconds=60,
                                                    redis_url="redis://offline-test/0")
                thread = "user-1:legacy-snapshot"
                snapshot = {"storage": {}, "blobs": {}}
                if legacy_writes is not None:
                    snapshot["writes"] = legacy_writes
                shared[memory._key(thread)] = pickle.dumps(snapshot)
                with memory.session(thread):
                    self.assertEqual(list(memory.writes[thread]), [])


if __name__ == "__main__":
    unittest.main()
