"""按位筛选（BitField / BitFilterSpec / 查询参数）的语义。

位序是这套东西唯一的坑，所以把每个边界都钉住：字节内、跨字节、单点位、
帧太短、超宽内容。前端 ``index.html`` / ``replay.html`` 里的 ``bitExtract``
是这段 Python 的镜像实现，改这里必须同步改那两处。
"""

from __future__ import annotations

import can
import pytest
from fastapi.testclient import TestClient

from cantest.api.app import API_PREFIX, create_app
from cantest.errors import BadRequest
from cantest.frame import BitField, FrameMatcher, parse_bit_content
from cantest.models import BitFilterSpec, FrameSpec

P = API_PREFIX


def _msg(data=b"", can_id=0x181, extended=False):
    return can.Message(
        arbitration_id=can_id, data=data, is_extended_id=extended, check=False
    )


# --------------------------------------------------------------------------
# 取值语义
# --------------------------------------------------------------------------
class TestExtract:
    def test_within_first_byte(self):
        frame = _msg(b"\xAB\xCD")
        # 低 nibble / 高 nibble：位号在字节内从低到高
        assert BitField(start=0, end=3).extract(frame) == 0x0B
        assert BitField(start=4, end=7).extract(frame) == 0x0A
        assert BitField(start=0, end=7).extract(frame) == 0xAB

    def test_crossing_bytes(self):
        frame = _msg(b"\x34\x12")
        # bit0..11 = byte0 全部 + byte1 低 4 位，按位号升序拼成 0x234
        assert BitField(start=0, end=11).extract(frame) == 0x234

    def test_single_bit_when_start_equals_end(self):
        frame = _msg(b"\x01")
        assert BitField(start=0, end=0, value=1).matches(frame)
        assert not BitField(start=0, end=0, value=0).matches(frame)
        assert BitField(start=1, end=1, value=0).matches(frame)

    def test_short_frame_is_not_a_match(self):
        frame = _msg(b"\xFF\xFF")          # 只有 2 字节
        field = BitField(start=16, end=23)  # 要读第 3 字节
        assert field.extract(frame) is None
        # 「没有这段位」不能当成「这段位等于 0」
        assert not field.matches(frame)
        assert not BitField(start=16, end=23, value=0).matches(frame)

    def test_id_target(self):
        frame = _msg(can_id=0x181)
        assert BitField(start=0, end=3, target="id").extract(frame) == 0x1
        assert BitField(start=8, end=10, target="id").extract(frame) == 0x1
        assert BitField(start=0, end=10, target="id").extract(frame) == 0x181

    def test_extended_id_uses_full_width(self):
        frame = _msg(can_id=0x18FF50E5, extended=True)
        assert BitField(start=24, end=28, target="id").extract(frame) == 0x18
        assert BitField(start=0, end=28, target="id").extract(frame) == 0x18FF50E5


# --------------------------------------------------------------------------
# 参数校验
# --------------------------------------------------------------------------
class TestValidation:
    def test_end_before_start_rejected(self):
        with pytest.raises(ValueError, match="终止位"):
            BitField(start=5, end=4)

    def test_negative_start_rejected(self):
        with pytest.raises(ValueError, match="起始位"):
            BitField(start=-1, end=3)

    def test_value_wider_than_field_rejected(self):
        with pytest.raises(ValueError, match="超出"):
            BitField(start=0, end=2, value=0x1FF)

    def test_data_beyond_64_bits_rejected(self):
        with pytest.raises(ValueError, match="最多 64 位"):
            BitField(start=0, end=64)

    def test_id_beyond_32_bits_rejected(self):
        with pytest.raises(ValueError, match="最多 32 位"):
            BitField(start=0, end=32, target="id")

    def test_unknown_target_rejected(self):
        with pytest.raises(ValueError, match="data 或 id"):
            BitField(start=0, end=3, target="payload2")


class TestParseContent:
    @pytest.mark.parametrize(
        "raw,expected",
        [("0F", 15), ("f", 15), ("0x0f", 15), ("FF FF", 0xFFFF), ("1_0", 0x10), (15, 15)],
    )
    def test_hex_without_prefix(self, raw, expected):
        assert parse_bit_content(raw) == expected

    @pytest.mark.parametrize("raw", ["", "  ", "zz", "0x"])
    def test_rejects_non_hex(self, raw):
        with pytest.raises(ValueError):
            parse_bit_content(raw)


class TestBitFilterSpec:
    def test_string_value_accepted(self):
        spec = BitFilterSpec(start=0, end=3, value="0F")
        assert spec.value == 0x0F
        assert spec.to_bit_field().width == 4

    def test_target_alias_normalized(self):
        assert BitFilterSpec(start=0, end=3, value="1", target="ID").target == "id"
        assert BitFilterSpec(start=0, end=3, value="1", target="数据").target == "data"

    def test_model_validation_matches_bitfield(self):
        # 模型校验与匹配器校验必须同一套规则，否则「建得起来但匹配不了」
        with pytest.raises(ValueError):
            BitFilterSpec(start=0, end=2, value="1FF")


class TestMatcher:
    def test_bits_and_with_other_conditions(self):
        frame = _msg(b"\x0A\x11", can_id=0x181)
        matcher = FrameMatcher(
            can_id=0x181, bits=BitField(start=0, end=7, value=0x0A)
        )
        assert matcher.matches(frame)
        # 位段对上但 ID 不对 → 不匹配（两个条件取「与」）
        assert not FrameMatcher(
            can_id=0x182, bits=BitField(start=0, end=7, value=0x0A)
        ).matches(frame)

    def test_no_bits_means_no_constraint(self):
        assert FrameMatcher(can_id=0x181).matches(_msg(b"\x00"))


# --------------------------------------------------------------------------
# HTTP 层
# --------------------------------------------------------------------------
@pytest.fixture
def client():
    with TestClient(create_app()) as c:
        yield c


@pytest.fixture
def bus_id(client) -> str:
    resp = client.post(f"{P}/buses", json={"interface": "virtual", "buffer_size": 500})
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["id"]


class TestFramesQuery:
    def test_bit_filter_narrows_history(self, client, bus_id):
        payloads = ["0A11", "0B11", "0A22"]
        for data in payloads:
            resp = client.post(
                f"{P}/buses/{bus_id}/send",
                json=FrameSpec(id=0x181, data=data).model_dump(mode="json"),
            )
            assert resp.status_code == 200, resp.text

        resp = client.get(
            f"{P}/buses/{bus_id}/frames",
            params={
                "limit": 100,
                "bit_start": 0,
                "bit_end": 7,
                "bit_value": "0A",
            },
        )
        body = resp.json()
        assert body["ok"] is True, body
        frames = body["data"]["frames"]
        assert frames, "按位筛选把该留的帧也筛掉了"
        # 虚拟总线会把 TX 回环成 RX，所以每个 data 会出现两次，这里只看值
        assert all(f["data_bytes"][0] == 0x0A for f in frames)

    def test_partial_params_rejected(self, client, bus_id):
        resp = client.get(
            f"{P}/buses/{bus_id}/frames", params={"bit_start": 0, "bit_end": 7}
        )
        assert resp.status_code == 400, resp.text
        assert resp.json()["error"]["code"] == "bad_request"

    def test_value_too_wide_rejected(self, client, bus_id):
        resp = client.get(
            f"{P}/buses/{bus_id}/frames",
            params={"bit_start": 0, "bit_end": 2, "bit_value": "1FF"},
        )
        assert resp.status_code == 400, resp.text
        assert "超出" in resp.json()["error"]["message"]

    def test_id_target_on_query(self, client, bus_id):
        client.post(
            f"{P}/buses/{bus_id}/send",
            json=FrameSpec(id=0x2A1, data="00").model_dump(mode="json"),
        )
        resp = client.get(
            f"{P}/buses/{bus_id}/frames",
            params={
                "limit": 100,
                "bit_start": 0,
                "bit_end": 0,
                "bit_value": "1",
                "bit_target": "id",
            },
        )
        body = resp.json()
        assert body["ok"] is True, body
        # 0x2A1 的最低位是 1，会被留下
        assert all(f["id"] & 1 == 1 for f in body["data"]["frames"])


class TestExpectWithBits:
    def test_expect_accepts_bits(self, client, bus_id):
        client.post(
            f"{P}/buses/{bus_id}/send",
            json=FrameSpec(id=0x181, data="0A11").model_dump(mode="json"),
        )
        resp = client.post(
            f"{P}/buses/{bus_id}/expect",
            json={
                "can_id": "0x181",
                "bits": {"start": 0, "end": 7, "value": "0A"},
                "include_buffer": True,
                "timeout_ms": 200,
            },
        )
        body = resp.json()
        assert body["ok"] is True, body
        assert body["data"]["matched"] is True
        assert body["data"]["frames"][0]["data_bytes"][0] == 0x0A


# --------------------------------------------------------------------------
# 回放窗口用的接口
# --------------------------------------------------------------------------
class TestRecordingFrames:
    def _write_jsonl(self, path, rows):
        import json

        with open(path, "w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row) + "\n")

    def test_reads_file_and_filters(self, client, tmp_path):
        path = tmp_path / "rec.jsonl"
        self._write_jsonl(
            path,
            [
                {"timestamp": 1.0, "id": 0x181, "data": "0a11"},
                {"timestamp": 1.01, "id": 0x182, "data": "0b11"},
                {"timestamp": 1.02, "id": 0x183, "data": "0a22"},
            ],
        )

        body = client.get(f"{P}/recordings/frames", params={"path": str(path)}).json()
        assert body["ok"] is True, body
        assert body["data"]["total"] == 3
        assert len(body["data"]["frames"]) == 3

        filtered = client.get(
            f"{P}/recordings/frames",
            params={
                "path": str(path),
                "bit_start": 0,
                "bit_end": 7,
                "bit_value": "0A",
            },
        ).json()
        assert filtered["ok"] is True, filtered
        assert filtered["data"]["matched"] == 2
        assert [f["data"] for f in filtered["data"]["frames"]] == ["0a11", "0a22"]
        # 回放窗口的「位段」列直接读 data_bytes，这里确认字段带上去了
        assert filtered["data"]["frames"][0]["data_bytes"] == [0x0A, 0x11]

    def test_offset_and_limit_page_through(self, client, tmp_path):
        path = tmp_path / "rec.jsonl"
        self._write_jsonl(
            path,
            [{"timestamp": 1.0, "id": 0x100 + i, "data": "00"} for i in range(5)],
        )
        body = client.get(
            f"{P}/recordings/frames",
            params={"path": str(path), "offset": 2, "limit": 2},
        ).json()
        assert [f["id"] for f in body["data"]["frames"]] == [0x102, 0x103]
        assert body["data"]["matched"] == 5

    def test_missing_file_is_bad_request(self, client, tmp_path):
        resp = client.get(
            f"{P}/recordings/frames", params={"path": str(tmp_path / "nope.jsonl")}
        )
        assert resp.status_code == 400, resp.text
        assert resp.json()["error"]["code"] == "bad_request"


class TestReplayPage:
    def test_replay_window_is_served(self, client):
        resp = client.get("/ui/replay")
        assert resp.status_code == 200, resp.text
        assert "回放" in resp.text


class TestUiCache:
    def test_pages_disable_browser_cache(self, client):
        """/ui 必须显式 no-store。

        曾经踩过：页面已经是新版，浏览器按启发式缓存拿旧副本，用户看到的是
        「功能不存在」。这一条守住那个回归。
        """
        for url in ("/ui", "/ui/replay"):
            resp = client.get(url)
            assert resp.status_code == 200, resp.text
            cache = resp.headers.get("cache-control", "")
            assert "no-store" in cache, f"{url} 没带 no-store，实际：{cache!r}"
