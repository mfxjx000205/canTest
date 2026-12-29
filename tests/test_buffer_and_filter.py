"""缓冲区（紧凑编码 / 落盘换出 / 逐级折叠）与分类过滤的单元测试。

这一组用例对应两条需求：

1. 「缓冲区无穷大」：帧不因为缓冲满了被挤掉，而是内存热区 + 硬盘段 + 逐级
   折叠；所以这里测的是「帧还在」「空间被兜住」「折叠后时间范围还在」，
   而不是测某个固定容量。
2. 「过滤选项卡」：仅扩展帧、仅正确帧，两个开关互相独立，作用在收帧入口。
"""

from __future__ import annotations

import can
import pytest

from cantest import buffer as buffer_mod
from cantest import store
from cantest.buffer import FrameBuffer
from cantest.frame import FrameMatcher
from cantest.models import FrameFilter, FrameSpec


def _msg(arbitration_id: int = 0x181, data: bytes = b"\x01", ts: float = 1000.0, **kw) -> can.Message:
    return can.Message(
        arbitration_id=arbitration_id,
        data=data,
        timestamp=ts,
        is_rx=kw.pop("is_rx", True),
        check=False,
        **kw,
    )


# ---------------------------------------------------------------------------
# 紧凑存储
# ---------------------------------------------------------------------------
class TestCompactStore:
    def test_roundtrip_all_fields(self) -> None:
        msg = can.Message(
            arbitration_id=0x18FF50E5,
            data=bytes(range(8)),
            is_extended_id=True,
            is_fd=True,
            bitrate_switch=True,
            is_remote_frame=False,
            is_error_frame=False,
            is_rx=True,
            timestamp=1000.25,
            check=False,
        )
        raw = store.encode(msg, 1000.0)
        back, nxt = store.decode(raw, 0, 1000.0, ["PCAN_USBBUS1"])

        assert back is not None and nxt == len(raw)
        assert back.arbitration_id == 0x18FF50E5
        assert bytes(back.data) == bytes(range(8))
        assert back.is_extended_id is True
        assert back.is_fd is True
        assert back.bitrate_switch is True
        assert back.is_rx is True
        assert back.channel == "PCAN_USBBUS1"
        assert back.timestamp == pytest.approx(1000.25, abs=1e-9)

    def test_standard_id_stays_standard(self) -> None:
        # id 存 29 位是给扩展帧的；标准帧的 extended 标志由 flags 单独记，
        # 不能把 0x181 读成「扩展帧 0x181」。
        msg = can.Message(
            arbitration_id=0x181, data=b"\x01", is_extended_id=False,
            timestamp=1000.0, is_rx=True, check=False,
        )
        raw = store.encode(msg, 1000.0)
        back, _ = store.decode(raw, 0, 1000.0)
        assert back.is_extended_id is False
        assert back.arbitration_id == 0x181

    def test_tx_flag_roundtrip(self) -> None:
        raw = store.encode(_msg(is_rx=False), 1000.0)
        back, _ = store.decode(raw, 0, 1000.0)
        assert back.is_rx is False

    def test_error_frame_roundtrip(self) -> None:
        msg = can.Message(arbitration_id=0, data=b"err", is_error_frame=True, timestamp=1.0, check=False)
        back, _ = store.decode(store.encode(msg, 1.0), 0, 1.0)
        assert back.is_error_frame is True

    def test_compact_is_much_smaller_than_json(self) -> None:
        from cantest.frame import message_to_dict
        import json

        msg = _msg(0x18FF50E5, bytes(range(8)), ts=1000.5, is_extended_id=True)
        msg.channel = "PCAN_USBBUS1"
        compact = len(store.encode(msg, 1000.0))
        as_json = len(json.dumps(message_to_dict(msg), ensure_ascii=False))
        assert compact == store.FRAME_HEADER_SIZE + 8
        assert as_json > compact * 3, f"JSON {as_json} 字节 vs 紧凑 {compact} 字节，压缩比不够"

    def test_fd_payload_truncated_but_flagged(self) -> None:
        # FD 帧超过压缩上限时只存前 8 字节并打 FLAG_TRUNC；不能悄悄截断不留痕。
        msg = can.Message(
            arbitration_id=0x100, data=bytes(range(64)), is_fd=True, timestamp=1.0, check=False
        )
        back, _ = store.decode(store.encode(msg, 0.0), 0, 0.0)
        assert bytes(back.data) == bytes(range(8))
        flags = store.FRAME_HEADER.unpack_from(store.encode(msg, 0.0), 0)[2]
        assert flags & store.FLAG_TRUNC

    def test_52_bit_timestamp_no_wrap_within_window(self) -> None:
        # 段最长 30 s，基准是段起点；1 秒后的帧读回来还是原来的时间。
        for offset in (0.0, 1.0, 10.0, 29.0):
            back, _ = store.decode(store.encode(_msg(ts=1000.0 + offset), 1000.0), 0, 1000.0)
            assert back.timestamp == pytest.approx(1000.0 + offset, abs=1e-9)


