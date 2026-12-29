"""总线会话：一个会话 = 一条打开的 CAN 通道 + 一个 RX 线程 + 一组统计。

关键设计：

- **RX 线程独占 recv()**。python-can 的 ``recv`` 是阻塞调用，绝不能放进 FastAPI 的
  事件循环；所有帧先进缓冲，再由 WS/HTTP 侧按需消费。
- **过滤器双保险**。硬件过滤器交给驱动（省 CPU），同时保留软件过滤，保证
  「设了过滤就一定生效」，不受各后端能力差异影响。分类过滤（只要扩展帧 /
  只要正常帧）是第二个维度，在收帧入口按帧类别整类拦掉。
- **断言用序号而不是时间戳**。发送方记录当时的帧序号，``expect`` 只认之后的帧，
  避免把缓冲里的旧报文误判成响应。
- **帧不丢**。帧进 :class:`~cantest.buffer.FrameBuffer`：最近 ``spill_window_s``
  秒留在内存热区，其余按段落盘（mmap 按需换入），超预算时按时间粒度逐级折叠。
  ``buffer_size`` 只决定「history 默认返回最近多少条」和收帧热窗口的长度。
"""

from __future__ import annotations

import copy
import math
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from itertools import islice
from typing import Any, Callable, Deque, Dict, List, Optional, Sequence, Tuple

import can

from . import store
from .backends import open_bus
from .buffer import FrameBuffer
from .clock import now as clock_now
from .cyclic import CyclicManager, CyclicTask
from .errors import (
    BadRequest,
    BusOffError,
    OperationTimeout,
    SendFailed,
    UnsupportedFeature,
)
from .frame import FrameMatcher, frame_bits
from .models import (
    BusConfig,
    BusInfo,
    BufferInfo,
    BusStats,
    CyclicRequest,
    FilterSpec,
    FrameFilter,
    FrameSpec,
    RecordInfo,
    RecordRequest,
    ReplayRequest,
)
from .recorder import Recorder, ReplayJob

__all__ = ["BusSession", "FrameWaiter"]

# python-can 4.6 把 bus-off 状态从 ``BusState.OFF`` 改名为 ``BusState.ERROR``，
# 这里做一次兼容映射，避免锁死在某个小版本上。
_OFF_STATE = getattr(can.BusState, "OFF", None) or getattr(can.BusState, "ERROR", None)

_STATE_MAP = {
    can.BusState.ACTIVE: "active",
    can.BusState.PASSIVE: "error-passive",
}
if _OFF_STATE is not None:
    _STATE_MAP[_OFF_STATE] = "bus-off"


class FrameWaiter:
    """一次性等待器：喂进来的帧满足条件就置位事件。"""

    def __init__(self, matcher: FrameMatcher, needed: int, preset: Optional[List[can.Message]] = None):
        self.matcher = matcher
        self.needed = needed
        self.collected: List[can.Message] = list(preset or [])
        self.event = threading.Event()
        if len(self.collected) >= needed:
            self.event.set()

    def feed(self, msg: can.Message) -> None:
        if len(self.collected) >= self.needed:
            return
        if self.matcher.matches(msg):
            self.collected.append(msg)
            if len(self.collected) >= self.needed:
                self.event.set()


def _is_overrun_error(exc: Exception) -> bool:
    """判断异常是否为驱动接收队列/控制器溢出（如 PCAN QOVERRUN/OVERRUN）。"""
    text = str(exc).lower()
    return "too late" in text or "overrun" in text


@dataclass
class _Stats:
    tx_frames: int = 0
    rx_frames: int = 0
    tx_bytes: int = 0
    rx_bytes: int = 0
    error_frames: int = 0
    bus_off_count: int = 0
    tx_errors: int = 0
    rx_errors: int = 0
    rx_overruns: int = 0
    last_error: Optional[str] = None
    tx_ts: Deque[float] = field(default_factory=deque)
    rx_ts: Deque[float] = field(default_factory=deque)
    load_win: Deque[Tuple[float, int]] = field(default_factory=deque)

    def prune(self, cutoff: float) -> None:
        for dq in (self.tx_ts, self.rx_ts):
            while dq and dq[0] < cutoff:
                dq.popleft()
        while self.load_win and self.load_win[0][0] < cutoff:
            self.load_win.popleft()


