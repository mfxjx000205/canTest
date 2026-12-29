"""虚拟总线端到端：收发、断言、过滤、统计、周期发送、录制回放。

这些用例不碰硬件，是回归测试的主力。真实硬件的用例见 ``test_hw_pcan.py``。
"""

from __future__ import annotations

import json
import time

import can
import pytest

from cantest.errors import BusNotFound, OperationTimeout, UnsupportedFeature
from cantest.frame import FrameMatcher, message_to_dict
from cantest.models import (
    BusConfig,
    CyclicRequest,
    FilterSpec,
    FrameSpec,
    RecordRequest,
    ReplayRequest,
)
from cantest.recorder import iter_frames


class TestSendReceive:
    def test_send_returns_message(self, bus) -> None:
        msg = bus.send(FrameSpec(id=0x181, data="1122334455667788"))

        assert msg.arbitration_id == 0x181
        assert bytes(msg.data) == bytes([0x11, 0x22, 0x33, 0x44, 0x55, 0x66, 0x77, 0x88])
        assert msg.is_rx is False, "发送的帧不该被标成接收"
        assert msg.timestamp > 0

    def test_send_rejects_unsupported_by_frame_spec(self) -> None:
        # 9 字节经典帧在模型层就被拦住，不会走到总线上
        with pytest.raises(Exception):
            FrameSpec(id=0x181, data="00" * 9)

    def test_virtual_bus_echoes_own_frame(self, bus) -> None:
        bus.send(FrameSpec(id=0x181, data="0102"))
        frames = bus.receive(count=1, timeout_s=1.0)

        assert len(frames) == 1
        assert frames[0].arbitration_id == 0x181
        assert bytes(frames[0].data) == b"\x01\x02"

    def test_received_frames_are_marked_as_rx(self, bus) -> None:
        """收到的帧必须标 is_rx=True。

        virtual 后端是把发送方的 Message 对象广播出去，如果只在 _on_frame 里
        依赖后端设好的 is_rx，读出来会全是 False——统计说收到了、载荷说是自己发的。
        """
        bus.send(FrameSpec(id=0x181, data="0102"))
        frames = bus.receive(count=1, timeout_s=1.0)
        assert frames[0].is_rx is True

    def test_tx_log_stores_snapshot_not_same_object(self, bus) -> None:
        """发送记账必须存快照，不能存调用方手里那一个对象。

        某些后端（virtual）把这个 Message 直接广播出去，接收侧打 is_rx 标记时
        会改到同一个对象，于是「我发的帧」在记录里变成「我收的帧」。
        这里直接模拟那种污染，验证记账不受影响。

        记账现在统一进 ``FrameBuffer``（收发同一条时间轴），所以从
        ``history()`` 里取那条 TX 帧来验。
        """
        sent = bus.send(FrameSpec(id=0x181, data="0102"))
        recorded = [m for m in bus.history(limit=10) if not m.is_rx][-1]

        assert recorded is not sent, "记账不该直接引用调用方的对象"
        sent.is_rx = True  # 模拟被接收侧标成「收到」
        assert recorded.is_rx is False, "发送记录被接收侧的打标污染了"

    def test_receive_is_consuming(self, bus) -> None:
        bus.send(FrameSpec(id=0x181, data="01"))
        assert len(bus.receive(count=1, timeout_s=1.0)) == 1
        # 同一帧不会被第二次读到
        assert bus.receive(count=1, timeout_s=0.2) == []

    def test_receive_respects_matcher(self, bus) -> None:
        bus.send(FrameSpec(id=0x181, data="01"))
        bus.send(FrameSpec(id=0x281, data="02"))

        frames = bus.receive(count=1, timeout_s=1.0, matcher=FrameMatcher(can_id=0x281))
        assert [f.arbitration_id for f in frames] == [0x281]

    def test_receive_timeout_returns_empty(self, bus) -> None:
        t0 = time.perf_counter()
        assert bus.receive(count=1, timeout_s=0.2) == []
        assert time.perf_counter() - t0 >= 0.15

    def test_batch_send(self, bus) -> None:
        frames = [FrameSpec(id=0x100 + i, data=f"0{i}") for i in range(5)]
        assert bus.send_many(frames, interval_ms=1) == 5
        assert bus.snapshot_stats().tx_frames == 5

    def test_extended_id_roundtrip(self, bus) -> None:
        bus.send(FrameSpec(id=0x18FF50E5, data="AABB", is_extended_id=True))
        frames = bus.receive(count=1, timeout_s=1.0)

        assert frames[0].arbitration_id == 0x18FF50E5
        assert frames[0].is_extended_id is True