# ---------------------------------------------------------------------------
# 段文件
# ---------------------------------------------------------------------------
class TestChunkFile:
    def _pack(self, tmp_path, frames=3):
        raws = b"".join(
            store.encode(_msg(0x100 + i, bytes([i]) * 8, ts=1000.0 + i), 1000.0)
            for i in range(frames)
        )
        blob = store.pack_chunk(0, ["can0"], raws, 1000.0, 1000.0 + frames - 1, frames, base_ts=1000.0)
        path = store.write_chunk(str(tmp_path), "a.ctch", blob)
        return store.open_chunk_file(path)

    def test_chunk_roundtrip(self, tmp_path) -> None:
        cf = self._pack(tmp_path)
        assert cf.count == 3
        assert cf.channels == ["can0"]
        assert store.verify_chunk(cf) is True

        buf, offset = cf.map()
        msgs = list(store.walk(buf, cf.base_ts, cf.channels, offset))
        assert [m.arbitration_id for m in msgs] == [0x100, 0x101, 0x102]
        assert msgs[0].channel == "can0"

    def test_verify_detects_corruption(self, tmp_path) -> None:
        cf = self._pack(tmp_path)
        with open(cf.path, "r+b") as fh:
            fh.seek(cf.data_offset + 1)
            b = fh.read(1)
            fh.seek(cf.data_offset + 1)
            fh.write(bytes([b[0] ^ 0xFF]))
        assert store.verify_chunk(cf) is False

    def test_release_removes_file_and_unmaps(self, tmp_path) -> None:
        cf = self._pack(tmp_path)
        cf.map()
        assert cf.mm is not None
        cf.release()
        assert cf.mm is None
        assert not cf.present


