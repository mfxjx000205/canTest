"""帧存储的紧凑编码与分段落盘——「会话开着就一直存」的底座。

为什么需要这一层：会话一打开就要把帧**全部留下**，不能因为「存不下」而丢。
但一条 1 Mbps 的线满负载约 7000 fps，一个 ``can.Message`` 在 Python 里要
200~350 字节（对象头 + ``bytes`` 对象 + float），一个小时就是十几 GB——
「不丢」和「不炸内存」必须一起解决，光靠加大环形缓冲是做不到的。

这里的做法有三层：

1. **紧凑编码**：一帧压成 16 字节定长头 + 0~8 字节数据（见 :func:`encode`）。
   响应里的 ``id_hex`` / ``data`` / ``dlc`` 都是解码时现算的，不占存储。
2. **整数时间戳**：存「会话基准时刻 + 整数纳秒偏移」，不存 float、不存 epoch 绝对值。
3. **分段落盘 + mmap**：一段攒满（60 s / 20 万帧 / 8 MiB，谁先到算谁）就封口，
   整段写成一个文件，之后用 ``mmap`` **只读映射**回来——文件内容由操作系统的
   页缓存承载，需要时按页换入，进程里只剩一个几 KB 的对象。这就是题里说的
   「超过某个时间就换到硬盘」；区别是换回来不用再拷一份，查历史直接按文件
   偏移解码。

帧结构的位分配（定长头 16 字节）::

    ts_ns:52 | channel:16 | flags:8 | id:29 | len:8

- ``ts_ns``：相对会话基准的**整数纳秒**。52 位够 52 天；超出时由会话层重置
  基准（见 ``buffer.FrameBuffer``），不在这里静默回绕。
- ``id``：29 位装得下扩展帧 ID（``0x1FFFFFFF``）。标准帧只有 11 位，
  「是不是扩展帧」由 ``flags`` 单独记，不会出现「标准帧 ID 被当成扩展帧」。
- ``flags``：bit0 扩展 / bit1 远程 / bit2 FD / bit3 BRS / bit4 错误帧 /
  bit5 TX / bit6 载荷截断。
- ``channel``：16 位下标，含义由段表头统一给出（绝大多数会话只有一个通道，
  这段开销是刻意让给编码紧凑度的）。
"""

from __future__ import annotations

import gc
import hashlib
import mmap
import os
import struct
from typing import Iterator, List, Optional, Sequence, Tuple

import can

__all__ = [
    "BUCKET_NS",
    "CHUNK_MAX_NS",
    "CHUNK_MAX_FRAMES",
    "CHUNK_MAX_BYTES",
    "RING_MIN_NS",
    "PRESSURE_DEFAULT",
    "PRESSURE_MIN",
    "PRESSURE_MAX",
    "COMPACT_MAX_DATA",
    "FRAME_HEADER_SIZE",
    "CHUNK_HEADER_SIZE",
    "CHUNK_FLAG_NONE",
    "CHUNK_FLAG_SPARSE",
    "ChunkFile",
    "FrameBucket",
    "encode",
    "decode",
    "walk",
    "pack_chunk",
    "write_chunk",
    "open_chunk_file",
    "verify_chunk",
]

# ---------------------------------------------------------------------------
# 时间轴常量（纳秒）
# ---------------------------------------------------------------------------
#: 时间轴槽位宽度。也是「清屏纪元」的合并粒度：同一秒内的多次清空算一次。
BUCKET_NS = 1_000_000_000

#: 活段最长存活时间。超过就封口落盘。
#: 必须 < 52 秒：时间戳存的是「相对段基准的 52 位皮秒」，段活得太久会溢出。
CHUNK_MAX_NS = 30 * 1_000_000_000
#: 活段在内存里攒的帧数上限（高帧率下先被帧数顶满）。
CHUNK_MAX_FRAMES = 200_000
#: 活段在内存里占用的编码字节上限。慢速总线上活段可能挂满一分钟但只有几百帧，
#: 也用这个上限封顶，保证内存占用是**常数**而不是随流量增长。
CHUNK_MAX_BYTES = 8 * 1024 * 1024

#: 磁盘预算里永远留在内存的最近窗口。
RING_MIN_NS = 10_000_000_000

#: 默认驻留份额：物理内存的 50%，上限再夹在 [25%, 75%] 内，给 Python 和其它库
#: 留足余量——「绝不 OOM」比「多留一秒历史」重要。
PRESSURE_DEFAULT = 0.5
PRESSURE_MIN = 0.25
PRESSURE_MAX = 0.75