class BusSession:
    """一条已打开的总线通道。"""

    def __init__(
        self,
        session_id: str,
        config: BusConfig,
        on_frame: Optional[Callable[[can.Message], None]] = None,
        on_frames: Optional[Callable[[Sequence[can.Message]], None]] = None,
    ) -> None:
        self.id = session_id
        self.config = config
        self.opened_at = time.time()

        self._bus, self.meta = open_bus(config)
        self.interface: str = self.meta["interface"]
        self.channel: str = str(self.meta.get("channel"))

        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._waiters: List[FrameWaiter] = []
        # 帧缓冲：RX 与 TX 共用一条时间轴（见 buffer.FrameBuffer）。
        # 放进缓冲的帧**不再受** buffer_size 限制——那个参数只决定
        # 「history 默认返回最近多少条」和收帧热窗口的长度。
        self._buffer = FrameBuffer(
            session_id,
            dir_root=config.spill_dir,
            pressure=config.spill_pressure,
            min_window_s=config.spill_window_s,
        )
        # 收帧环形区：(序号, 帧)。receive / expect 是测试断言的热路径，
        # 只认这一圈，绝不为了断言读硬盘；更老的帧照样在缓冲里，查 history 拿。
        self._recv_window = max(1000, int(config.buffer_size))
        self._recv_ring: Deque[Tuple[int, can.Message]] = deque(maxlen=self._recv_window)
        self._recv_first_seq = 1  # _recv_ring[0] 的序号
        self._seq = 0
        self._recv_cursor = 0
        self._stats = _Stats()
        self._filters: List[FilterSpec] = list(config.filters)
        self._frame_filter: FrameFilter = config.frame_filter.model_copy()
        self._dropped_by_filter = 0
        self._stored = 0
        self._hw_filters_active = False
        self._last_state: Optional[can.BusState] = None
        self._last_poll = 0.0
        # 驱动时间戳与系统墙钟的偏移，首帧标定（见 _normalize_ts）
        self._ts_offset: Optional[float] = None
        # 本会话已发出的最大时间戳。见 _stamp()：保证收发两侧的时间戳严格递增，
        # 否则同一时刻的多帧在 history() 里顺序随机。
        self._last_stamp = 0.0

        self._stop = threading.Event()
        self._on_frame_cb = on_frame
        self._on_frames_cb = on_frames
        self._overrun_error_active = False
        self._last_overrun_at = 0.0
        self._rx_batch_max = 64
        self._recorder = Recorder()
        self._cyclic = CyclicManager(self._cyclic_send)
        self._replay: Dict[str, ReplayJob] = {}

        # 打开时就生效：ID 过滤器（下发硬件 + 软件兜底）、分类过滤（软件）
        self._apply_filters(self._filters)

        # PCAN 在 Initialize() 后立刻开始收帧，初始化和设过滤期间可能已积压；
        # 启动 RX 线程前先复位清队列。
        if self.interface == "pcan":
            reset_fn = getattr(self._bus, "reset", None)
            if callable(reset_fn):
                try:
                    reset_fn()
                except Exception:  # noqa: BLE001 - 清队列失败不阻止打开
                    pass

        self._rx_thread = threading.Thread(
            target=self._rx_loop, name=f"cantest-rx-{session_id}", daemon=True
        )
        self._rx_thread.start()

        self._maint_thread = threading.Thread(
            target=self._maint_loop, name=f"cantest-maint-{session_id}", daemon=True
        )
        self._maint_thread.start()

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    @property
    def closed(self) -> bool:
        return self._stop.is_set()

    def close(self) -> None:
        if self._stop.is_set():
            return
        self._stop.set()
        self._cyclic.stop_all()
        for job in list(self._replay.values()):
            job.stop()
        self._replay.clear()
        self._recorder.stop()
        try:
            self._bus.shutdown()
        except Exception:  # noqa: BLE001 - 关闭阶段不再抛错
            pass
        self._rx_thread.join(timeout=2.0)
        self._maint_thread.join(timeout=2.0)
        # 段文件是本会话的临时产物：关闭即删，不占硬盘
        self._buffer.close()

    # ------------------------------------------------------------------
    # RX
    # ------------------------------------------------------------------
    def _rx_loop(self) -> None:
        consecutive_errors = 0
        consecutive_overruns = 0
        while not self._stop.is_set():
            try:
                msg = self._bus.recv(timeout=0.2)
            except Exception as exc:  # noqa: BLE001
                if self._stop.is_set():
                    break
                if _is_overrun_error(exc):
                    consecutive_overruns += 1
                    consecutive_errors = 0
                    with self._lock:
                        self._stats.rx_errors += 1
                        self._stats.rx_overruns += 1
                        self._stats.last_error = str(exc)
                        self._overrun_error_active = True
                        self._last_overrun_at = clock_now()
                    if consecutive_overruns >= 5:
                        reset_fn = getattr(self._bus, "reset", None)
                        if callable(reset_fn):
                            try:
                                reset_fn()
                            except Exception:  # noqa: BLE001
                                pass
                        consecutive_overruns = 0
                    continue
                consecutive_errors += 1
                consecutive_overruns = 0
                with self._lock:
                    self._stats.rx_errors += 1
                    self._stats.last_error = str(exc)
                if consecutive_errors >= 50:
                    break
                time.sleep(0.01)
                continue

            if msg is None:
                consecutive_errors = 0
                continue

            batch: List[can.Message] = [msg]
            pending_exc: Optional[Exception] = None
            for _ in range(self._rx_batch_max - 1):
                if self._stop.is_set():
                    break
                try:
                    nxt = self._bus.recv(timeout=0.0)
                except Exception as exc:  # noqa: BLE001
                    pending_exc = exc
                    break
                if nxt is None:
                    break
                batch.append(nxt)

            consecutive_errors = 0
            consecutive_overruns = 0
            self._on_frames(batch)

            if pending_exc is not None and not self._stop.is_set():
                if _is_overrun_error(pending_exc):
                    consecutive_overruns += 1
                    with self._lock:
                        self._stats.rx_errors += 1
                        self._stats.rx_overruns += 1
                        self._stats.last_error = str(pending_exc)
                        self._overrun_error_active = True
                        self._last_overrun_at = clock_now()
                    if consecutive_overruns >= 5:
                        reset_fn = getattr(self._bus, "reset", None)
                        if callable(reset_fn):
                            try:
                                reset_fn()
                            except Exception:  # noqa: BLE001
                                pass
                        consecutive_overruns = 0
                    continue
                consecutive_errors += 1
                with self._lock:
                    self._stats.rx_errors += 1
                    self._stats.last_error = str(pending_exc)
                if consecutive_errors >= 50:
                    break
                time.sleep(0.01)

    def _maint_loop(self) -> None:
        """后台维护线程：每秒轮询总线状态、落盘待封口段、修剪统计窗口。"""
        while not self._stop.wait(1.0):
            self._poll_state()
            self._housekeep()
            cutoff = clock_now() - 1.0
            with self._lock:
                self._stats.prune(cutoff)

    def _housekeep(self) -> None:
        """维护：封口超时的活段、落盘待封口段、按预算折叠。"""
        try:
            self._buffer.trim()
        except Exception:  # noqa: BLE001 - 维护失败不能拖垮收帧
            pass

    def _on_frame(self, msg: can.Message) -> None:
        self._on_frames([msg])

    def _on_frames(self, msgs: Sequence[can.Message]) -> None:
        if not msgs:
            return
        accepted: List[can.Message] = []
        dropped = 0
        for msg in msgs:
            if not self._pass_filters(msg) or not self._pass_frame_filter(msg):
                dropped += 1
                continue
            # 进到这里的帧必然是收来的，显式打标。
            # 不能指望后端自己设：PCAN 会设，但 virtual 后端是把发送方的 Message
            # 对象直接广播出去，is_rx 还是 False，于是「统计说收到了、载荷说是我发的」。
            msg.is_rx = True
            accepted.append(msg)

        if dropped and not accepted:
            with self._lock:
                self._dropped_by_filter += dropped
            return
        if not accepted:
            return

        now = clock_now()
        with self._lock:
            if dropped:
                self._dropped_by_filter += dropped
            for msg in accepted:
                # 归一化必须在锁内：它内部的 _stamp 读改写 _last_stamp，与 transmit()
                # 共用同一个计数器，锁外调用会让两边的递增保证同时失效。
                self._normalize_ts(msg, now)
                self._seq += 1
                self._ingest(msg, rx=True)
                if msg.is_error_frame:
                    self._stats.error_frames += 1
                    self._stats.last_error = self._describe_error(msg)
                else:
                    self._stats.rx_frames += 1
                    self._stats.rx_bytes += len(msg.data or b"")
                    self._stats.rx_ts.append(now)
                self._stats.load_win.append((now, frame_bits(msg)))
                for waiter in self._waiters:
                    waiter.feed(msg)
            if self._overrun_error_active and now - self._last_overrun_at >= 3.0:
                self._stats.last_error = None
                self._overrun_error_active = False
            self._condition.notify_all()

        if self._recorder.active:
            for msg in accepted:
                self._recorder.write(msg)
        if self._on_frames_cb is not None:
            try:
                self._on_frames_cb(accepted)
            except Exception:  # noqa: BLE001 - 回调失败不能影响 RX
                pass
        elif self._on_frame_cb is not None:
            for msg in accepted:
                try:
                    self._on_frame_cb(msg)
                except Exception:  # noqa: BLE001 - 回调失败不能影响 RX
                    pass

    # 驱动时间戳与墙钟偏差超过这个值就重新标定（驱动复位、系统改时间）
    _TS_RESYNC_S = 5.0

    def _stamp(self, ts: float) -> float:
        """把时间戳推进到严格大于上一帧的值，返回最终写入的时间戳。

        为什么必须有这一步：``history()`` 把 RX 和 TX 合并后按 timestamp 排序，
        排序的前提是「到达顺序 == 时间戳顺序」。一旦两帧拿到**完全相同**的时间戳，
        稳定排序只会保留列表拼接顺序，而拼接是 RX 在前、TX 在后——于是后发的 RX
        帧反而排到了先发的 TX 帧前面，"先发后收"被读成"先收后发"。

        什么时候会撞到同一个值：
        - Python 3.10 及更早在 Windows 上，``time.time()`` 只有 15.625 ms 粒度；
        - 驱动侧时间戳本身是整毫秒（部分 USB-CAN 分析仪如此）；
        - 回放时按文件里的原始时间戳快速连发。

        所以在锁内做一次 clamp：不相等就照原值，相等或倒退就抬到上一帧 + 1 µs。
        1 µs 远小于 CAN 的最小帧间隔（1 Mbps 下一帧最少约 47 µs），既不会
        伪造出物理上不可能的间隔，又能把顺序固定下来。这一微调只影响
        「同一时刻的多帧」这个退化场景，正常时序下时间戳原样保留。
        """
        if ts <= self._last_stamp:
            ts = self._last_stamp + 1e-6
        self._last_stamp = ts
        return ts

    def _normalize_ts(self, msg: can.Message, now: float) -> None:
        """把驱动给的接收时间戳统一到系统墙钟。

        为什么必须做：PCAN 这类驱动给的是**开机相对时间**（实测 7667 s），
        而发送帧用的是墙钟（1.79e9），两个时钟域混一起就会出连锁问题——
        ``history()`` 合并收发后排序全乱、``frames?since=`` 过滤把接收帧全丢掉、
        录制回放算出来的帧间隔毫无意义。

        这里按首帧标定一个恒定偏移：既保留驱动侧亚毫秒的相对精度（时间差仍来自硬件），
        又让绝对时刻能和墙钟对齐。偏移失配超过 5 秒视为标定失效，重新标定。
        """
        raw = getattr(msg, "timestamp", None)
        if not raw or raw <= 0 or not math.isfinite(raw):
            msg.timestamp = self._stamp(now)
            return
        if self._ts_offset is None or abs(raw + self._ts_offset - now) > self._TS_RESYNC_S:
            self._ts_offset = now - raw
        msg.timestamp = self._stamp(raw + self._ts_offset)

    @staticmethod
    def _describe_error(msg: can.Message) -> str:
        text = msg.data.decode("ascii", errors="replace") if msg.data else ""
        return text.strip() or "error frame"

    def _ingest(self, msg: can.Message, rx: bool) -> None:
        """把一帧放进缓冲与收帧热窗口（调用方必须已在锁内）。

        RX 与 TX 走同一条路径，所以 ``history()`` 天然是「收发合并、按时间排序」
        的——两边的时间戳都由 :meth:`_stamp` 在锁内保证严格递增。
        """
        self._buffer.add(msg)
        self._stored += 1
        if rx:
            # 环形区满了以后 deque 自己丢最老的，_recv_first_seq 随之前进：
            # 游标落后于环形区时，receive 会从最早的一条重新开始给。
            self._recv_first_seq = max(
                self._recv_first_seq, self._seq - self._recv_window + 1
            )
            self._recv_ring.append((self._seq, msg))

    def _poll_state(self) -> None:
        now = clock_now()
        if now - self._last_poll < 1.0:
            return
        self._last_poll = now
        try:
            state = self._bus.state
        except Exception:  # noqa: BLE001 - 部分后端不支持读状态
            return

        if _OFF_STATE is not None and state == _OFF_STATE and self._last_state != _OFF_STATE:
            with self._lock:
                self._stats.bus_off_count += 1
                self._stats.last_error = "bus-off"
            if self.config.auto_recover:
                self.reset(silent=True)
        self._last_state = state

    # ------------------------------------------------------------------
    # 过滤
    # ------------------------------------------------------------------
    def _pass_filters(self, msg: can.Message) -> bool:
        # 错误帧始终放行，否则总线诊断信息会被 ID 过滤器吃掉。
        # 「要不要错误帧」是分类过滤的事（_pass_frame_filter），两个维度分开。
        if msg.is_error_frame:
            return True
        if not self._filters:
            return True
        for spec in self._filters:
            if spec.is_extended_id is not None and msg.is_extended_id != spec.is_extended_id:
                continue
            if (msg.arbitration_id & spec.id_mask) == (spec.can_id & spec.id_mask):
                return True
        return False

    def _pass_frame_filter(self, msg: can.Message) -> bool:
        spec = self._frame_filter
        if spec.is_extended_id is None and spec.is_error_frame is None:
            return True
        return spec.allows_flags(bool(msg.is_extended_id), bool(msg.is_error_frame))

    @property
    def frame_filter(self) -> FrameFilter:
        with self._lock:
            return self._frame_filter.model_copy()

    def set_frame_filter(self, spec: FrameFilter) -> FrameFilter:
        """设置分类过滤：滤掉扩展帧 / 标准帧 / 错误帧。

        只对**新到达**的帧生效（和 ID 过滤器一致），缓冲里已有的帧不动。

        为什么不下发到硬件：

        - 错误帧。PCAN 的硬件过滤器对错误帧是**一律允许**的（PCANBasic 在
          经典模式下没有独立的 alert 位，proto 里 ``CAN_FILTER_ERROR_FRAMES``
          只在 FD 模式生效），所以「滤掉错误帧」只能在收帧入口做。
        - 扩展/标准。socketCAN 的 ``can_filter`` 有 CAN_EFF_MASK/CAN_SFF_MASK，
          但「只看扩展帧」要表达的其实是「放过全部标准帧」——等于把硬件过滤
          退化成通配，省下的 CPU 又还回去了。ID 过滤器本就会把标准帧挡掉大部分，
          真正漏网的标准帧交给软件过滤成本可以忽略。

        结论：两类过滤都在软件层做，并在 ``/capabilities`` 里如实标注
        ``hw_frame_filter=false``，不让调用方以为有硬件帮忙。
        """
        spec = FrameFilter.model_validate(spec)
        with self._lock:
            self._frame_filter = spec
        return spec

    def _apply_filters(self, filters: List[FilterSpec]) -> bool:
        """设置过滤器：先尽力下发给硬件，再作为软件过滤兜底。"""
        self._filters = list(filters)
        try:
            if filters:
                self._bus.set_filters([f.to_socketcan() for f in filters])
            else:
                self._bus.set_filters(None)
            self._hw_filters_active = True
        except (NotImplementedError, can.CanError, ValueError, TypeError, AttributeError):
            self._hw_filters_active = False
        return self._hw_filters_active

    def set_filters(self, filters: List[FilterSpec]) -> bool:
        with self._lock:
            return self._apply_filters(filters)

    def get_filters(self) -> List[FilterSpec]:
        with self._lock:
            return list(self._filters)

    # ------------------------------------------------------------------
    # 发送
    # ------------------------------------------------------------------
    def send(self, spec: FrameSpec) -> can.Message:
        msg = spec.to_message()
        self.transmit(msg)
        return msg

    def transmit(self, msg: can.Message) -> None:
        """把构造好的 ``can.Message`` 发上总线，并记账。

        周期发送、回放都走这里，否则统计、历史、录制、WS 三处会出现口径不一致：
        比如回放直接调底层总线时，``tx_frames`` 不会增长，测试平台对上账就会发现
        「回放发了 2 帧但统计说 0 帧」。

        时间戳也在这里统一成**实际发出时刻**。回放的消息带着录制文件里的旧时间戳，
        如果原样放行，``GET /frames?since=`` 就查不到刚回放的帧——明明发了却看不见，
        是典型的「看起来对、其实错」。回放自己的帧间隔另有来源（读文件时的原始时间戳），
        不受这里影响。
        """
        try:
            self._bus.send(msg, timeout=0.2)
        except can.CanError as exc:
            with self._lock:
                self._stats.tx_errors += 1
                self._stats.last_error = str(exc)
            raise SendFailed(f"发送失败（ID {msg.arbitration_id:#x}）：{exc}") from exc

        now = clock_now()
        with self._lock:
            # 时间戳在锁内定值：_stamp 依赖 _last_stamp，收发两个线程都会调它，
            # 在锁外算会和 RX 线程抢同一个计数器，反而破坏单调性。
            now = self._stamp(now)
            msg.timestamp = now
            self._stats.tx_frames += 1
            self._stats.tx_bytes += len(msg.data or b"")
            self._stats.tx_ts.append(now)
            self._stats.load_win.append((now, frame_bits(msg)))
            # 存副本：记账记的是「我发出去的样子」。某些后端（virtual）会把这个
            # Message 对象直接广播出去，接收侧打 is_rx 标记时会改到同一个对象，
            # 于是历史里的 TX 帧变成「收到」的，收发记录串味。
            self._ingest(copy.copy(msg), rx=False)

        if self._recorder.active:
            self._recorder.write(msg)
        # 推送给 WS，让上位机能同时看到 TX / RX 两个方向
        if self._on_frame_cb is not None:
            try:
                self._on_frame_cb(msg)
            except Exception:  # noqa: BLE001
                pass

    def _cyclic_send(self, spec: FrameSpec) -> None:
        self.send(spec)

    def send_many(self, frames: List[FrameSpec], interval_ms: float = 0.0) -> int:
        sent = 0
        for idx, spec in enumerate(frames):
            if idx and interval_ms > 0:
                time.sleep(interval_ms / 1000.0)
            self.send(spec)
            sent += 1
        return sent

    # ------------------------------------------------------------------
    # 接收 / 等待 / 事务
    # ------------------------------------------------------------------
    def receive(
        self,
        count: int = 1,
        timeout_s: float = 1.0,
        matcher: Optional[FrameMatcher] = None,
    ) -> List[can.Message]:
        """消费式读取：只返回游标之后的新帧（仅 RX 方向）。"""
        # 超时用 perf_counter 而不是墙钟：墙钟会被系统改时间影响，且 3.10/Windows 上
        # 粒度只有 15.6 ms——设 10 ms 超时实际会等 15.6 ms 以上。
        deadline = time.perf_counter() + timeout_s
        out: List[can.Message] = []
        with self._condition:
            while len(out) < count:
                for seq, msg in self._pending_from_cursor():
                    if matcher is not None and not matcher.matches(msg):
                        continue
                    out.append(msg)
                    self._recv_cursor = seq
                    if len(out) >= count:
                        break
                if len(out) >= count:
                    break
                remain = deadline - time.perf_counter()
                if remain <= 0:
                    break
                self._condition.wait(min(remain, 0.05))
            # 即使没凑满也把游标推到最新，避免下次重复返回同一批帧
            if self._recv_ring:
                self._recv_cursor = max(self._recv_cursor, self._recv_ring[-1][0])
        return out

    def _pending_from_cursor(self) -> List[Tuple[int, can.Message]]:
        """取出游标之后的帧。

        收帧环形区是定长 deque，``_recv_first_seq`` 是它第一条的序号（= 绝对序号，
        每条 +1）。游标落后于环形区（会话刚开、或很久没调 receive）时，从这里
        最早的一条开始给，而不是把整圈都跳过——那会让「刚打开就 receive」
        一帧也读不到。
        """
        if not self._recv_ring:
            return []
        start = max(0, self._recv_cursor + 1 - self._recv_first_seq)
        if start >= len(self._recv_ring):
            return []
        return list(islice(self._recv_ring, start, None))

    def _recent_rx(self, limit: int) -> List[Tuple[int, can.Message]]:
        """收帧环形区里按序号升序的最后 ``limit`` 条。"""
        if not self._recv_ring:
            return []
        start = max(0, len(self._recv_ring) - limit)
        return list(islice(self._recv_ring, start, None))

    def expect(
        self,
        matcher: FrameMatcher,
        timeout_s: float = 1.0,
        count: int = 1,
        since_seq: Optional[int] = None,
        include_buffer: bool = False,
    ) -> List[can.Message]:
        """等待满足条件的帧，不消费游标。

        ``since_seq`` 为空且 ``include_buffer`` 为 False 时，只认调用之后到达的帧。
        """
        with self._lock:
            if include_buffer or since_seq is not None:
                cutoff = since_seq if since_seq is not None else 0
                # 这里只需要热窗口：expect 的 include_buffer 语义一直是
                # 「在缓冲区里找」，而缓冲区至少覆盖最近 buffer_size 条。
                window = self._recent_rx(max(self.config.buffer_size, 1))
                preset = [m for seq, m in window if seq > cutoff and matcher.matches(m)]
            else:
                preset = []
            preset = preset[:count]
            remaining = count - len(preset)
            if remaining <= 0:
                return preset
            waiter = FrameWaiter(matcher, remaining, preset)
            self._waiters.append(waiter)

        try:
            if timeout_s <= 0:
                waiter.event.wait(0)
            else:
                waiter.event.wait(timeout_s)
        finally:
            with self._lock:
                if waiter in self._waiters:
                    self._waiters.remove(waiter)

        return waiter.collected

    def current_seq(self) -> int:
        with self._lock:
            return self._seq

    def transact(
        self,
        spec: FrameSpec,
        matcher: FrameMatcher,
        timeout_s: float = 1.0,
        count: int = 1,
        repeat: int = 1,
    ) -> Tuple[List[can.Message], List[float]]:
        """发送一帧并在超时内等响应，返回 (响应帧, 每次往返毫秒)。"""
        responses: List[can.Message] = []
        latencies: List[float] = []
        for _ in range(max(1, repeat)):
            seq_before = self.current_seq()
            t0 = time.perf_counter()
            self.send(spec)
            frames = self.expect(matcher, timeout_s, count, since_seq=seq_before)
            if len(frames) < count:
                raise OperationTimeout(
                    f"等待响应超时（{timeout_s * 1000:.0f} ms），已收到 {len(frames)}/{count} 帧",
                    detail={"can_id": spec.id, "received": len(frames), "expected": count},
                )
            latencies.append((time.perf_counter() - t0) * 1000.0)
            responses.extend(frames)
        return responses, latencies

    # ------------------------------------------------------------------
    # 历史 / 状态
    # ------------------------------------------------------------------
    #: 一次分页查询最多解码这么多帧。设成 50 万：按 24 字节/帧算约 12 MB 的
    #: 瞬时解码量，够覆盖「一页 2000 条但命中的帧很稀疏」的极端筛选；
    #: 再大的稀疏筛选会分多页继续，不会把一次 HTTP 请求拖死。
    _HISTORY_SCAN_CAP = 500_000

    def history(
        self,
        limit: int = 200,
        matcher: Optional[FrameMatcher] = None,
        since: Optional[float] = None,
    ) -> List[can.Message]:
        """按时间顺序返回最近的帧（RX + TX 合并）。

        数据来自 :class:`~cantest.buffer.FrameBuffer`：内存热区 + mmap 冷段，
        所以「缓冲区」不再是定长的——只要硬盘装得下，从打开会话起的所有帧
        都能查回来（超出预算的部分按时间粒度折叠，见 ``buffer.FrameBuffer``）。

        返回的帧已经在解码时把所有字段拷到堆上，段映射用完即归还，
        调用方拿到的列表不会因为段被换出而失效。
        """
        messages, _has_more = self.history_page(limit=limit, matcher=matcher, since=since)
        return messages

    def history_page(
        self,
        limit: int = 1000,
        matcher: Optional[FrameMatcher] = None,
        since: Optional[float] = None,
        before: Optional[float] = None,
    ) -> Tuple[List[can.Message], bool]:
        """分页查历史：返回**最新的** ``limit`` 条满足条件的帧（升序）+ 是否还有更老的。

        ``before`` 是排他上界（只取 ``timestamp < before``），``since`` 是包含下界。
        从最新往老扫（``snapshot(newest_first=True)``），拿到 ``limit+1`` 条就停，
        因此：
        - 不带 ``before`` 时就是「最后 limit 条」，和 ``history()`` 同义；
        - 前端把上一页最老帧的时间戳传给 ``before``，就能一页页往更早翻；
        - 每页只解码它真正需要的那几段，翻到很老的数据不会把新段重新解码一遍
          （段自带 ``start_ts`` / ``end_ts``，整段落在 ``before`` 之后就直接跳过）。

        时间戳在会话内严格递增（``_stamp()`` 保证），所以用最早帧的时间戳当游标
        不会漏帧、也不会重复。
        """
        items, pool = self._buffer.snapshot(newest_first=True)
        collected: List[can.Message] = []  # 新 → 旧
        scanned = 0
        cap_hit = False
        try:
            for item in items:
                if len(collected) > limit:
                    break
                kind = item[0]
                if kind == "span":
                    continue
                # 整项时间边界：完全在 before 之后 / since 之前就跳过，不解码
                if kind == "chunk":
                    chunk: store.ChunkFile = item[1]
                    start_ts, end_ts = chunk.start_ts, chunk.end_ts
                elif kind in ("raw", "frames"):
                    start_ts, end_ts = item[-2], item[-1]
                else:  # pragma: no cover - 目前只有以上几种
                    continue
                if before is not None and start_ts >= before:
                    continue
                if since is not None and end_ts < since:
                    continue

                need = limit + 1 - len(collected)
                if need <= 0:
                    break
                # 一项里帧按时间升序；用定长 deque 留**最新的** need 条命中
                tail: Deque[can.Message] = deque(maxlen=need)
                if kind == "raw":
                    _k, raw, channels, base, _end = item
                    iterator = store.walk(raw, base, channels)
                elif kind == "chunk":
                    buf, offset = chunk.map()
                    iterator = store.walk(buf, chunk.base_ts, chunk.channels, offset)
                else:
                    iterator = iter(item[1])
                for msg in iterator:
                    stamp = msg.timestamp or 0.0
                    if before is not None and stamp >= before:
                        continue
                    if since is not None and stamp < since:
                        continue
                    scanned += 1
                    if scanned > self._HISTORY_SCAN_CAP:
                        cap_hit = True
                        break
                    if matcher is None or matcher.matches(msg):
                        tail.append(msg)
                if tail:
                    collected.extend(reversed(tail))
                if cap_hit:
                    break
        finally:
            self._buffer.release(pool)

        has_more = len(collected) > limit or cap_hit
        picked = collected[:limit]  # 仍是最新 → 旧
        picked.reverse()  # 按时间升序输出
        return picked, has_more

    def state(self) -> str:
        try:
            return _STATE_MAP.get(self._bus.state, str(self._bus.state))
        except Exception:  # noqa: BLE001
            return "unknown"

    def snapshot_stats(self) -> BusStats:
        now = clock_now()
        cutoff = now - 1.0
        with self._lock:
            self._stats.prune(cutoff)
            bits = sum(b for _t, b in self._stats.load_win)
            bitrate = self.config.bitrate or 1
            return BusStats(
                tx_frames=self._stats.tx_frames,
                rx_frames=self._stats.rx_frames,
                tx_bytes=self._stats.tx_bytes,
                rx_bytes=self._stats.rx_bytes,
                error_frames=self._stats.error_frames,
                bus_off_count=self._stats.bus_off_count,
                tx_errors=self._stats.tx_errors,
                rx_errors=self._stats.rx_errors,
                rx_overruns=self._stats.rx_overruns,
                tx_rate_fps=round(float(len(self._stats.tx_ts)), 2),
                rx_rate_fps=round(float(len(self._stats.rx_ts)), 2),
                bus_load=round(min(1.0, bits / bitrate), 4),
                last_error=self._stats.last_error,
            )

    def info(self) -> BusInfo:
        return BusInfo(
            id=self.id,
            interface=self.interface,
            channel=self.channel,
            state=self.state(),
            opened_at=self.opened_at,
            uptime_s=round(clock_now() - self.opened_at, 3),
            config=self.config,
            timing=self.meta.get("timing") or {},
            data_timing=self.meta.get("data_timing"),
            filters=self.get_filters(),
            frame_filter=self.frame_filter,
            stats=self.snapshot_stats(),
            buffer=self.buffer_info(),
            hw_filters_active=self._hw_filters_active,
        )

    # ------------------------------------------------------------------
    # 维护
    # ------------------------------------------------------------------
    def reset(self, silent: bool = False) -> bool:
        """从 Bus-Off / Error-Passive 恢复。"""
        # 注意 VirtualBus 这类后端根本没有 ``reset`` 属性（连 NotImplementedError
        # 都不抛），所以先判能力再看异常，否则会被兜底成 503。
        reset_fn = getattr(self._bus, "reset", None)
        if not callable(reset_fn):
            if silent:
                return False
            raise UnsupportedFeature(f"后端 {self.interface} 不支持总线复位")
        try:
            reset_fn()
            self._last_state = can.BusState.ACTIVE
            with self._lock:
                self._stats.last_error = None
                self._overrun_error_active = False
            return True
        except NotImplementedError as exc:
            # 虚拟总线等后端没有复位能力，明确回 501，不要伪装成内部错误
            if silent:
                return False
            raise UnsupportedFeature(f"后端 {self.interface} 不支持总线复位") from exc
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._stats.last_error = str(exc)
            if silent:
                return False
            raise BusOffError(f"总线复位失败：{exc}") from exc

    def flush(self) -> int:
        """清空缓冲，返回清掉的帧数。

        这是「用户主动清屏」：缓冲重来、时间轴进新纪元，落盘的段文件一并删除
        （清屏就该真的腾出空间）。收帧游标推到最新，避免下次 receive 读到旧帧。
        """
        with self._lock:
            dropped, _chunks = self._buffer.clear()
            self._recv_ring.clear()
            self._recv_first_seq = self._seq + 1
            self._recv_cursor = self._seq
        return dropped

    def buffer_info(self) -> BufferInfo:
        """缓冲状态：存了多少、换出多少、折叠掉多少。"""
        try:
            data = self._buffer.stats().model_dump()
        except Exception:  # noqa: BLE001 - 诊断接口不能让 /buses 500
            data = {}
        return BufferInfo(**{k: v for k, v in data.items() if k in BufferInfo.model_fields})

    @property
    def dropped_by_filter(self) -> int:
        """被 ID 过滤器或分类过滤器挡掉、没进缓冲的帧数（调试用）。"""
        with self._lock:
            return self._dropped_by_filter

    # ------------------------------------------------------------------
    # 录制 / 回放
    # ------------------------------------------------------------------
    def start_record(self, req: RecordRequest) -> RecordInfo:
        return self._recorder.start(req.format, req.path, req.append, self.id)

    def stop_record(self) -> RecordInfo:
        return self._recorder.stop()

    def record_info(self) -> RecordInfo:
        return self._recorder.info()

    def start_replay(self, req: ReplayRequest) -> ReplayJob:
        # 用 transmit 而不是裸总线：回放的帧同样要计入 tx_frames、写历史、
        # 被录制器抓到、推给 WS，否则平台对账时两边数字对不上。
        job = ReplayJob(self.transmit, req, name=f"replay-{len(self._replay) + 1}")
        with self._lock:
            self._replay[job.id] = job
        job.start()
        return job

    def stop_replay(self, job_id: Optional[str] = None) -> int:
        with self._lock:
            jobs = (
                [self._replay[job_id]]
                if job_id and job_id in self._replay
                else list(self._replay.values())
            )
        for job in jobs:
            job.stop()
        return len(jobs)

    def replay_jobs(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [job.info() for job in self._replay.values()]

    # ------------------------------------------------------------------
    # 周期发送
    # ------------------------------------------------------------------
    def start_cyclic(self, req: CyclicRequest) -> CyclicTask:
        return self._cyclic.start(req)

    def stop_cyclic(self, task_id: Optional[str] = None) -> int:
        if task_id is None:
            return self._cyclic.stop_all()
        return 1 if self._cyclic.stop(task_id) else 0

    def cyclic_tasks(self) -> List[CyclicTask]:
        return self._cyclic.list()

    def cyclic_task(self, task_id: str) -> Optional[CyclicTask]:
        return self._cyclic.get(task_id)
