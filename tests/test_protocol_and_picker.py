"""私有协议解析分析引擎（CAN_DSP 1.09 + V0.10 扩容）、独立 AI 诊断与文件选择 API 测试。"""

from __future__ import annotations

import json
import struct
from types import SimpleNamespace
from unittest.mock import patch

from cantest.protocol import IdMapConfig, analyze_frames, decode_frame


def _make_dsp_id(
    prio: int, btype: int, src: int, dst: int, ftype: int, seq: int = 0
) -> int:
    return (
        ((prio & 0x03) << 27)
        | ((btype & 0x07) << 24)
        | ((src & 0xFF) << 16)
        | ((dst & 0xFF) << 8)
        | ((ftype & 0x0F) << 4)
        | (seq & 0x0F)
    )


def test_decode_real_document_examples() -> None:
    # 1. 文档第 5 页截图实例: 0x180A0200 -> 优先级3, 源=10, 目的=2, 帧类型=0(IO板上电)
    dec_power = decode_frame(
        {
            "id": 0x180A0200,
            "is_rx": True,
            "data_bytes": [0x00, 0x01, 0x02, 0x03, 0x04, 0x05, 0x83, 0x00],
        },
        "dspcan",
    )
    assert dec_power["priority"] == 3
    assert dec_power["src_addr"] == 0x0A
    assert dec_power["dst_addr"] == 0x02
    assert dec_power["frame_type"] == 0
    assert "上电" in dec_power["type_name"]

    # 2. 文档第 5 页实例: 0x00010560 -> 源=1(DSP), 目的=5(5号板), 帧类型=6(启动探测)
    dec_probe = decode_frame(
        {"id": 0x00010560, "is_rx": False, "data_bytes": []},
        "dspcan",
    )
    assert dec_probe["direction"] == "downlink"
    assert dec_probe["board_addr"] == 5
    assert "启动探测" in dec_probe["type_name"]

    # 3. Type 6 上行: IO 板件名称与版本 (NAME="RP130", VERSION=0x0103)
    dec_ver = decode_frame(
        {
            "id": _make_dsp_id(3, 1, 5, 1, 6, 0),
            "is_rx": True,
            "data_bytes": [ord("R"), ord("P"), ord("1"), ord("3"), ord("0"), 0x00, 0x03, 0x01],
        },
        "dspcan",
    )
    assert dec_ver["fields"]["板件名称"] == "RP130"
    assert "v1.03" in dec_ver["fields"]["程序版本"]

    # 4. Type 12: GOOSE 温湿度 (2 个 float32)
    payload = list(struct.pack("<ff", 25.5, 61.25))
    dec_th = decode_frame(
        {"id": _make_dsp_id(3, 0, 7, 1, 12, 0), "is_rx": True, "data_bytes": payload},
        "dspcan",
    )
    assert dec_th["fields"]["OUT1(温度)"] == 25.5
    assert dec_th["fields"]["OUT2(湿度)"] == 61.25

    # 5. Type 5: MCU 告警 (错误 51 电源1异常告警, 错误 55 前4片DAC异常告警)
    dec_err = decode_frame(
        {
            "id": _make_dsp_id(1, 0, 4, 1, 5, 0),
            "is_rx": True,
            "data_bytes": [0, 0, 0, 0, 0, 0, (1 << 3) | (1 << 7), 0],
        },
        "dspcan",
    )
    assert any("电源1异常告警" in a for a in dec_err["anomalies"])
    assert any("前4片DAC异常告警" in a for a in dec_err["anomalies"])