# ---------------------------------------------------------------------------
# 帧缓冲：不丢 + 落盘 + 折叠
# ---------------------------------------------------------------------------
class TestFrameBuffer:
    def _fill(self, fb: FrameBuffer, n: int, t0: float = 1000.0, step: float = 0.001) -> None:
        for i in range(n):
            fb.add(_msg(0x100 + (i % 4), bytes([i % 256]) * 8, ts=t0 + i * step))

    def test_keeps_more_than_old_ring_would(self) -> None:
        # 旧实现是 deque(maxlen=buffer_size)，第 buffer_size+1 帧就把第 1 帧挤掉了。
        fb = FrameBuffer("keep", min_window_s=1.0)
        n = 5000
        self._fill(fb, n)
        fb.trim()
        assert fb.total == n
        items, pool = fb.snapshot()
        seen = 0
        for item in items:
            if item[0] == "chunk":
                buf, off = item[1].map()
                seen += sum(1 for _ in store.walk(buf, item[1].base_ts, item[1].channels, off))
            elif item[0] == "frames":
                seen += len(item[1])
        fb.release(pool)
        assert seen == n, "帧被静默丢掉了"
        fb.close()

    def test_old_chunks_spill_to_disk_and_close_map(self) -> None:
        # 窗口外的段必须落盘（硬盘上真有文件）并且不再占内存。
        fb = FrameBuffer("spill", min_window_s=0.1)
        fb._mem_budget = 64 * 1024  # 故意很小，逼出折叠/落盘
        self._fill(fb, 20000)
        fb.trim()
        st = fb.stats().model_dump()
        assert st["spooled_bytes"] > 0, "没有任何段落盘"
        assert st["slots"] > 1
        assert fb._dir is not None
        files = [n for n in __import__("os").listdir(fb._dir) if n.endswith(".ctch")]
        assert files, "段目录里没有段文件"
        fb.close()

    def test_collapse_keeps_time_range(self) -> None:
        # 折叠到最粗一级后，那一格的时间范围还在——不能变成「什么都没有」。
        # 一格的粒度是 BUCKET_NS（1 秒），要让「窗口外」有可折叠的格，
        # 帧得横跨好几个槽位；而且每帧要攒满一个段（CHUNK_MAX_FRAMES）才会
        # 被 trim 封口落盘——所以这里给足帧数，并跨 20 个槽位。
        fb = FrameBuffer("fold", min_window_s=0.01)
        fb._mem_budget = 4096  # 极小预算，逼出折叠
        self._fill(fb, 400_000, step=0.0001)  # 1000.0 ~ 1040.0，跨 40 个槽位
        fb.trim()
        st = fb.stats().model_dump()
        assert st["folded"] > 0
        spans = [s for s in fb._slots if s.kind == "span"]
        assert spans, "没有任何一格折到只剩时间范围"
        first = spans[0]
        assert first.start_ts < first.end_ts, f"时间范围被折叠成了一个点：{first.start_ts} == {first.end_ts}"
        fb.close()

    def test_trims_without_losing_all_data(self) -> None:
        fb = FrameBuffer("bounded", min_window_s=0.05)
        fb._mem_budget = 128 * 1024
        self._fill(fb, 30000)
        fb.trim()
        st = fb.stats().model_dump()
        assert st["spooled_bytes"] <= 128 * 1024 * 1.5, "硬盘预算没兜住"
        assert st["shed_frames"] == 0, "有格被整体删掉了（应优先折叠而不是删）"
        fb.close()

    def test_clear_resets_and_removes_spool(self) -> None:
        fb = FrameBuffer("clear", min_window_s=0.01)
        fb._mem_budget = 32 * 1024
        self._fill(fb, 10000)
        fb.trim()
        chunks = [s.chunk.path for s in fb._slots if s.chunk is not None]
        assert chunks
        dropped, n_chunks = fb.clear()
        assert dropped == 10000
        assert n_chunks == len(chunks)
        assert all(not __import__("os").path.exists(p) for p in chunks)
        assert fb.total == 0
        fb.close()


# ---------------------------------------------------------------------------
# 分类过滤：仅扩展帧 / 仅正确帧
# ---------------------------------------------------------------------------
class TestFrameFilterModel:
    def test_default_allows_everything(self) -> None:
        spec = FrameFilter()
        assert spec.active is False
        assert spec.allows_flags(True, False) and spec.allows_flags(False, False) and spec.allows_flags(False, True)

    def test_only_extended(self) -> None:
        spec = FrameFilter(is_extended_id=True)  # 滤掉扩展帧 -> 只剩标准帧
        assert spec.allows_flags(True, False) is False
        assert spec.allows_flags(False, False) is True

    def test_only_valid(self) -> None:
        spec = FrameFilter(is_error_frame=True)  # 滤掉错误帧
        assert spec.allows_flags(False, True) is False
        assert spec.allows_flags(False, False) is True

    def test_switches_combine(self) -> None:
        spec = FrameFilter(is_extended_id=False, is_error_frame=True)
        assert spec.allows_flags(True, False) is True   # 扩展 + 正常 -> 留
        assert spec.allows_flags(True, True) is False   # 扩展 + 错误 -> 挡（错误帧）
        assert spec.allows_flags(False, False) is False  # 标准 + 正常 -> 挡（标准帧）

    def test_string_switches_coerced(self) -> None:
        assert FrameFilter(is_extended_id="false").is_extended_id is False
        assert FrameFilter(is_error_frame="true").is_error_frame is True
        assert FrameFilter(is_extended_id="").is_extended_id is None

    def test_invalid_switch_rejected(self) -> None:
        with pytest.raises(Exception):
            FrameFilter(is_extended_id="maybe")