#: 压缩编码里单帧数据的最大长度。经典帧 8 字节全存；FD 帧超过 8 字节时只存前
#: 8 字节并打 FLAG_TRUNC——判断一条 FD 报文「是不是这个信号」十有八九就看前几个
#: 字节，用 8 字节换 8 倍容量是刻意的取舍。
COMPACT_MAX_DATA = 8

FLAG_EXT = 1 << 0
FLAG_RTR = 1 << 1
FLAG_FD = 1 << 2
FLAG_BRS = 1 << 3
FLAG_ERR = 1 << 4
FLAG_TX = 1 << 5
FLAG_TRUNC = 1 << 6

_TS_BITS = 52
_TS_MASK = (1 << _TS_BITS) - 1
#: 时间戳量化：存「相对基准的皮秒」。选皮秒而不是纳秒，是因为 ``_stamp()``
#: 用 +1 µs 把同刻帧推开——在分辨率只有 15.6 ms 的系统上可能连续加几次，
#: 用纳秒量化会把它们重新压成同一个值，历史顺序又退化了。
#: 52 位皮秒能装 52e12 ps ≈ 52 秒，所以**每个段都自带基准**，
#: 段最长只有 ``CHUNK_MAX_NS`` = 30 s（见 :meth:`ChunkFile.base_ts`）。
_TS_PER_SEC = 1_000_000_000_000

#: 定长头：ts_ns / channel / flags / id / length。
FRAME_HEADER = struct.Struct(">Q H B I B")
FRAME_HEADER_SIZE = FRAME_HEADER.size  # 16

_MAGIC = b"CTCH"
_VERSION = 1
#: magic(4) + version(1) + flags(1) + channel_count(2) + data_bytes(8) + digest(8) + 预留
_CHUNK_HEADER = struct.Struct(">4s B B H Q 8s 2s")
CHUNK_HEADER_SIZE = _CHUNK_HEADER.size  # 28
#: 段元信息：start_ts / end_ts / 帧数 / 通道数（随后是变长的通道名表）。
#: 每个段自带基准 ``base_ts``：段内时间戳是相对它的 52 位皮秒偏移，
#: 段最长 30 s < 52 s，所以永远不会溢出，也就不用去动会话级的基准。
_CHUNK_META = struct.Struct(">ddQId")
CHUNK_FLAG_NONE = 0
CHUNK_FLAG_SPARSE = 1 << 0


# ---------------------------------------------------------------------------
# 单帧编码 / 解码
# ---------------------------------------------------------------------------
def encode(msg: can.Message, base_ts: float, channel_slot: int = 0, max_data: int = COMPACT_MAX_DATA) -> bytes:
    """把一帧压成紧凑字节：16 字节头 + 至多 ``max_data`` 字节数据。

    ``base_ts`` 是会话基准时刻，``ts_ns`` 存的是相对它的整数皮秒偏移，
    所以同一会话里所有帧都能按 ``ts_ns`` 直接比较、排序。
    """
    ts_ns = int(round((float(msg.timestamp or base_ts) - base_ts) * _TS_PER_SEC))
    if ts_ns < 0:
        ts_ns = 0
    elif ts_ns > _TS_MASK:
        # 超过 52 天：夹到上限而不是回绕。回绕会让「最老的帧」排到「最新的帧」
        # 后面，比时间戳偏大严重得多；会话层会在此之前重置基准。
        ts_ns = _TS_MASK

    data = bytes(msg.data or b"")
    flags = 0
    if msg.is_extended_id:
        flags |= FLAG_EXT
    if msg.is_remote_frame:
        flags |= FLAG_RTR
    if msg.is_fd:
        flags |= FLAG_FD
    if msg.bitrate_switch:
        flags |= FLAG_BRS
    if msg.is_error_frame:
        flags |= FLAG_ERR
    if not msg.is_rx:
        flags |= FLAG_TX
    if max_data and len(data) > max_data:
        data = data[:max_data]
        flags |= FLAG_TRUNC

    return FRAME_HEADER.pack(
        ts_ns, channel_slot & 0xFFFF, flags, int(msg.arbitration_id) & 0x1FFFFFFF, len(data)
    ) + data


