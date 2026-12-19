"""私有协议解析分析引擎、独立 AI 诊断接口与文件选择 API 的单元测试。"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

from cantest.protocol import IdMapConfig, analyze_frames, decode_frame


def test_decode_dspcan_old_and_new_di_do() -> None:
    cfg = IdMapConfig(type_start=4, type_end=7, addr_start=0, addr_end=3, direction_mode="auto")

    # 1. 老协议开入 (Type=1, 板卡=2, RX)
    f_old_di = {
        "id": (1 << 4) | 2,
        "is_rx": True,
        "data_bytes": [0x01, 0x05, 0x00, 0x00, 0x01, 0x00, 0x10, 0x20],
        "timestamp": 100.0,
    }
    dec_old = decode_frame(f_old_di, "dspcan", cfg)
    assert dec_old["protocol_ver"] == "old"
    assert dec_old["board_addr"] == 2
    assert dec_old["fields"]["开入激活"] == [1, 3, 25]
    assert dec_old["fields"]["BJ"] is True

    # 2. 新协议开入 (Type=14, 板卡=2, RX): 开入 1、41、45 置位
    f_new_di = {
        "id": (14 << 4) | 2,
        "is_rx": True,
        "data_bytes": [0x58, 0x01, 0x00, 0x00, 0x00, 0x00, 0x31, 0x10],
        "timestamp": 100.05,
    }
    dec_new = decode_frame(f_new_di, "dspcan", cfg)
    assert dec_new["protocol_ver"] == "new"
    assert dec_new["board_addr"] == 2
    assert 1 in dec_new["fields"]["开入激活"]
    assert 41 in dec_new["fields"]["开入激活"]
    assert 45 in dec_new["fields"]["开入激活"]
    assert dec_new["fields"]["多帧序号"] == 3  # 高位(b6 bit5)=1, 低位(b0 bit3)=1

    # 3. 新协议开出 (Type=10, 板卡=3, TX) 校验码正反码不匹配应触发异常
    f_new_do_bad = {
        "id": (10 << 4) | 3,
        "is_rx": False,
        "data_bytes": [0x03, 0x00, 0x00, 0x03, 0x00, 0x00, 0x01, 0x55],  # 正=5, 反=5 (错)
        "timestamp": 100.1,
    }
    dec_do = decode_frame(f_new_do_bad, "dspcan", cfg)
    assert dec_do["protocol_ver"] == "new"
    assert dec_do["fields"]["校验一致"] is False
    assert any("正反码" in a for a in dec_do["anomalies"])


def test_decode_cpucan_soe_new_and_old() -> None:
    # 新 SOE 变化数据 (Type=26, Sub=7), 6 字节开入 + 3 字节时间 + 1 字节和校验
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


def test_analyze_detects_mixed_protocol_board() -> None:
    frames = [
        {"id": (1 << 4) | 5, "is_rx": True, "data_bytes": [0] * 8, "timestamp": 1.0},
        {"id": (14 << 4) | 5, "is_rx": True, "data_bytes": [0] * 8, "timestamp": 1.1},
    ]
    res = analyze_frames(frames, bus_mode="dspcan")
    assert res["summary"]["protocol_counts"]["old"] == 1
    assert res["summary"]["protocol_counts"]["new"] == 1
    assert 5 in res["summary"]["mixed_boards"]


def test_protocol_api_and_offline_ai(client) -> None:
    frames = [
        {"id": (14 << 4) | 1, "id_hex": "0xE1", "is_rx": True, "data": "5001000000000100", "timestamp": 10.0},
        {"id": (1 << 4) | 2, "id_hex": "0x12", "is_rx": True, "data": "0003000000000000", "timestamp": 10.1},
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
