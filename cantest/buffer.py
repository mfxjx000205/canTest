"""帧缓冲：会话打开后收到的帧全部留存（内存热区 + 硬盘冷段 + 逐级折叠）。

这一层回答题目里的三条约束，一条一条对应：

**1) 内存不能溢出**

内存里只留「最近 ``min_window_ns``（默认 10 s）的帧」，其余段落盘并关掉映射。
落盘不是「丢帧」：硬盘预算（物理内存的 :data:`store.PRESSURE_DEFAULT`，默认
50%）用完时，窗口外**最早**的一格被折叠成更粗的时间粒度。折叠按
:data:`_LADDER` 逐级降低（逐帧 → 1 ms → 100 ms → 1 s → 1 min → 只留时间范围），
所以「最老的那部分」永远还有时间范围可查，而不是被一个
``deque(maxlen=...)`` 整段抹掉。

**2) 存储格式可以优化**

一帧压成 16 字节定长头 + ≤8 字节载荷（:mod:`cantest.store` 的 :func:`encode`），
``id_hex`` / ``data`` / ``dlc`` 全部解码时现算。同一个 8 字节扩展帧，
JSON 录制一行 311 字节，紧凑编码 24 字节——**13 倍**的条目容量。

**3) 换入换出**

封口段写成一个文件，用 ``mmap`` 只读映射回来：内存里它是几 KB 的对象，
查历史时按文件偏移直接解码、由操作系统按页换入，进程不再拷一份副本。
这就是题里说的「超过某个时间的帧先存在硬盘」；区别在于回来的时候是
按需换入，而不是把整段读回内存。

时间轴用「纪元 + 槽位」表示：纪元是用户清屏的次数（同一秒内的多次清空合并成
一次，免得时间轴被切碎），槽位是 ``BUCKET_NS`` 纳秒一格（也是段的粗粒度）。
"""

from __future__ import annotations

import bisect
import os
import shutil
import tempfile
import threading
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import can

from . import store
from .clock import now as clock_now

__all__ = ["FrameBuffer", "BufferStats", "Slot", "physical_memory"]

#: 折叠梯子（纳秒粒度），从细到粗。0/1 表示「逐帧」。
_LADDER: Tuple[int, ...] = (
    1,                      # 逐帧
    1_000_000,              # 1 ms
    100_000_000,            # 100 ms
    1_000_000_000,          # 1 s
    60_000_000_000,         # 1 min
)

_SEAL_BYTES = store.CHUNK_MAX_BYTES
_SEAL_FRAMES = store.CHUNK_MAX_FRAMES
_SEAL_NS = store.CHUNK_MAX_NS


class BufferStats:
    """缓冲状态。``model_dump()`` 与 pydantic 模型同一套读法。"""

    __slots__ = ("data",)

    def __init__(self, data: Dict[str, Any]) -> None:
        self.data = data

    def model_dump(self) -> Dict[str, Any]:
        return dict(self.data)

    def __getitem__(self, key: str) -> Any:
        return self.data[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)


class Slot:
    """时间轴上的一格。

    - ``kind="frames"``：逐帧。``chunk is not None`` 表示已落盘（mmap 可读），
      否则帧就在 ``frames`` 里。
    - ``kind="bucket"``：折叠过，``frames`` 是代表帧，``dropped`` 是合并掉的条数。
    - ``kind="span"``：只剩时间范围与通道名，数据在硬盘。
    """

    __slots__ = (
        "epoch", "part", "seq", "kind", "level", "chunk", "frames", "channels",
        "count", "dropped", "start_ts", "end_ts",
    )

    def __init__(
        self,
        epoch: int,
        part: int,
        kind: str,
        level: int = 0,
        chunk: Optional[store.ChunkFile] = None,
        frames: Optional[List[can.Message]] = None,
        channels: Sequence[str] = (),
        start_ts: float = 0.0,
        end_ts: float = 0.0,
        dropped: int = 0,
        seq: int = 0,
    ) -> None:
        self.epoch = epoch
        self.part = part
        # 同一秒（同一 part）里可以有多段：段键必须带 seq，否则后封口的段会把同秒
        # 先封口的段覆盖掉（例如活跃段中途被预算/时钟触发封口时），丢帧且无提示。
        self.seq = seq
        self.kind = kind
        self.level = level
        self.chunk = chunk
        self.frames = frames if frames is not None else []
        self.channels = tuple(channels)
        self.start_ts = chunk.start_ts if chunk is not None else start_ts
        self.end_ts = chunk.end_ts if chunk is not None else end_ts
        self.count = chunk.count if chunk is not None else len(self.frames)
        self.dropped = dropped

    @property
    def key(self) -> Tuple[int, int, int]:
        return (self.epoch, self.part, self.seq)

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"Slot({self.key}, {self.kind}, lvl{self.level}, n={self.count})"


class FrameBuffer:
    """一个会话的全部帧。内部一把可重入锁，由 ``BusSession`` 持有。"""

    def __init__(
        self,
        session_id: str,
        *,
        dir_root: Optional[str] = None,
        pressure: float = store.PRESSURE_DEFAULT,
        min_window_s: float = store.RING_MIN_NS / 1e9,
    ) -> None:
        self.session_id = session_id
        self._lock = threading.RLock()
        self._dir_root = dir_root or os.path.join(tempfile.gettempdir(), "cantest-spool")
        self._dir: Optional[str] = None
        self.pressure = _clamp_pressure(pressure)
        self.min_window_ns = int(max(1.0, float(min_window_s)) * 1e9)

        self._base_ts = clock_now()
        self._base_slot = int(self._base_ts * 1e9) // store.BUCKET_NS
        self._epoch = 0
        self._slots: List[Slot] = []
        self._keys: List[Tuple[int, int, int]] = []

        self._writer: Optional[store.FrameBucket] = None
        self._pending_seal: List[store.FrameBucket] = []
        self._chunk_seq = 0

        self._total = 0
        self._sparse_frames = 0
        self._shed_frames = 0
        self._dropped_frames = 0
        self._cleared = 0
        self._sealed_bytes = 0
        self._sealed_frames = 0

        self._mem_budget = int(_physical_memory() * self.pressure)

    # ------------------------------------------------------------------
    # 属性
    # ------------------------------------------------------------------
    @property
    def base_ts(self) -> float:
        return self._base_ts

    @property
    def epoch(self) -> int:
        return self._epoch

    @property
    def total(self) -> int:
        with self._lock:
            return self._total

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------
    def add(self, msg: can.Message) -> None:
        """收录一帧。串行化由调用方（``BusSession`` 的 RX 锁）保证。"""
        stamp = float(msg.timestamp or clock_now())
        part = self._part_of(stamp)
        with self._lock:
            writer = self._writer
            if (
                writer is None
                or writer.epoch != self._epoch
                or writer.part != part
                # 段的基准是它开始那一刻：30 s 的段用 52 位皮秒装得下，
                # 但一旦活段挂得太久（慢速总线上很常见），就得在基准溢出前重开一段
                or (stamp - writer.start_ts) >= store.CHUNK_MAX_NS / 1e9 * 0.5
            ):
                writer = self._start_bucket(part, stamp)
            writer.append(
                store.encode(msg, writer.start_ts, writer.channel_slot(getattr(msg, "channel", None))),
                stamp,
            )
            self._total += 1
            if (
                writer.count >= _SEAL_FRAMES
                or writer.bytes_ >= _SEAL_BYTES
                or (stamp - writer.start_ts) >= _SEAL_NS / 1e9
            ):
                self._enqueue_seal(writer)

    def add_sparse(self, msg: can.Message) -> None:
        """水线：只记时间范围与通道名，帧本身不存（硬盘已经见底）。"""
        stamp = float(msg.timestamp or clock_now())
        part = self._part_of(stamp)
        with self._lock:
            writer = self._writer
            if writer is None or writer.epoch != self._epoch or writer.part != part:
                writer = self._start_bucket(part, stamp)
            writer.channel_slot(getattr(msg, "channel", None))
            writer.last_ts = max(writer.last_ts, stamp)
            self._sparse_frames += 1
            if (stamp - writer.start_ts) >= _SEAL_NS / 1e9:
                self._enqueue_seal(writer)

    def _start_bucket(self, part: int, stamp: float) -> store.FrameBucket:
        old = self._writer
        if old is not None:
            self._enqueue_seal(old)
        bucket = store.FrameBucket(self._epoch, part, stamp)
        self._writer = bucket
        return bucket

    def _enqueue_seal(self, bucket: Optional[store.FrameBucket]) -> None:
        """把活段移入待落盘队列，不在收帧热路径上做磁盘 I/O。"""
        self._writer = None
        if bucket is None or not bucket.channels:
            return
        self._pending_seal.append(bucket)

    def _seal(self, bucket: store.FrameBucket) -> None:
        self._writer = None
        if bucket is None or not bucket.channels:
            return
        blob = store.pack_chunk(
            store.CHUNK_FLAG_NONE, bucket.channels, bucket.frozen(),
            bucket.start_ts, bucket.last_ts, bucket.count, base_ts=bucket.start_ts,
        )
        self._chunk_seq += 1
        name = f"{bucket.epoch}-{bucket.part}-{self._chunk_seq}.ctch"
        try:
            path = store.write_chunk(self._ensure_dir(), name, blob)
            info = store.open_chunk_file(path)
        except (OSError, ValueError):
            # 写不进去（磁盘满 / 权限）也不能让 RX 线程崩：留在内存里，
            # 空间交给折叠去腾。
            frames = list(store.walk(bucket.frozen(), bucket.start_ts, bucket.channels))
            self._put_slot(
                Slot(bucket.epoch, bucket.part, "frames", frames=frames,
                     start_ts=bucket.start_ts, end_ts=bucket.last_ts, seq=self._chunk_seq)
            )
            return
        self._sealed_bytes += info.size_bytes
        self._sealed_frames += info.count
        self._put_slot(Slot(bucket.epoch, bucket.part, "frames", chunk=info, seq=self._chunk_seq))

    def _put_slot(self, slot: Slot) -> None:
        idx = bisect.bisect_left(self._keys, slot.key)
        if idx < len(self._keys) and self._keys[idx] == slot.key:
            self._slots[idx] = slot
        else:
            self._keys.insert(idx, slot.key)
            self._slots.insert(idx, slot)

    def _part_of(self, stamp: float) -> int:
        return int(stamp * 1e9) // store.BUCKET_NS - self._base_slot

    def _ensure_dir(self) -> str:
        if self._dir is None:
            path = os.path.join(self._dir_root, self.session_id)
            os.makedirs(path, exist_ok=True)
            self._dir = path
        return self._dir

    # ------------------------------------------------------------------
    # 预算 / 折叠
    # ------------------------------------------------------------------
    def trim(self) -> None:
        """封口超时的活段并落盘待封口段，再按预算把窗口外的格逐级折叠。

        磁盘落盘放在锁外执行，避免阻塞 RX 线程收帧。
        """
        pending_jobs: List[Tuple[store.FrameBucket, int]] = []
        spool_dir: Optional[str] = None
        with self._lock:
            writer = self._writer
            if writer is not None and writer.channels and (clock_now() - writer.start_ts) >= _SEAL_NS / 1e9:
                self._enqueue_seal(writer)
            if self._pending_seal:
                spool_dir = self._ensure_dir()
                for bucket in self._pending_seal:
                    self._chunk_seq += 1
                    pending_jobs.append((bucket, self._chunk_seq))
                self._pending_seal.clear()

        # 锁外执行序列化、校验和计算和写盘
        sealed_results: List[Tuple[store.FrameBucket, int, Optional[store.ChunkFile], Optional[List[can.Message]]]] = []
        if pending_jobs and spool_dir is not None:
            for bucket, seq in pending_jobs:
                blob = store.pack_chunk(
                    store.CHUNK_FLAG_NONE, bucket.channels, bucket.frozen(),
                    bucket.start_ts, bucket.last_ts, bucket.count, base_ts=bucket.start_ts,
                )
                name = f"{bucket.epoch}-{bucket.part}-{seq}.ctch"
                try:
                    path = store.write_chunk(spool_dir, name, blob)
                    info = store.open_chunk_file(path)
                except (OSError, ValueError):
                    frames = list(store.walk(bucket.frozen(), bucket.start_ts, bucket.channels))
                    sealed_results.append((bucket, seq, None, frames))
                else:
                    sealed_results.append((bucket, seq, info, None))

        with self._lock:
            for bucket, seq, info, frames in sealed_results:
                if self._epoch != bucket.epoch or self._dir is None:
                    if info is not None:
                        info.release()
                    continue
                if info is not None:
                    self._sealed_bytes += info.size_bytes
                    self._sealed_frames += info.count
                    self._put_slot(Slot(bucket.epoch, bucket.part, "frames", chunk=info, seq=seq))
                elif frames is not None:
                    self._put_slot(
                        Slot(bucket.epoch, bucket.part, "frames", frames=frames,
                             start_ts=bucket.start_ts, end_ts=bucket.last_ts, seq=seq)
                    )
            if not self._slots:
                return
            newest = self._newest_part()
            window = max(1, self.min_window_ns // store.BUCKET_NS)
            cutoff = newest - window
            # 预算不够时从最老往回折；每折一格最多往下走一级，所以最多
            # 折 len(slots)*len(_LADDER) 次就到最粗一级、预算必然收敛。
            for _ in range(len(self._slots) * len(_LADDER) + 8):
                if self._sealed_bytes <= self._mem_budget:
                    break
                if not self._fold_oldest(cutoff):
                    break
            self._enforce_hard_limit(hard=True)

    def _fold_oldest(self, cutoff: int) -> bool:
        """把最老的一格折叠一级。返回是否真的折叠了。

        已经到最粗一级（``span``，只剩时间范围、数据早已删除）的格跳过；
        除此之外**从最老的一格开始折**——哪怕它还在最近窗口里。窗口保护只
        体现在正常运行时（预算没超就不折），一旦真的超预算，先折最老的
        （哪怕它只折一级、仍留代表帧），总比让预算循环空转、最后整格删掉好。
        """
        for slot in self._slots:
            if slot.kind == "span" and slot.chunk is None:
                continue  # 这格已经没数据了，折叠不会释放任何东西
            self._step_down(slot)
            return True
        return False

    def _newest_part(self) -> int:
        newest = self._slots[-1].part if self._slots else 0
        for bucket in self._pending_seal:
            newest = max(newest, bucket.part)
        if self._writer is not None:
            newest = max(newest, self._writer.part)
        return newest

    def _to_chunk(self, slot: Slot) -> None:
        """把内存里逐帧的一格写盘并换成 mmap，腾出内存。"""
        if slot.chunk is not None or not slot.frames:
            return
        channels: List[str] = []
        data = bytearray()
        base = float(slot.frames[0].timestamp)
        for frame in slot.frames:
            name = "" if getattr(frame, "channel", None) is None else str(frame.channel)
            try:
                idx = channels.index(name)
            except ValueError:
                channels.append(name)
                idx = len(channels) - 1
            data += store.encode(frame, base, idx)
        last = float(slot.frames[-1].timestamp)
        blob = store.pack_chunk(
            store.CHUNK_FLAG_NONE, channels, bytes(data), base, last, len(slot.frames), base_ts=base,
        )
        self._chunk_seq += 1
        name = f"{slot.epoch}-{slot.part}-{self._chunk_seq}.ctch"
        try:
            path = store.write_chunk(self._ensure_dir(), name, blob)
            info = store.open_chunk_file(path)
        except (OSError, ValueError):
            return  # 写不进去就留着内存副本：宁可占内存也不丢帧
        self._sealed_bytes += info.size_bytes
        self._sealed_frames += info.count
        slot.frames = []
        slot.chunk = info

    def _step_down(self, slot: Slot) -> None:
        """把一格往折叠梯子的下一级挪（更粗）。"""
        if slot.kind == "span":
            if slot.chunk is not None:
                self._until(slot.chunk)
                slot.chunk = None
            return
        if slot.level + 1 >= len(_LADDER):
            self._to_span(slot)
            return
        frames = self._read_frames(slot)
        if slot.chunk is not None:
            self._until(slot.chunk)
            slot.chunk = None
        slot.level += 1
        slot.kind = "bucket"
        slot.frames = _thin(frames, _LADDER[slot.level])
        slot.dropped += max(0, len(frames) - len(slot.frames))
        slot.count = len(slot.frames)
        slot.channels = tuple(sorted({"" if getattr(f, "channel", None) is None else str(f.channel) for f in frames})) or slot.channels

    def _to_span(self, slot: Slot) -> None:
        """最粗一级：只留「这段时间有帧、通道是这些」。

        时间范围必须**保留原有的** ``start_ts`` / ``end_ts``（它们是这一格在
        时间轴上的边界），而不是取代表帧的时间戳——后者在折叠到只剩 1 条时
        会把整格的时间范围缩成一个点，历史里就看不出「这一段有数据」。
        """
        frames = self._read_frames(slot) if (slot.chunk is not None or slot.frames) else []
        if slot.chunk is not None:
            self._until(slot.chunk)
            slot.chunk = None
        if frames:
            if not slot.start_ts:
                slot.start_ts = float(frames[0].timestamp)
            slot.end_ts = max(slot.end_ts, float(frames[-1].timestamp))
            slot.channels = tuple(
                sorted({"" if getattr(f, "channel", None) is None else str(f.channel) for f in frames})
            )
        slot.kind = "span"
        slot.level = len(_LADDER) - 1
        slot.frames = []
        slot.dropped += max(0, len(frames) - 1)
        slot.count = 0

    def _until(self, chunk: store.ChunkFile) -> None:
        self._sealed_bytes -= chunk.size_bytes
        self._sealed_frames -= chunk.count
        chunk.release()

    def _read_frames(self, slot: Slot) -> List[can.Message]:
        if slot.chunk is not None:
            chunk = slot.chunk
            buf, offset = chunk.map()
            return list(store.walk(buf, chunk.base_ts, chunk.channels, offset))
        return list(slot.frames)

    def _advance_cutoff(self, cutoff: int) -> int:
        """（已不使用）保留给硬上限使用的「推进水线」辅助。

        原先用它跳过已折叠到最粗的 span，但后来发现「窗口外」没有可折的格时
        会让预算永远收不回来，于是 ``_fold_oldest`` 改成从最老一格折起
        （不按 cutoff 截断）。这里保留函数仅为兼容，实际不再调用。
        """
        return cutoff

    def _enforce_hard_limit(self, hard: bool = False) -> None:
        """极端兜底：折叠梯子都走完了还超预算时，从最老往回删格。

        只在「最近窗口自己就比预算大」这种极端配置下才会触发（比如给 1 Mbps
        满速线设 60 s 的窗口而硬盘配额只有几 MB）。被删掉的时间范围记在
        ``shed`` 里，让它可见，而不是悄悄变少。

        ``hard`` 为真表示调用方（``trim``）已经折叠过一轮仍不达标；
        否则只做「超 1.5 倍」的粗兜底，避免在收帧路径上做过多的没必要的删除。
        """
        limit = self._mem_budget if hard else self._mem_budget * 1.5
        if self._sealed_bytes <= limit:
            return
        newest = self._newest_part()
        window = max(1, self.min_window_ns // store.BUCKET_NS)
        cutoff = self._advance_cutoff(newest - window)
        for slot in list(self._slots):
            if self._sealed_bytes <= self._mem_budget:
                break
            if slot.part > cutoff:
                break
            if slot.chunk is not None:
                self._until(slot.chunk)
            self._shed_frames += max(1, slot.count + slot.dropped)
            self._slots.remove(slot)
            self._keys.remove(slot.key)

    # ------------------------------------------------------------------
    # 读取
    # ------------------------------------------------------------------
    def snapshot(self, epoch: int = 0, newest_first: bool = False) -> Tuple[List[Any], List[store.ChunkFile]]:
        """快照一个纪元里的可读部分，供 ``history`` / ``history_page`` 扫描。

        返回 ``(items, pool)``。``items`` 每项带时间边界，调用方可以先按
        边界整项跳过（不用解码），再按需解码：

        - ``("raw", bytes, channels, start_ts, end_ts)``：内存里正在追加的活段
        - ``("chunk", ChunkFile)``：已落盘的段（``chunk.start_ts`` / ``end_ts``）
        - ``("frames", [msg], dropped, start_ts, end_ts)``：内存/折叠后的帧
        - ``("span", start_ts, end_ts, channels, dropped)``：只剩时间范围

        默认按时间升序（旧 → 新）；``newest_first=True`` 时活段在前、段逆序，
        让「从最新往前翻页」不必先解码新段再丢掉。
        ``pool`` 里是已 ``pin`` 的段，用完必须交给 :meth:`release`。
        """
        with self._lock:
            items: List[Any] = []
            pool: List[store.ChunkFile] = []

            def add_raw() -> None:
                writer = self._writer
                if writer is not None and writer.epoch >= epoch and writer.channels:
                    items.append(
                        ("raw", writer.frozen(), list(writer.channels), writer.start_ts, writer.last_ts)
                    )

            def add_pending(reverse: bool) -> None:
                seq = reversed(self._pending_seal) if reverse else self._pending_seal
                for bucket in seq:
                    if bucket.epoch >= epoch and bucket.channels:
                        items.append(
                            ("raw", bucket.frozen(), list(bucket.channels), bucket.start_ts, bucket.last_ts)
                        )

            def add_slot(slot: Slot) -> None:
                if slot.epoch < epoch:
                    return
                if slot.kind == "frames" and slot.chunk is not None:
                    slot.chunk.pin()
                    pool.append(slot.chunk)
                    items.append(("chunk", slot.chunk))
                elif slot.kind == "frames":
                    if slot.frames:
                        items.append(
                            ("frames", slot.frames, 0,
                             float(slot.frames[0].timestamp), float(slot.frames[-1].timestamp))
                        )
                elif slot.kind == "bucket":
                    items.append(
                        ("frames", slot.frames, slot.dropped, slot.start_ts, slot.end_ts)
                    )
                elif slot.kind == "span":
                    items.append(("span", slot.start_ts, slot.end_ts, list(slot.channels), 0))

            if newest_first:
                add_raw()
                add_pending(reverse=True)
                for slot in reversed(self._slots):
                    add_slot(slot)
            else:
                for slot in self._slots:
                    add_slot(slot)
                add_pending(reverse=False)
                add_raw()
            return items, pool

    def release(self, pool: Sequence[store.ChunkFile]) -> None:
        for chunk in pool:
            chunk.unpin()

    # ------------------------------------------------------------------
    # 清空 / 关闭
    # ------------------------------------------------------------------
    def clear(self) -> Tuple[int, int]:
        """清空缓冲并进入新纪元，返回 ``(清掉的帧, 清掉的段)``。"""
        with self._lock:
            dropped = self._total
            chunks = 0
            for slot in self._slots:
                if slot.chunk is not None:
                    slot.chunk.release()
                    chunks += 1
            self._slots = []
            self._keys = []
            self._writer = None
            self._pending_seal.clear()
            self._total = 0
            self._sparse_frames = 0
            self._shed_frames = 0
            self._sealed_bytes = 0
            self._sealed_frames = 0
            self._cleared += 1
            # 纪元按时间推进（同一秒内的多次清空合并），这样时间轴不会被切成碎片
            self._epoch = max(
                self._epoch + 1, int(clock_now() * 1e9) // store.BUCKET_NS - self._base_slot
            )
            return dropped, chunks

    def close(self) -> None:
        with self._lock:
            for slot in self._slots:
                if slot.chunk is not None:
                    slot.chunk.release()
            self._slots = []
            self._keys = []
            self._writer = None
            self._pending_seal.clear()
            self._sealed_bytes = 0
            self._sealed_frames = 0
            directory, self._dir = self._dir, None
        if directory:
            shutil.rmtree(directory, ignore_errors=True)

    # ------------------------------------------------------------------
    # 统计
    # ------------------------------------------------------------------
    def stats(self) -> BufferStats:
        with self._lock:
            live = sum(slot.count for slot in self._slots if slot.kind in ("frames", "bucket"))
            live += sum(bucket.count for bucket in self._pending_seal)
            spans = sum(1 for slot in self._slots if slot.kind == "span")
            folded = sum(slot.dropped for slot in self._slots)
            return BufferStats(
                {
                    "epochs_cleared": self._cleared,
                    "frames": self._total,
                    "frames_live": live,
                    "spooled": self._sealed_frames,
                    "spooled_bytes": self._sealed_bytes,
                    "slots": len(self._slots),
                    "spans": spans,
                    "folded": folded,
                    "sparse_frames": self._sparse_frames,
                    "shed_frames": self._shed_frames,
                    "mem_limit_mib": round(self._mem_budget / (1 << 20), 1),
                    "disk_used_mib": round(self._sealed_bytes / (1 << 20), 1),
                }
            )


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def _thin(frames: List[can.Message], bucket_ns: int) -> List[can.Message]:
    """按时间分桶，每桶留第一帧作代表帧。"""
    if bucket_ns <= 1 or not frames:
        return list(frames)
    keep: List[can.Message] = []
    current: Optional[int] = None
    size = bucket_ns / 1e9
    for msg in frames:
        stamp = int(float(msg.timestamp or 0) / size)
        if stamp != current:
            current = stamp
            keep.append(msg)
    return keep


def _clamp_pressure(value: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return store.PRESSURE_DEFAULT
    return max(store.PRESSURE_MIN, min(store.PRESSURE_MAX, number))


def _physical_memory() -> int:
    try:
        return int(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES"))
    except (AttributeError, ValueError, OSError, TypeError):
        pass
    if os.name == "nt":  # pragma: no cover - Windows 分支
        import ctypes

        class _Status(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = _Status()
        status.dwLength = ctypes.sizeof(_Status)
        try:
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):  # type: ignore[attr-defined]
                return int(status.ullTotalPhys)
        except (AttributeError, OSError):
            pass
    return 512 * 1024 * 1024


def physical_memory() -> int:  # 公开别名，CLI / API 诊断用
    return _physical_memory()