class TestExpect:
    def test_expect_sees_new_frame(self, bus) -> None:
        bus.send(FrameSpec(id=0x181, data="1122"))
        frames = bus.expect(FrameMatcher(can_id=0x181), timeout_s=1.0)

        assert len(frames) == 1
        assert bytes(frames[0].data) == b"\x11\x22"

    def test_expect_does_not_consume_receive_cursor(self, bus) -> None:
        bus.send(FrameSpec(id=0x181, data="01"))
        assert len(bus.expect(FrameMatcher(can_id=0x181), timeout_s=1.0)) == 1
        # 游标没被推进，receive 还能读到同一帧
        assert len(bus.receive(count=1, timeout_s=0.5)) == 1

    def test_expect_times_out(self, bus) -> None:
        t0 = time.perf_counter()
        assert bus.expect(FrameMatcher(can_id=0x7FF), timeout_s=0.2) == []
        assert time.perf_counter() - t0 >= 0.15

    def test_expect_count_collects_multiple(self, bus) -> None:
        for _ in range(3):
            bus.send(FrameSpec(id=0x181, data="01"))

        frames = bus.expect(FrameMatcher(can_id=0x181), timeout_s=1.0, count=3)
        assert len(frames) == 3

    def test_expect_include_buffer_reads_history(self, bus) -> None:
        bus.send(FrameSpec(id=0x181, data="01"))
        # 先等它落进缓冲
        assert bus.expect(FrameMatcher(can_id=0x181), timeout_s=1.0)

        # 不消费游标，直接从历史里翻出来
        frames = bus.expect(
            FrameMatcher(can_id=0x181), timeout_s=0.3, include_buffer=True
        )
        assert len(frames) == 1

    def test_expect_without_buffer_ignores_history(self, bus) -> None:
        bus.send(FrameSpec(id=0x181, data="01"))
        assert bus.expect(FrameMatcher(can_id=0x181), timeout_s=1.0)

        # include_buffer=False 只认调用之后到达的帧
        assert bus.expect(FrameMatcher(can_id=0x181), timeout_s=0.2) == []


class TestTransact:
    def test_transact_returns_latency(self, bus) -> None:
        responses, latencies = bus.transact(
            FrameSpec(id=0x100, data="0102"),
            FrameMatcher(can_id=0x100),
            timeout_s=1.0,
        )

        assert len(responses) == 1
        assert len(latencies) == 1
        assert 0 < latencies[0] < 1000

    def test_transact_repeat(self, bus) -> None:
        responses, latencies = bus.transact(
            FrameSpec(id=0x100, data="01"),
            FrameMatcher(can_id=0x100),
            timeout_s=1.0,
            repeat=3,
        )
        assert len(responses) == 3
        assert len(latencies) == 3

    def test_transact_timeout_raises(self, bus) -> None:
        with pytest.raises(OperationTimeout) as info:
            bus.transact(
                FrameSpec(id=0x100, data="01"),
                FrameMatcher(can_id=0x7FF),
                timeout_s=0.2,
            )
        assert info.value.status == 408
        assert info.value.detail["expected"] == 1

    def test_transact_ignores_stale_frames(self, bus) -> None:
        """缓冲里已有的同 ID 帧不能被当成这次请求的响应。"""
        bus.send(FrameSpec(id=0x100, data="01"))
        assert bus.expect(FrameMatcher(can_id=0x100), timeout_s=1.0)

        # 之后不再有响应，expect 必须以序号为界判定超时
        with pytest.raises(OperationTimeout):
            bus.transact(
                FrameSpec(id=0x100, data="02"),
                FrameMatcher(can_id=0x7FF),
                timeout_s=0.2,
            )