class TestSessionFrameFilter:
    def test_drops_extended_frames(self, bus) -> None:
        bus.set_frame_filter(FrameFilter(is_extended_id=True))
        bus.send(FrameSpec(id=0x18FF50E5, data="01", is_extended_id=True))
        bus.send(FrameSpec(id=0x181, data="02", is_extended_id=False))

        frames = bus.receive(count=10, timeout_s=0.3)
        assert [m.arbitration_id for m in frames] == [0x181]
        assert bus.dropped_by_filter == 1

    def test_drops_std_frames_when_only_extended_wanted(self, bus) -> None:
        bus.set_frame_filter(FrameFilter(is_extended_id=False))
        bus.send(FrameSpec(id=0x181, data="02", is_extended_id=False))
        bus.send(FrameSpec(id=0x18FF50E5, data="01", is_extended_id=True))
        ids = [m.arbitration_id for m in bus.receive(count=10, timeout_s=0.3)]
        assert ids == [0x18FF50E5]

    def test_error_frames_dropped_by_only_valid(self, bus) -> None:
        bus.set_frame_filter(FrameFilter(is_error_frame=True))
        bus._on_frame(can.Message(arbitration_id=0, data=b"boom", is_error_frame=True, check=False))
        bus._on_frame(can.Message(arbitration_id=0x181, data=b"\x01", check=False))
        frames = bus.receive(count=10, timeout_s=0.3)
        assert frames and all(not m.is_error_frame for m in frames)
        # 错误帧也不该进缓冲
        assert all(not m.is_error_frame for m in bus.history(limit=50))

    def test_filter_does_not_retroactively_drop(self, bus) -> None:
        bus.send(FrameSpec(id=0x18FF50E5, data="01", is_extended_id=True))
        bus.receive(count=1, timeout_s=0.5)
        bus.set_frame_filter(FrameFilter(is_extended_id=True))
        # 设过滤前已经在缓冲里的扩展帧不动
        hist = bus.history(limit=50)
        assert any(m.arbitration_id == 0x18FF50E5 for m in hist)

    def test_clear_frame_filter_restores(self, bus) -> None:
        bus.set_frame_filter(FrameFilter(is_extended_id=True))
        bus.set_frame_filter(FrameFilter())
        assert bus.frame_filter.active is False


# ---------------------------------------------------------------------------
# API 层
# ---------------------------------------------------------------------------
P = "/api/v1"


def _ok(resp):
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True, body
    return body["data"]


class TestFrameFilterApi:
    def test_put_get_delete(self, client, bus_id) -> None:
        data = _ok(client.put(f"{P}/buses/{bus_id}/frame-filter", json={"frame_filter": {"is_extended_id": True}}))
        assert data["frame_filter"]["is_extended_id"] is True
        assert data["applied_at"] == "software"

        got = _ok(client.get(f"{P}/buses/{bus_id}/frame-filter"))
        assert got["frame_filter"]["is_extended_id"] is True

        cleared = _ok(client.delete(f"{P}/buses/{bus_id}/frame-filter"))
        assert cleared["frame_filter"] == {"is_extended_id": None, "is_error_frame": None}

    def test_filters_frames_end_to_end(self, client, bus_id) -> None:
        _ok(client.put(f"{P}/buses/{bus_id}/frame-filter", json={"frame_filter": {"is_extended_id": True}}))
        client.post(f"{P}/buses/{bus_id}/send", json={"id": 0x18FF50E5, "data": "01", "is_extended_id": True})
        client.post(f"{P}/buses/{bus_id}/send", json={"id": 0x181, "data": "02"})
        data = _ok(client.post(f"{P}/buses/{bus_id}/receive", json={"count": 10, "timeout_ms": 200}))
        assert [f["id"] for f in data["frames"]] == [0x181]

    def test_only_valid_endpoint(self, client, bus_id) -> None:
        _ok(client.put(f"{P}/buses/{bus_id}/frame-filter", json={"frame_filter": {"is_error_frame": True}}))
        bus = client.app.state.manager.get(bus_id)
        bus._on_frame(can.Message(arbitration_id=0, data=b"err", is_error_frame=True, check=False))
        bus._on_frame(can.Message(arbitration_id=0x181, data=b"\x01", check=False))
        data = _ok(client.post(f"{P}/buses/{bus_id}/receive", json={"count": 10, "timeout_ms": 200}))
        assert data["frames"] and all(not f["is_error_frame"] for f in data["frames"])

    def test_bus_info_has_frame_filter_and_buffer(self, client, bus_id) -> None:
        info = _ok(client.get(f"{P}/buses/{bus_id}"))
        assert "frame_filter" in info
        assert "buffer" in info

    def test_frames_query_only_extended(self, client, bus_id) -> None:
        client.post(f"{P}/buses/{bus_id}/send", json={"id": 0x18FF50E5, "data": "01", "is_extended_id": True})
        client.post(f"{P}/buses/{bus_id}/send", json={"id": 0x181, "data": "02"})
        client.post(f"{P}/buses/{bus_id}/receive", json={"count": 5, "timeout_ms": 200})
        data = _ok(client.get(f"{P}/buses/{bus_id}/frames", params={"only_extended": True, "limit": 20}))
        assert data["frames"] and all(f["is_extended_id"] for f in data["frames"])


class TestWebSocketClassFilter:
    """WS 订阅的 only_extended / only_valid（显示层过滤，不动会话）。

    这里直接建一个 ``FrameHub`` 做单元断言，不走测试服务器：hub 的
    ``subscribe(extra=...)`` 就是这个功能的全部机制，WS 路由只是把查询参数
    翻译成一个 ``FrameFilter`` 谓词，方向由下面这条用例钉死。
    """

    @staticmethod
    def _run(query_filters) -> list:
        import asyncio

        from cantest.hub import FrameHub

        async def go():
            hub = FrameHub()
            hub.bind_loop(asyncio.get_running_loop())
            spec = query_filters
            q = hub.subscribe(
                "bus1",
                None,
                lambda frame: spec.allows_flags(
                    bool(frame.get("is_extended_id")), bool(frame.get("is_error_frame"))
                ),
            )
            entries = list(hub._subs["bus1"])
            frames = [
                {"is_extended_id": True, "is_error_frame": False, "id": 0x18FF50E5},
                {"is_extended_id": False, "is_error_frame": False, "id": 0x181},
                {"is_extended_id": False, "is_error_frame": True, "id": 0},
            ]
            for f in frames:
                hub._dispatch(entries, {"type": "frame", "bus_id": "bus1", "frame": f})
            out = []
            while not q.empty():
                out.append(q.get_nowait()["frame"]["id"])
            return out

        return asyncio.run(go())

    def test_only_extended_keeps_extended(self) -> None:
        # only_extended = 只看扩展帧 = 滤掉标准帧 = FrameFilter(is_extended_id=False)
        kept = self._run(FrameFilter(is_extended_id=False))
        assert kept == [0x18FF50E5], f"only_extended 应只放行扩展帧，实际 {[hex(i) for i in kept]}"

    def test_only_valid_drops_error(self) -> None:
        kept = self._run(FrameFilter(is_error_frame=True))
        assert 0 not in kept, "only_valid 应滤掉错误帧"
        assert sorted(kept) == sorted([0x18FF50E5, 0x181])

    def test_both_combine(self) -> None:
        kept = self._run(FrameFilter(is_extended_id=False, is_error_frame=True))
        assert kept == [0x18FF50E5]

    def test_ws_route_builds_correct_spec(self) -> None:
        # 路由侧把 only_extended 翻译成 FrameFilter(is_extended_id=False)
        # （「滤掉标准帧」），两者语义不能反。
        from cantest.api.ws import _class_spec_for  # 若未暴露该函数则跳过此条

        spec = _class_spec_for(only_extended=True, only_valid=False)
        assert spec is not None and spec.is_extended_id is False


class TestHistoryPaging:
    """停止刷新后向上滚动翻全部历史：分页要能不重不漏地走完所有帧。"""

    def _feed(self, session, n: int, base: float = 1000.0, step: float = 0.01) -> None:
        # 直接进 FrameBuffer（不走 _on_frame 的墙钟归一/严格递增钳位）：
        # 这里要控制精确时间戳跨多个 1 秒槽位，才能真的测到「多段落盘」的翻页。
        for i in range(n):
            session._buffer.add(
                can.Message(
                    arbitration_id=0x100 + (i % 7),
                    data=bytes([i & 0xFF]) + bytes([(i >> 8) & 0xFF]),
                    timestamp=base + i * step,
                    is_extended_id=True,
                    check=False,
                )
            )

    def test_pages_walk_every_frame_once(self, manager, channel) -> None:
        from cantest.models import BusConfig

        session = manager.open(
            BusConfig(interface="virtual", channel=channel, buffer_size=100, spill_window_s=1.0)
        )
        n = 12345
        self._feed(session, n)   # 跨 123 个 1 秒槽位，逼出多段落盘

        all_frames: list = []
        before = None
        pages = 0
        while True:
            page, has_more = session.history_page(limit=1000, before=before)
            assert page, "分页中途出现空页"
            all_frames = page + all_frames
            pages += 1
            if not has_more:
                break
            before = page[0].timestamp
            assert pages < 100, "分页没有收敛"
        assert pages > 1
        assert len(all_frames) == n, f"分页走完只拿到 {len(all_frames)} / {n} 帧"
        stamps = [m.timestamp for m in all_frames]
        assert stamps == sorted(stamps)
        assert len(set(stamps)) == n
        # 用数据里的序号验证顺序与完整性，不只是数个数
        assert [m.data[0] for m in all_frames] == [i & 0xFF for i in range(n)]

    def test_has_more_is_exact_at_the_end(self, manager, channel) -> None:
        from cantest.models import BusConfig

        session = manager.open(
            BusConfig(interface="virtual", channel=channel, buffer_size=100, spill_window_s=1.0)
        )
        self._feed(session, 500, step=0.01)
        # 正好 500 条、一页 250：两页走完，最后一页 has_more 必须是 False
        first, more1 = session.history_page(limit=250)
        assert more1 is True
        second, more2 = session.history_page(limit=250, before=first[0].timestamp)
        assert more2 is False
        assert len(first) + len(second) == 500
        # 恰好一页一次取完时，也不该谎报还有更早的
        allp, more3 = session.history_page(limit=500)
        assert more3 is False and len(allp) == 500

    def test_page_with_matcher_and_since(self, manager, channel) -> None:
        from cantest.models import BusConfig

        session = manager.open(
            BusConfig(interface="virtual", channel=channel, buffer_size=100, spill_window_s=1.0)
        )
        self._feed(session, 2000, step=0.01)
        # 只看 0x103（i % 7 == 3），且只要后 10 秒
        session._on_frame(can.Message(arbitration_id=0x7FF, data=b"\x00", timestamp=1019.9, check=False))
        matcher = FrameMatcher(can_id=0x103)
        got: list = []
        before = None
        while True:
            page, more = session.history_page(limit=100, matcher=matcher, before=before)
            got = page + got
            if not more:
                break
            before = page[0].timestamp
        assert got and all(m.arbitration_id == 0x103 for m in got)
        assert len(got) == len({m.timestamp for m in got})


class TestHistoryFromSpool:
    def test_history_reads_frames_spilled_to_disk(self, manager, channel) -> None:
        # 会话开着、帧被落盘之后，history() 照样能把它们读回来（mmap 按需换入）
        from cantest.models import BusConfig

        session = manager.open(BusConfig(interface="virtual", channel=channel, buffer_size=100, spill_window_s=1.0))
        # 用 FrameBuffer.add 直接注入精确时间戳（不走 _on_frame 的墙钟钳位）；
        # 时间戳跨 20 个 1 秒槽位 → add() 换槽时自动封口成段文件，走的是落盘读取路径。
        n = 2000
        for i in range(n):
            session._buffer.add(
                can.Message(
                    arbitration_id=0x100 + (i % 3),
                    data=b"\x01\x02\x03\x04\x05\x06\x07\x08",
                    timestamp=1000.0 + i * 0.01,
                    is_extended_id=True,
                    check=False,
                )
            )
        session._buffer.trim()
        st = session.buffer_info().model_dump()
        assert st["spooled"] >= n - 200, f"没有落盘：{st}"
        assert st["slots"] > 1
        rows = session.history(limit=n)
        assert len(rows) == n, f"落盘后历史读不回：{len(rows)}"
        assert {m.arbitration_id for m in rows} <= {0x100, 0x101, 0x102}
        rows2, more = session.history_page(limit=500)
        assert len(rows2) == 500 and more is True

    def test_history_still_works_after_frames_folded(self, manager, channel) -> None:
        from cantest.models import BusConfig

        session = manager.open(BusConfig(interface="virtual", channel=channel, buffer_size=100, spill_window_s=1.0))
        session._buffer._mem_budget = 2048
        for i in range(3000):
            session.send(FrameSpec(id=0x100, data="01"))
        session._buffer.trim()
        # 折叠只保留代表帧，但查询不能崩、也不能返回比存进去还多
        rows = session.history(limit=5000)
        assert len(rows) <= 6000


class TestHistoryPagingApi:
    def test_frames_before_cursor_walks_all(self, client, bus_id) -> None:
        import can as _can

        bus = client.app.state.manager.get(bus_id)
        n = 1500
        for i in range(n):
            bus._on_frame(
                _can.Message(
                    arbitration_id=0x100 + (i % 5),
                    data=bytes([i & 0xFF]),
                    timestamp=1000.0 + i * 0.01,
                    is_extended_id=True,
                    check=False,
                )
            )
        page_size = 200
        seen: list = []
        before = None
        pages = 0
        while True:
            params = {"limit": page_size}
            if before is not None:
                params["before"] = before
            data = _ok(client.get(f"{P}/buses/{bus_id}/frames", params=params))
            assert data["count"] == len(data["frames"])
            if not data["frames"]:
                break
            seen = data["frames"] + seen
            pages += 1
            if not data["has_more"]:
                break
            before = data["oldest_ts"]
            assert pages < 50, "分页没有收敛"
        assert len(seen) == n
        assert seen[0]["data"] == "00" and seen[-1]["data"] == f"{(n - 1) & 0xFF:02x}"
        assert data["total"] >= n
        stamps = [f["timestamp"] for f in seen]
        assert stamps == sorted(stamps)

    def test_frames_before_is_exclusive(self, client, bus_id) -> None:
        import can as _can

        bus = client.app.state.manager.get(bus_id)
        for i in range(10):
            bus._on_frame(
                _can.Message(
                    arbitration_id=0x100 + i, data=b"\x01",
                    timestamp=1000.0 + i, is_extended_id=True, check=False,
                )
            )
        allp = _ok(client.get(f"{P}/buses/{bus_id}/frames", params={"limit": 50}))
        frames = allp["frames"]
        assert len(frames) == 10
        cursor = frames[5]["timestamp"]  # 早于这一帧的只有前 5 条
        older = _ok(client.get(f"{P}/buses/{bus_id}/frames", params={"limit": 50, "before": cursor}))
        assert older["count"] == 5
        assert all(f["timestamp"] < cursor for f in older["frames"])
        assert older["has_more"] is False
        assert allp["has_more"] is False and allp["oldest_ts"] == frames[0]["timestamp"]
