# redis_memory.py —— 把会话检查点落到 Redis，让"多轮记忆"熬过进程重启
#
# 【要解决什么问题】
#   ManagedMemorySaver 已经做了容量上限、闲置过期和轮次压缩，但数据只在进程内存里：
#   容器重启一次，用户上一轮说的话就全丢了，用户得重新描述一遍订单号。
#
# 【为什么不是直接换官方 Redis checkpointer】
#   官方 langgraph-checkpoint-redis 需要多一个较重的依赖并绑定特定版本；
#   而"进程内 saver + 请求结束后存一份快照"已经满足本项目诉求：
#   同一会话同一时刻只会有一个请求在跑（agent.py 里按 thread_id 加锁），不存在并发写冲突。
#
# 【怎么存】
#   复用 InMemorySaver 的 storage / writes / blobs 三个字典（都是普通可 pickle 结构），
#   在 compact() 之后整份快照写进 Redis，key = sky:mem:{thread_id}，TTL 与会话闲置过期一致。
#   某会话第一次进入时若内存里没有，就从 Redis 反序列化回来。
#
# 【失败策略】
#   Redis 挂了不能把对话也搞挂：所有 Redis 操作都 try/except 吞掉异常，
#   退化成纯内存模式（本次记忆不持久，但对话照常可用）。这是"降级"而不是"熔断"。
#
# 【安全边界】
#   反序列化用 pickle，只读本机 Redis 里自己写的 key（同一信任域）。
#   若日后 Redis 变成共享实例，应改为不可执行的反序列化格式（如 JSON + 显式 schema）。
import pickle
from collections import defaultdict
from contextlib import contextmanager

from managed_memory import ManagedMemorySaver


class RedisBackedMemorySaver(ManagedMemorySaver):
    """在 ManagedMemorySaver 基础上加一层 Redis 往返；Redis 不可用时自动退化。"""

    def __init__(self, *, max_sessions: int, max_turns: int, ttl_seconds: float,
                 redis_url: str, clock=None):
        kwargs = {"max_sessions": max_sessions, "max_turns": max_turns,
                  "ttl_seconds": ttl_seconds}
        if clock is not None:
            kwargs["clock"] = clock
        super().__init__(**kwargs)
        import redis  # 延迟导入：没配 Redis 时不影响进程启动
        self._redis = redis.Redis.from_url(
            redis_url, socket_timeout=2, socket_connect_timeout=2,
            decode_responses=False,
        )
        self._redis_ttl = max(1, int(ttl_seconds))
        self._restored = set()

    # ---------- 内部：key 与快照 ----------
    @staticmethod
    def _key(thread_id: str) -> str:
        return f"sky:mem:{thread_id}"

    def _snapshot(self, thread_id: str) -> dict:
        """把该会话的 storage / writes / blobs 三份数据一起打包。

        关键坑：InMemorySaver 在 put() 时会把 checkpoint 的 channel_values 拆出来，
        按 (thread_id, checkpoint_ns, channel, version) 四元组存进 self.blobs。
        只按 thread_id 取 blobs 会取到空字典 —— 恢复出来就是"有检查点但没有消息"，
        表现出来正是"重启后它说不记得"。
        """
        blobs = {}
        for key, value in self.blobs.items():
            if isinstance(key, tuple) and key and key[0] == thread_id:
                blobs[key] = value
        writes = {}
        for key, value in self.writes.items():
            # InMemorySaver 的外层键是 (thread_id, checkpoint_ns, checkpoint_id)；
            # 不能用 thread_id 字符串再做一层 get，否则 pending writes 会全部丢失。
            if isinstance(key, tuple) and key and key[0] == thread_id:
                writes[key] = value
        return {
            "storage": dict(self.storage.get(thread_id, {})),
            "writes": writes,
            "blobs": blobs,
        }

    def _restore(self, thread_id: str) -> None:
        if thread_id in self._restored:
            return
        self._restored.add(thread_id)
        # R3-10: 本地内存已经产生该会话的检查点（例如断连期间只写内存的新轮次），
        # 说明本地状态比 Redis 里的旧快照更新。此时绝不能用旧快照静默覆盖本地
        # 轮次；本地状态优先，只是本次不加载 Redis 快照。全新 saver 的本地 storage
        # 为空，仍会正常从 Redis 恢复历史（含 pending_writes）。
        local = self.storage.get(thread_id)
        if local:
            return
        try:
            raw = self._redis.get(self._key(thread_id))
            if not raw:
                return
            data = pickle.loads(raw)
            if not isinstance(data, dict):
                return
            # 用 defaultdict 还原，保持父类"缺 ns 自动建空层"的行为，避免 KeyError
            self.storage[thread_id] = defaultdict(dict, data.get("storage") or {})
            restored_writes = data.get("writes") or {}
            if isinstance(restored_writes, dict):
                for key, value in restored_writes.items():
                    # 新快照保存完整外层键；旧格式若以 thread_id 为键则没有可恢复的
                    # checkpoint 关联，保持缺失状态，不能凭空补出已遗失的回执。
                    if isinstance(key, tuple) and key and key[0] == thread_id:
                        self.writes[key] = value
            for key, value in (data.get("blobs") or {}).items():
                self.blobs[key] = value
        except Exception:
            # Redis 不可用 / 快照损坏：当作没有历史，不影响本轮对话
            self._restored.discard(thread_id)

    def _persist(self, thread_id: str) -> None:
        try:
            payload = pickle.dumps(self._snapshot(thread_id), protocol=4)
            self._redis.setex(self._key(thread_id), self._redis_ttl, payload)
        except Exception:
            return

    # ---------- 覆盖父类钩子 ----------
    @contextmanager
    def session(self, thread_id: str):
        """进入会话时把历史从 Redis 捞回来；退出仍走父类的过期/容量逻辑。"""
        with super().session(thread_id):
            self._restore(thread_id)
            yield

    def compact(self, thread_id: str):
        """父类压缩完内存里的检查点后，立刻存一份到 Redis。"""
        super().compact(thread_id)
        self._persist(thread_id)

    def _remove(self, thread_id):
        """内存淘汰/过期时，Redis 里的同一会话也一起清掉，避免出现"内存没了但 Redis 还占着"。"""
        super()._remove(thread_id)
        self._restored.discard(thread_id)
        try:
            self._redis.delete(self._key(thread_id))
        except Exception:
            pass