def decode(buf, offset: int, base_ts: float, channels: Sequence[str] = ()) -> Tuple[Optional[can.Message], int]:
    """从 ``buf`` 的 ``offset`` 处解一帧，返回 ``(message, 下一帧偏移)``。"""
    if offset + FRAME_HEADER_SIZE > len(buf):
        return None, len(buf)
    ts_ns, slot, flags, can_id, length = FRAME_HEADER.unpack_from(buf, offset)
    start = offset + FRAME_HEADER_SIZE
    end = start + length
    data = bytes(buf[start:end])
    msg = can.Message(
        arbitration_id=can_id,
        data=data,
        is_extended_id=bool(flags & FLAG_EXT),
        is_fd=bool(flags & FLAG_FD),
        bitrate_switch=bool(flags & FLAG_BRS),
        is_remote_frame=bool(flags & FLAG_RTR),
        is_error_frame=bool(flags & FLAG_ERR),
        is_rx=not (flags & FLAG_TX),
        timestamp=base_ts + ts_ns / _TS_PER_SEC,
        check=False,
    )
    if slot < len(channels):
        msg.channel = channels[slot]
    return msg, end


def walk(buf, base_ts: float, channels: Sequence[str] = (), offset: int = 0) -> Iterator[can.Message]:
    """顺序解出一段缓冲区里的全部帧。"""
    size = len(buf)
    while offset + FRAME_HEADER_SIZE <= size:
        msg, offset = decode(buf, offset, base_ts, channels)
        if msg is None:
            return
        yield msg


# ---------------------------------------------------------------------------
# 段文件
# ---------------------------------------------------------------------------
def pack_chunk(
    flags: int,
    channels: Sequence[str],
    data: bytes,
    start_ts: float,
    end_ts: float,
    count: int,
    base_ts: Optional[float] = None,
) -> bytes:
    """给一段紧凑字节加上表头与摘要，变成自描述的 blob。

    表头里带 ``data_bytes`` / ``base_ts`` / ``start_ts`` / ``end_ts`` / ``count``，
    所以一个段文件**脱离会话也能读回来**；摘要（blake2b-64）用来发现磁盘上
    被截断或改坏的段。
    """
    digest = hashlib.blake2b(data, digest_size=8).digest() if data else b"\x00" * 8
    head = _CHUNK_HEADER.pack(_MAGIC, _VERSION, flags & 0xFF, len(channels), len(data), digest, b"\x00\x00")
    names = b"".join(struct.pack(">H", len(raw := name.encode())) + raw for name in channels)
    meta = _CHUNK_META.pack(start_ts, end_ts, count, len(channels), float(base_ts if base_ts is not None else start_ts))
    return head + meta + names + data


class ChunkFile:
    """一个已落盘的段。

    ``mm`` 非空表示它正被只读映射着：从映射里解出来的帧**先读值再归还映射**
    （``decode`` 会把 ``data`` 拷成 ``bytes``，字段都已在堆上），所以只要帧
    列表还在用，就不能关映射——这正是 ``pin`` / ``unpin`` 的用途。
    """

    __slots__ = (
        "path", "flags", "start_ts", "end_ts", "base_ts", "count", "channels",
        "data_offset", "data_bytes", "mm", "_pinned",
    )

    def __init__(
        self,
        path: str,
        flags: int,
        start_ts: float,
        end_ts: float,
        count: int,
        channels: List[str],
        data_offset: int,
        data_bytes: int,
        base_ts: float,
    ) -> None:
        self.path = path
        self.flags = flags
        self.start_ts = start_ts
        self.end_ts = end_ts
        self.base_ts = base_ts
        self.count = count
        self.channels = channels
        self.data_offset = data_offset
        self.data_bytes = data_bytes
        self.mm: Optional[mmap.mmap] = None
        self._pinned = 0

    # ---- 映射 -------------------------------------------------------
    def map(self):
        """只读映射数据区，返回 ``(buffer, offset)``。

        之所以返回偏移而不是切好片的 memoryview：切片的``memoryview`` 会引用
        底层映射，导致后面 ``mm.close()`` 抛 ``BufferError``；把偏移交给
        :func:`walk` 用 ``unpack_from`` 读，帧字段解码时就拷到了堆上，
        用完随时可以关映射。
        """
        if self.mm is None:
            self.mm = _open_mmap(self.path)
        return self.mm, self.data_offset

    def unmap(self) -> None:
        mm, self.mm = self.mm, None
        if mm is not None:
            _close_mmap(mm)

    # ---- 生命周期 ---------------------------------------------------
    def pin(self) -> None:
        self._pinned += 1

    def unpin(self) -> None:
        if self._pinned > 0:
            self._pinned -= 1
        if self._pinned == 0:
            self.unmap()

    def release(self) -> None:
        """归还映射并把文件从硬盘上删掉。"""
        self.unmap()
        _remove(self.path)

    @property
    def present(self) -> bool:
        return os.path.isfile(self.path)

    @property
    def size_bytes(self) -> int:
        return self.data_bytes + CHUNK_HEADER_SIZE

    def info(self) -> dict:
        return {
            "start_ts": self.start_ts,
            "end_ts": self.end_ts,
            "frames": self.count,
            "bytes": self.size_bytes,
            "warm": self.mm is not None,
            "path": self.path,
        }