def test_decode_dspcan_old_and_new_di_do() -> None:
    cfg = IdMapConfig()

    # 老协议开入 (Type=1, 插件=2, P2变化)
    f_old_di = {
        "id": _make_dsp_id(2, 1, 2, 1, 1, 3),
        "is_rx": True,
        "data_bytes": [0x01, 0x05, 0x00, 0x00, 0x01, 0x00, 0x10, 0x20],
        "timestamp": 100.0,
    }
    dec_old = decode_frame(f_old_di, "dspcan", cfg)
    assert dec_old["protocol_ver"] == "old"
    assert dec_old["board_addr"] == 2
    assert dec_old["cycle_seq"] == 3
    assert dec_old["fields"]["开入激活"] == [1, 3, 25]

    # 新协议开入 (Type=14, 插件=2, P2变化)
    f_new_di = {
        "id": _make_dsp_id(2, 1, 2, 1, 14, 4),
        "is_rx": True,
        "data_bytes": [0x58, 0x01, 0x00, 0x00, 0x00, 0x00, 0x31, 0x10],
        "timestamp": 100.05,
    }
    dec_new = decode_frame(f_new_di, "dspcan", cfg)
    assert dec_new["protocol_ver"] == "new"
    assert dec_new["board_addr"] == 2
    assert 41 in dec_new["fields"]["开入激活"]
    assert 45 in dec_new["fields"]["开入激活"]
    assert dec_new["fields"]["多帧序号"] == 3

    # 新协议开出 (Type=10, P0出口, 目的插件=3) 校验正反码错误
    f_new_do_bad = {
        "id": _make_dsp_id(0, 0, 1, 3, 10, 1),
        "is_rx": False,
        "data_bytes": [0x03, 0x00, 0x00, 0x03, 0x00, 0x00, 0x01, 0x55],
        "timestamp": 100.1,
    }
    dec_do = decode_frame(f_new_do_bad, "dspcan", cfg)
    assert dec_do["direction"] == "downlink"
    assert dec_do["protocol_ver"] == "new"
    assert dec_do["board_addr"] == 3
    assert dec_do["fields"]["校验一致"] is False
    assert any("正反码" in a for a in dec_do["anomalies"])

    # Type=10 上行 (P3周期, 源插件=3): IO 板程序时间与 CRC
    dec_time = decode_frame(
        {
            "id": _make_dsp_id(3, 1, 3, 1, 10, 0),
            "is_rx": True,
            "data_bytes": [0x78, 0x56, 0x34, 0x12, 0xCD, 0xAB, 0x02, 0x00],
        },
        "dspcan",
        cfg,
    )
    assert dec_time["direction"] == "uplink"
    assert dec_time["fields"]["CRC"] == "0xABCD"
    assert dec_time["fields"]["程序时间"] == "0x12345678"


def test_decode_cpucan_soe_new_and_old() -> None:
    body = [0x01, 0x00, 0x00, 0x00, 0x00, 0x10, 0x00, 0x0A, 0x05]
    chk = sum(body) & 0xFF
    frame = {
        "id": 0x101,
        "is_rx": True,
        "data_bytes": [0x00, 0x04, 26, 7, 10, 0, 0, 0] + body + [chk],
        "timestamp": 200.0,
    }
    dec = decode_frame(frame, "cpucan")
    assert dec["protocol_ver"] == "new"
    assert dec["board_addr"] == 4
    assert dec["fields"]["校验通过"] is True
    assert not dec["anomalies"]


def test_analyze_detects_mixed_protocol_and_seq_changes() -> None:
    frames = [
        {"id": _make_dsp_id(2, 1, 5, 1, 1, 1), "is_rx": True, "data_bytes": [0] * 8, "timestamp": 1.0},
        {"id": _make_dsp_id(2, 1, 5, 1, 14, 2), "is_rx": True, "data_bytes": [0] * 8, "timestamp": 1.1},
    ]
    res = analyze_frames(frames, bus_mode="dspcan")
    assert res["summary"]["protocol_counts"]["old"] == 1
    assert res["summary"]["protocol_counts"]["new"] == 1
    assert 5 in res["summary"]["mixed_boards"]


def test_protocol_api_and_offline_ai(client) -> None:
    frames = [
        {"id": _make_dsp_id(2, 1, 1, 0, 14, 1), "id_hex": "0x110100E1", "is_rx": True, "data": "5001000000000100", "timestamp": 10.0},
        {"id": _make_dsp_id(2, 1, 2, 0, 1, 1), "id_hex": "0x11020011", "is_rx": True, "data": "0003000000000000", "timestamp": 10.1},
    ]
    r = client.post("/api/v1/protocol/analyze", json={"frames": frames, "bus_mode": "dspcan"})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["summary"]["total_frames"] == 2
    assert data["summary"]["protocol_counts"]["new"] == 1
    assert data["summary"]["protocol_counts"]["old"] == 1

    r_ai = client.post(
        "/api/v1/protocol/ai-analyze",
        json={"analysis": data, "offline_only": True},
    )
    assert r_ai.status_code == 200, r_ai.text
    ai_data = r_ai.json()["data"]
    assert ai_data["mode"] == "offline"
    assert "新老协议混合运行" in ai_data["content"]


def test_pick_file_api_mocked(client) -> None:
    fake_proc = SimpleNamespace(
        returncode=0,
        stdout=json.dumps({"path": r"D:\temp\demo.jsonl"}) + "\n",
        stderr="",
    )
    with patch("cantest.api.routes_system.subprocess.run", return_value=fake_proc):
        r = client.post("/api/v1/fs/pick-file", json={"mode": "open"})
    assert r.status_code == 200, r.text
    payload = r.json()["data"]
    assert payload["cancelled"] is False
    assert payload["path"].endswith("demo.jsonl")