class TestFilters:
    def test_id_mask_filter_drops_others(self, bus) -> None:
        hw_ok = bus.set_filters([FilterSpec(can_id=0x100, id_mask=0x700)])
        assert isinstance(hw_ok, bool)
        assert len(bus.get_filters()) == 1

        bus.send(FrameSpec(id=0x123, data="01"))
        bus.send(FrameSpec(id=0x281, data="02"))

        frames = bus.receive(count=5, timeout_s=0.5)
        assert [f.arbitration_id for f in frames] == [0x123]

    def test_clear_filters(self, bus) -> None:
        bus.set_filters([FilterSpec(can_id=0x100, id_mask=0x700)])
        bus.set_filters([])

        bus.send(FrameSpec(id=0x281, data="02"))
        assert len(bus.receive(count=1, timeout_s=1.0)) == 1

    def test_extended_filter_does_not_match_standard(self, bus) -> None:
        bus.set_filters([FilterSpec(can_id=0x100, id_mask=0x700, is_extended_id=True)])

        bus.send(FrameSpec(id=0x123, data="01", is_extended_id=False))
        assert bus.receive(count=1, timeout_s=0.3) == []


class TestStatsAndInfo:
    def test_stats_after_one_frame(self, bus) -> None:
        bus.send(FrameSpec(id=0x181, data="11223344"))
        bus.receive(count=1, timeout_s=1.0)

        stats = bus.snapshot_stats()
        assert stats.tx_frames == 1
        assert stats.tx_bytes == 4
        assert stats.rx_frames >= 1
        assert stats.bus_load > 0
        assert stats.tx_rate_fps >= 1

    def test_info_structure(self, bus) -> None:
        info = bus.info()

        assert info.id == bus.id
        assert info.interface == "virtual"
        assert info.channel
        assert info.state in ("active", "error-passive", "bus-off", "unknown")
        assert info.timing["source"] == "virtual"
        assert info.uptime_s >= 0

    def test_history_merges_tx_and_rx(self, bus) -> None:
        bus.send(FrameSpec(id=0x181, data="01"))
        bus.receive(count=1, timeout_s=1.0)

        history = bus.history(limit=10)
        # 一帧 TX（发送记录）+ 一帧 RX（虚拟总线回环）
        assert len(history) == 2
        assert all(m.arbitration_id == 0x181 for m in history)

    def test_history_matcher(self, bus) -> None:
        bus.send(FrameSpec(id=0x181, data="01"))
        bus.send(FrameSpec(id=0x281, data="02"))
        bus.receive(count=5, timeout_s=0.5)

        history = bus.history(limit=10, matcher=FrameMatcher(can_id=0x281))
        assert history and all(m.arbitration_id == 0x281 for m in history)

    def test_flush_clears_buffers(self, bus) -> None:
        bus.send(FrameSpec(id=0x181, data="01"))
        bus.receive(count=1, timeout_s=1.0)

        assert bus.flush() >= 1
        assert bus.history(limit=10) == []

    def test_reset_unsupported_raises(self, bus) -> None:
        # VirtualBus 连 reset 方法都没有，必须明确报「不支持」，而不是伪造成
        # 复位成功——测试平台会误以为 bus-off 已恢复。
        with pytest.raises(UnsupportedFeature):
            bus.reset()
        assert bus.reset(silent=True) is False

    def test_capabilities(self, manager, bus) -> None:
        caps = manager.capabilities(bus.id)
        assert caps["fd"] is True
        assert caps["hw_filter"] is False


class TestCyclic:
    def test_finite_cyclic_sends_all_cycles(self, bus, wait_until) -> None:
        task = bus.start_cyclic(
            CyclicRequest(
                frames=[FrameSpec(id=0x181, data="01")],
                period_ms=20,
                count=3,
                name="smoke",
            )
        )
        assert wait_until(lambda: not task.running, timeout=3.0)

        info = task.info()
        assert info.sent_cycles == 3
        assert info.sent_frames == 3
        assert info.running is False
        assert info.last_error is None

    def test_cyclic_multi_frame_sequence(self, bus, wait_until) -> None:
        task = bus.start_cyclic(
            CyclicRequest(
                frames=[FrameSpec(id=0x181, data="01"), FrameSpec(id=0x182, data="02")],
                period_ms=20,
                count=2,
            )
        )
        assert wait_until(lambda: not task.running, timeout=3.0)
        assert task.info().sent_frames == 4

    def test_stop_cyclic_manually(self, bus) -> None:
        task = bus.start_cyclic(
            CyclicRequest(frames=[FrameSpec(id=0x181, data="01")], period_ms=10)
        )
        assert len(bus.cyclic_tasks()) == 1
        assert bus.stop_cyclic(task.id) == 1
        assert task.running is False

    def test_stop_all_cyclic(self, bus) -> None:
        bus.start_cyclic(CyclicRequest(frames=[FrameSpec(id=0x181)], period_ms=10))
        bus.start_cyclic(CyclicRequest(frames=[FrameSpec(id=0x182)], period_ms=10))
        assert bus.stop_cyclic(None) == 2

    def test_stop_unknown_task(self, bus) -> None:
        assert bus.stop_cyclic("nope") == 0


class TestRecordReplay:
    def test_record_jsonl(self, bus, tmp_path) -> None:
        target = tmp_path / "rec.jsonl"
        info = bus.start_record(RecordRequest(format="jsonl", path=str(target)))
        assert info.active is True

        for i in range(3):
            bus.send(FrameSpec(id=0x180 + i, data="0102"))
        bus.receive(count=5, timeout_s=0.5)
        stopped = bus.stop_record()

        assert stopped.active is False
        frames = list(iter_frames(str(target)))
        assert len(frames) >= 3
        assert frames[0].arbitration_id == 0x180

    def test_record_csv_has_header(self, bus, tmp_path) -> None:
        target = tmp_path / "rec.csv"
        bus.start_record(RecordRequest(format="csv", path=str(target)))
        bus.send(FrameSpec(id=0x181, data="0102"))
        bus.stop_record()

        text = target.read_text(encoding="utf-8")
        assert "timestamp" in text.splitlines()[0]
        assert len(text.splitlines()) >= 2

    def test_double_record_rejected(self, bus, tmp_path) -> None:
        bus.start_record(RecordRequest(path=str(tmp_path / "a.jsonl")))
        with pytest.raises(Exception):
            bus.start_record(RecordRequest(path=str(tmp_path / "b.jsonl")))
        bus.stop_record()

    def test_replay_sends_frames(self, bus, tmp_path, wait_until) -> None:
        source = tmp_path / "source.jsonl"
        bus.start_record(RecordRequest(path=str(source)))
        for i in range(2):
            bus.send(FrameSpec(id=0x190 + i, data="01"))
        bus.stop_record()

        before = bus.snapshot_stats().tx_frames
        job = bus.start_replay(
            ReplayRequest(path=str(source), gap_ms=5, count=1)
        )
        assert wait_until(lambda: not job.running, timeout=3.0)
        assert job.sent >= 2
        assert bus.snapshot_stats().tx_frames >= before + job.sent

    def test_replay_missing_file_records_error(self, bus, tmp_path, wait_until) -> None:
        job = bus.start_replay(ReplayRequest(path=str(tmp_path / "nope.jsonl")))
        assert wait_until(lambda: job.error is not None, timeout=2.0)
        assert "不存在" in job.error

    def test_replayed_frames_carry_send_time(self, bus, tmp_path, wait_until) -> None:
        """回放出去的帧，时间戳必须是「刚刚发出」，不能沿用文件里的旧时间戳。

        否则回放刚结束就 `GET /frames?since=<now-5s>` 会一帧都查不到——
        统计说发了 N 帧、历史里看不见，平台侧无法对账。
        """
        source = tmp_path / "old.jsonl"
        # 手写一份「1 小时前录制」的文件，时间戳差距足够大，不会靠毫秒级巧合蒙过
        old = time.time() - 3600
        frames = [
            can.Message(arbitration_id=0x1A0 + i, data=b"\x02", is_extended_id=False, timestamp=old + i * 0.01)
            for i in range(2)
        ]
        source.write_text(
            "\n".join(json.dumps(message_to_dict(m)) for m in frames) + "\n", encoding="utf-8"
        )

        bus.flush()
        before = time.time()
        job = bus.start_replay(ReplayRequest(path=str(source), gap_ms=0, count=1))
        assert wait_until(lambda: not job.running, timeout=3.0)
        assert job.sent == 2

        replayed = [m for m in bus.history(limit=50) if 0x1A0 <= m.arbitration_id <= 0x1A1]
        assert len(replayed) >= 2, "回放的帧应当能在历史里查到"
        assert all(m.timestamp >= before - 0.001 for m in replayed), (
            f"回放帧带着旧时间戳：{[round(m.timestamp - before, 3) for m in replayed]}"
        )


class TestTimestamps:
    """时间基线：驱动时间戳必须归一，否则跨时钟域比较全是错的。"""

    def test_rx_timestamp_mapped_to_wall_clock(self, bus) -> None:
        # PCAN 这类驱动给的是开机相对时间（实测 7667 s），不是 epoch
        msg = can.Message(
            arbitration_id=0x181, data=b"\x01", is_extended_id=False, timestamp=7667.5
        )
        bus._on_frame(msg)
        assert abs(msg.timestamp - time.time()) < 2.0

    def test_offset_recalibrated_on_driver_clock_jump(self, bus) -> None:
        first = can.Message(
            arbitration_id=0x181, data=b"\x01", is_extended_id=False, timestamp=1000.0
        )
        bus._on_frame(first)
        # 驱动重启 / 系统改时间导致驱动时钟跳 1 小时，旧偏移会偏 3600 秒
        jumped = can.Message(
            arbitration_id=0x181, data=b"\x02", is_extended_id=False, timestamp=4600.0
        )
        bus._on_frame(jumped)
        assert abs(jumped.timestamp - time.time()) < 2.0

    def test_history_order_follows_arrival_across_clock_sources(self, bus) -> None:
        # 发送帧走墙钟；这里再注入一帧「驱动时间戳」形态的接收帧（7667 这类小值）。
        # 不归一的话它会被排到 1.79e9 前面——合并结果看着有时间、其实顺序是错的，
        # 「先发后收」会被读成「先收后发」。所以断言的是**到达顺序**，不是有序性。
        bus.send(FrameSpec(id=0x181, data="01"))
        bus.receive(count=1, timeout_s=1.0)
        bus._on_frame(
            can.Message(arbitration_id=0x182, data=b"\x01", is_extended_id=False, timestamp=7667.0)
        )
        history = bus.history(limit=10)
        assert len(history) >= 3
        assert history[-1].arbitration_id == 0x182, "最后到达的帧必须排在最后"
        stamps = [m.timestamp for m in history]
        assert stamps == sorted(stamps)

    def test_tx_timestamp_is_send_time(self, bus) -> None:
        msg = bus.send(FrameSpec(id=0x181, data="01"))
        assert abs(msg.timestamp - time.time()) < 1.0

    def test_rapid_frames_get_distinct_timestamps(self, bus) -> None:
        """背靠背连发时每帧都要有独立时间戳，不能塌进同一个时钟刻度。

        这是 ``time.time()`` 粒度的直接后果：Windows + Python 3.10 上它只有
        15.625 ms，连发 50 帧会全部拿到同一个值，于是 ``history()`` 的顺序
        只能靠列表拼接顺序猜。用 perf_counter 打时间戳才能分开。
        """
        for i in range(50):
            bus.send(FrameSpec(id=0x100 + (i % 4), data="01"))
        stamps = [m.timestamp for m in bus.history(limit=200)]
        assert len(stamps) == 50
        assert len(set(stamps)) == 50, f"出现了重复时间戳，精度不足：{len(set(stamps))}/50"
        assert all(b > a for a, b in zip(stamps, stamps[1:])), "时间戳必须严格递增"

    def test_identical_driver_timestamps_keep_arrival_order(self, bus) -> None:
        """驱动给的时间戳完全相同时，仍按到达顺序排列。

        部分 USB-CAN 分析仪只给整毫秒时间戳，一次突发里多帧同值很常见。
        只按时间戳排序时顺序会退化成拼接顺序（RX 在前 TX 在后），
        "先发后收"会被读成"先收后发"。

        **必须混合收发**才试得出来：纯 RX 注入时列表天然有序，稳定排序失效
        也看不出来。这里先发一帧（进 _tx_log），再注入同值的收帧。

        注意 virtual 后端会把发出的帧回环成 RX，所以 0x1FF 在历史里出现两次
        （一次 TX 一次 RX），断言只能锚"首帧"和"末帧"，不能断言帧数。
        """
        bus.send(FrameSpec(id=0x1FF, data="01"))
        bus.receive(count=1, timeout_s=1.0)  # 等回环帧落地，避免时序抖动
        for i in range(20):
            bus._on_frame(
                can.Message(
                    arbitration_id=0x200 + i, data=b"\x01",
                    is_extended_id=False, timestamp=100.0,
                )
            )
        history = bus.history(limit=100)
        ids = [m.arbitration_id for m in history]

        # 先发的帧必须在最前：不 clamp 时它会被排到注入帧之后。
        assert ids[0] == 0x1FF, f"先发的帧被排到了后面：{[hex(i) for i in ids[:4]]}"
        # 最后到达的注入帧必须在最后：不 clamp 时 TX 帧会落到末尾。
        assert ids[-1] == 0x213, f"最后到达的帧没排在最后：{hex(ids[-1])}"
        assert ids[-20:] == [0x200 + i for i in range(20)], "注入帧相对顺序错了"
        stamps = [m.timestamp for m in history]
        assert len(set(stamps)) == len(stamps), "同刻帧没有被区分开，排序没有依据"

    def test_backwards_driver_timestamp_does_not_break_ordering(self, bus) -> None:
        """驱动时钟回退（对时/重启）不能让历史顺序倒退。"""
        for ts in (500.0, 400.0, 600.0, 100.0):
            bus._on_frame(
                can.Message(
                    arbitration_id=0x301, data=b"\x01",
                    is_extended_id=False, timestamp=ts,
                )
            )
        stamps = [m.timestamp for m in bus.history(limit=10)]
        assert all(b > a for a, b in zip(stamps, stamps[1:])), "时间戳回退破坏了顺序"

    def test_coarse_clock_still_orders_frames(self, bus, monkeypatch) -> None:
        """即使时钟退化成 15.6 ms 粒度，顺序也必须正确。

        这是 ``_stamp`` 的**正面用例**：把 ``clock.now`` 强制换成返回粗糙刻度
        （模拟 Python 3.10/Windows 的 ``time.time()``，或整毫秒的驱动时间戳），
        此时多帧必然拿到同一个值，只有 clamp 能把它们排开。

        没有这条用例，前面那些"同刻帧"测试只是在验证时钟够细——环境一换
        （比如 CI 跑在 3.10/Windows 上）就测不到 clamp 了。
        """
        from cantest import bus as bus_module

        # 每 3 次调用才前进一格，模拟粗时钟：连发若干帧会拿到相同值
        state = {"n": 0, "v": 1000.0}

        def coarse_now() -> float:
            state["n"] += 1
            if state["n"] % 3 == 0:
                state["v"] += 0.015625  # 15.625 ms，正是 3.10/Windows 的粒度
            return state["v"]

        monkeypatch.setattr(bus_module, "clock_now", coarse_now)

        for i in range(12):
            bus.send(FrameSpec(id=0x400 + i, data="01"))

        # RX 线程是异步的，等回环帧落地再取历史，避免读到半截。
        deadline = time.time() + 2.0
        while time.time() < deadline and bus.snapshot_stats().rx_frames < 12:
            time.sleep(0.01)

        history = bus.history(limit=100)
        ids = [m.arbitration_id for m in history]
        expected = [0x400 + i for i in range(12)] * 2
        assert ids == expected, (
            f"粗时钟下顺序错乱：\n  实际 {[hex(i) for i in ids]}\n  期望 {[hex(i) for i in expected]}"
        )
        stamps = [m.timestamp for m in history]
        assert len(set(stamps)) == len(stamps), "粗时钟下的同刻帧没有被区分开"


class TestLifecycle:
    def test_close_removes_session(self, manager, bus) -> None:
        bus_id = bus.id
        manager.close(bus_id)
        with pytest.raises(BusNotFound):
            manager.get(bus_id)

    def test_virtual_allows_same_channel_twice(self, manager, channel) -> None:
        first = manager.open(BusConfig(interface="virtual", channel=channel))
        second = manager.open(BusConfig(interface="virtual", channel=channel))
        assert first.id != second.id
        # 两条虚拟总线共享通道，能互相收到对方发的帧
        first.send(FrameSpec(id=0x181, data="01"))
        frames = second.receive(count=1, timeout_s=1.0)
        assert frames and frames[0].arbitration_id == 0x181

    def test_close_all(self, manager) -> None:
        manager.open(BusConfig(interface="virtual", channel="a"))
        manager.open(BusConfig(interface="virtual", channel="b"))
        assert manager.close_all() == 2
        assert manager.list() == []


class TestOverrunAndAsyncSpool:
    def test_overrun_errors_do_not_kill_rx_thread_and_auto_recover(self, monkeypatch) -> None:
        """模拟 PCAN QOVERRUN/OVERRUN 连续报错超过 60 次后恢复正常帧。"""
        import can
        from cantest import bus as bus_module

        class _FakeOverrunBus:
            def __init__(self) -> None:
                self.calls = 0
                self.resets = 0
                self.state = can.BusState.ACTIVE

            def recv(self, timeout=None):
                self.calls += 1
                if self.calls <= 60:
                    msg = (
                        "Receive queue was read too late"
                        if self.calls % 2 == 1
                        else "CAN controller was read too late"
                    )
                    raise can.CanOperationError(msg)
                if self.calls == 61:
                    return can.Message(
                        arbitration_id=0x123, data=b"\xAA\xBB", is_rx=True, check=False
                    )
                time.sleep(0.01)
                return None

            def send(self, msg, timeout=None):
                pass

            def set_filters(self, filters):
                pass

            def reset(self):
                self.resets += 1
                return True

            def shutdown(self):
                pass

        fake_bus = _FakeOverrunBus()
        monkeypatch.setattr(
            bus_module,
            "open_bus",
            lambda cfg: (fake_bus, {"interface": "virtual", "channel": "fake0", "timing": {}}),
        )

        session = bus_module.BusSession("overrun-test", BusConfig(interface="virtual", channel="fake0"))
        try:
            got = session.receive(count=1, timeout_s=2.0)
            assert got and got[0].arbitration_id == 0x123
            stats = session.snapshot_stats()
            assert stats.rx_overruns == 60
            assert stats.rx_errors == 60
            assert fake_bus.resets >= 12
            assert session._rx_thread.is_alive()
            assert stats.last_error is not None

            # reset() 会清除 last_error
            assert session.reset() is True
            assert session.snapshot_stats().last_error is None

            # 模拟 3 秒后收到新帧时自动清除 overrun 导致的 last_error
            with session._lock:
                session._stats.last_error = "Receive queue was read too late"
                session._overrun_error_active = True
                session._last_overrun_at = bus_module.clock_now() - 4.0
            session._on_frame(
                can.Message(arbitration_id=0x124, data=b"\x01", is_rx=True, check=False)
            )
            assert session.snapshot_stats().last_error is None
        finally:
            session.close()

    def test_pcan_open_resets_driver_queue_before_rx(self, monkeypatch) -> None:
        import can
        from cantest import bus as bus_module

        class _FakePcanBus:
            def __init__(self) -> None:
                self.resets = 0
                self.state = can.BusState.ACTIVE

            def recv(self, timeout=None):
                time.sleep(0.02)
                return None

            def send(self, msg, timeout=None):
                pass

            def set_filters(self, filters):
                pass

            def reset(self):
                self.resets += 1
                return True

            def shutdown(self):
                pass

        fake_bus = _FakePcanBus()
        monkeypatch.setattr(
            bus_module,
            "open_bus",
            lambda cfg: (fake_bus, {"interface": "pcan", "channel": "PCAN_USBBUS2", "timing": {}}),
        )

        session = bus_module.BusSession("pcan-init-test", BusConfig(interface="pcan", channel="PCAN_USBBUS2"))
        try:
            assert fake_bus.resets == 1
        finally:
            session.close()

    def test_buffer_add_defers_disk_write_until_trim(self, manager, channel) -> None:
        import can
        from cantest.buffer import FrameBuffer

        fb = FrameBuffer("defer-seal", min_window_s=1.0)
        try:
            # 跨 5 个 1 秒槽位，触发换槽入队但不写盘
            for i in range(50):
                fb.add(
                    can.Message(
                        arbitration_id=0x200 + (i % 4),
                        data=b"\x01\x02\x03\x04",
                        timestamp=1000.0 + i * 0.1,
                        check=False,
                    )
                )
            st_before = fb.stats().model_dump()
            assert st_before["spooled"] == 0
            assert st_before["frames_live"] > 0
            assert fb._dir is None
            assert len(fb._pending_seal) > 0

            # snapshot 仍能立刻读出全部待封口帧
            from cantest import store

            items, pool = fb.snapshot()
            try:
                total_seen = 0
                for item in items:
                    if item[0] == "raw":
                        total_seen += sum(1 for _ in store.walk(item[1], item[3], item[2]))
                assert total_seen == 50
            finally:
                fb.release(pool)

            # trim() 后才真正落盘
            fb.trim()
            st_after = fb.stats().model_dump()
            assert st_after["spooled"] > 0
            assert len(fb._pending_seal) == 0
        finally:
            fb.close()

    def test_dual_session_concurrent_batch_rx(self, manager) -> None:
        ch1 = manager.open(BusConfig(interface="virtual", channel="dual-a"))
        ch2 = manager.open(BusConfig(interface="virtual", channel="dual-b"))
        peer1 = manager.open(BusConfig(interface="virtual", channel="dual-a"))
        peer2 = manager.open(BusConfig(interface="virtual", channel="dual-b"))

        import threading

        def sender(bus_obj, base_id):
            for i in range(200):
                bus_obj.send(FrameSpec(id=base_id + (i % 16), data=f"{i & 0xFF:02x}"))

        t1 = threading.Thread(target=sender, args=(peer1, 0x100))
        t2 = threading.Thread(target=sender, args=(peer2, 0x200))
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        deadline = time.time() + 3.0
        while time.time() < deadline:
            if ch1.snapshot_stats().rx_frames >= 200 and ch2.snapshot_stats().rx_frames >= 200:
                break
            time.sleep(0.02)

        assert ch1.snapshot_stats().rx_frames == 200
        assert ch2.snapshot_stats().rx_frames == 200