def write_chunk(directory: str, name: str, blob: bytes) -> str:
    """原子写一个段文件（先写临时文件再改名）：掉电最多得到「没有这段」。"""
    os.makedirs(directory, exist_ok=True)
    final = os.path.join(directory, name)
    tmp = final + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(blob)
    os.replace(tmp, final)
    return final


def open_chunk_file(path: str) -> ChunkFile:
    """只读段表头（不建映射），之后按需 ``map()``。"""
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        head = fh.read(CHUNK_HEADER_SIZE)
        if len(head) < CHUNK_HEADER_SIZE:
            raise ValueError("段文件太短")
        magic, version, flags, nch, data_bytes, _digest, _pad = _CHUNK_HEADER.unpack(head)
        if magic != _MAGIC:
            raise ValueError(f"段文件魔数不匹配：{path}")
        if version != _VERSION:
            raise ValueError(f"段文件版本 {version} 不认识：{path}")
        start_ts, end_ts, count, _nch2, base_ts = _CHUNK_META.unpack(fh.read(_CHUNK_META.size))
        channels: List[str] = []
        for _ in range(nch):
            length = struct.unpack(">H", fh.read(2))[0]
            channels.append(fh.read(length).decode("utf-8", errors="replace"))
        data_offset = fh.tell()
    if size < data_offset + data_bytes:
        raise ValueError(f"段文件被截断：{path}")
    return ChunkFile(path, flags, start_ts, end_ts, count, channels, data_offset, data_bytes, base_ts)


def verify_chunk(chunk: ChunkFile) -> bool:
    """校验段数据摘要（要把整段读一遍，只在排查坏文件时调用）。"""
    with open(chunk.path, "rb") as fh:
        head = fh.read(CHUNK_HEADER_SIZE)
        digest = _CHUNK_HEADER.unpack(head)[5]
        fh.seek(chunk.data_offset)
        hasher = hashlib.blake2b(digest_size=8)
        remain = chunk.data_bytes
        while remain > 0:
            block = fh.read(min(1 << 20, remain))
            if not block:
                return False
            hasher.update(block)
            remain -= len(block)
    return hasher.digest() == digest


# ---------------------------------------------------------------------------
# 活段
# ---------------------------------------------------------------------------
class FrameBucket:
    """活段：内存里正在追加的紧凑字节。

    只在 ``BusSession`` 的锁内追加与读取，自身不加锁。``part`` 是时间轴槽位号。
    """

    __slots__ = ("epoch", "part", "start_ts", "last_ts", "count", "channels", "_buf")

    def __init__(self, epoch: int, part: int, start_ts: float) -> None:
        self.epoch = epoch
        self.part = part
        self.start_ts = start_ts
        self.last_ts = start_ts
        self.count = 0
        self.channels: List[str] = []
        self._buf = bytearray()

    @property
    def buf(self) -> bytearray:
        return self._buf

    @property
    def bytes_(self) -> int:
        return len(self._buf)

    def channel_slot(self, channel: Optional[str]) -> int:
        name = "" if channel is None else str(channel)
        try:
            return self.channels.index(name)
        except ValueError:
            if len(self.channels) >= 0xFFFF:
                return 0
            self.channels.append(name)
            return len(self.channels) - 1

    def append(self, raw: bytes, ts: float) -> None:
        self._buf += raw
        self.count += 1
        if ts > self.last_ts:
            self.last_ts = ts

    def frozen(self) -> bytes:
        return bytes(self._buf)


# ---------------------------------------------------------------------------
# mmap 辅助
# ---------------------------------------------------------------------------
_GC_BUDGET = 0


def _open_mmap(path: str) -> mmap.mmap:
    with open(path, "rb") as fh:
        return mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)


def _close_mmap(mm: mmap.mmap) -> None:
    """关映射。

    Windows 上还有 memoryview 引用着这块映射时关会抛 ``BufferError``。
    走到这里说明调用方已经先放掉了帧列表，理论上不该抛；真抛了就 ``gc`` 一次
    兜底——宁可多扫一遍也不要泄漏句柄，句柄泄漏会让段文件删不掉。
    """
    global _GC_BUDGET
    try:
        mm.close()
        return
    except (BufferError, ValueError):
        pass
    _GC_BUDGET += 1
    gc.collect()
    try:
        mm.close()
    except (BufferError, ValueError):
        pass


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass
