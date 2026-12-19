"""变电 NSD500V/NSD500M 智能 IO 板私有协议解析与统计分析引擎。

同时兼容新协议（通道扩容设计 V0.10）与老协议（DSPCAN 1.09 / 老 CPUCAN SOE），
可对实时会话缓冲、前端帧窗口或录波文件执行逐帧解码、板卡级统计、异常诊断，
并输出结构化上下文供独立 AI 分析模块消费。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple


@dataclass
class IdMapConfig:
    """CAN 仲裁 ID 位段映射配置（bit 0 = LSB）。

    由于不同板件/分支在 CAN ID 中的位段排布可能微调，这里支持在界面中自由配置。
    """

    type_start: int = 4
    type_end: int = 7
    addr_start: int = 0
    addr_end: int = 3
    # direction_mode: "auto"(按 is_rx 判定), "bit"(按 CAN ID 指定位判定), "uplink", "downlink"
    direction_mode: str = "auto"
    dir_bit: int = 8
    dir_uplink_val: int = 1


def _extract_bits(val: int, start: int, end: int) -> int:
    if start < 0 or end < start:
        return 0
    width = end - start + 1
    return (val >> start) & ((1 << width) - 1)


def _active_bits(data: List[int], start_byte: int, count: int, index_base: int = 1) -> List[int]:
    """提取连续字节中置 1 的位编号列表。"""
    active: List[int] = []
    for i in range(count):
        b_idx = start_byte + (i // 8)
        if b_idx >= len(data):
            break
        if (data[b_idx] >> (i % 8)) & 1:
            active.append(index_base + i)
    return active


def _parse_data_bytes(frame: Dict[str, Any]) -> List[int]:
    raw = frame.get("data_bytes")
    if isinstance(raw, list):
        return [int(x) & 0xFF for x in raw]
    hex_str = str(frame.get("data") or "").replace(" ", "")
    if not hex_str:
        return []
    out: List[int] = []
    for i in range(0, len(hex_str), 2):
        try:
            out.append(int(hex_str[i : i + 2], 16))
        except ValueError:
            break
    return out


# ---------------------------------------------------------------------------
# DSPCAN 解析
# ---------------------------------------------------------------------------
_DSPCAN_DOWNLINK_NAMES: Dict[int, str] = {
    0: "闰秒/系统下行报文",
    3: "DSP→IO 开出报文（老协议）",
    4: "DSP→GOOSE 开出报文",
    6: "IO 板启动探测/配置报文",
    7: "模拟量参数/输出报文",
    8: "非电量板配置信息",
    10: "DSP→IO 开出报文（新协议）",
    15: "单板测试报文",
}

_DSPCAN_UPLINK_NAMES: Dict[int, str] = {
    0: "IO 板复位/对时应答报文",
    1: "IO 板上送开入报文（老协议）",
    2: "GOOSE 板上送开入报文",
    5: "板件错误信息",
    6: "IO 板件名称与版本",
    7: "光强/模拟量系数上送",
    8: "非电量板件信息",
    9: "非电量采集信息",
    10: "IO 板程序时间与 CRC",
    11: "GOOSE 控制块信息",
    12: "GOOSE 温湿度信息",
    13: "SV 控制块内容",
    14: "IO 板上送开入报文（新协议）",
}


def decode_dspcan(frame: Dict[str, Any], id_map: IdMapConfig) -> Dict[str, Any]:
    can_id = int(frame.get("id", 0))
    data = _parse_data_bytes(frame)
    dlc = len(data)
    is_rx = bool(frame.get("is_rx", True))
    is_err = bool(frame.get("is_error_frame", False))

    ftype = _extract_bits(can_id, id_map.type_start, id_map.type_end)
    board_addr = _extract_bits(can_id, id_map.addr_start, id_map.addr_end)

    if id_map.direction_mode == "bit":
        bit_v = (can_id >> id_map.dir_bit) & 1
        direction = "uplink" if bit_v == id_map.dir_uplink_val else "downlink"
    elif id_map.direction_mode in ("uplink", "downlink"):
        direction = id_map.direction_mode
    else:
        # auto: RX 视为 IO→DSP 上行，TX 视为 DSP→IO 下行；
        # 若类型仅存在于某一方（如 14 仅上行），辅助纠正
        direction = "uplink" if is_rx else "downlink"
        if ftype == 14 and direction == "downlink":
            direction = "uplink"

    sub_type: Optional[int] = None
    protocol_ver = "compat"
    type_name = (
        _DSPCAN_UPLINK_NAMES.get(ftype, f"未知上行类型 {ftype}")
        if direction == "uplink"
        else _DSPCAN_DOWNLINK_NAMES.get(ftype, f"未知下行类型 {ftype}")
    )
    fields: Dict[str, Any] = {}
    anomalies: List[str] = []

    if is_err:
        anomalies.append("CAN 总线错误帧")

    if direction == "downlink":
        if ftype == 0 and dlc >= 1:
            sub_type = data[0]
            if sub_type == 3:
                type_name = "闰秒信息报文"
        elif ftype == 3:
            protocol_ver = "old"
            type_name = "DSP→IO 开出报文（老协议）"
            if dlc >= 8:
                do_active = _active_bits(data, 0, 31, index_base=0)
                do_started = _active_bits(data, 4, 31, index_base=0)
                sig_reset = bool((data[3] >> 7) & 1)
                fields = {
                    "开出动作": do_active,
                    "经启动动作": do_started,
                    "信号复归": sig_reset,
                }
        elif ftype == 10:
            protocol_ver = "new"
            type_name = "DSP→IO 开出报文（新协议）"
            if dlc >= 8:
                do_active = _active_bits(data, 0, 24, index_base=0)
                do_started = _active_bits(data, 3, 24, index_base=0)
                seq = data[6] & 0x03
                chk_pos = data[7] & 0x0F
                chk_neg = (data[7] >> 4) & 0x0F
                chk_ok = chk_neg == ((~chk_pos) & 0x0F)
                fields = {
                    "开出动作": do_active,
                    "经启动动作": do_started,
                    "报文序号": seq,
                    "校验正码": f"0x{chk_pos:X}",
                    "校验反码": f"0x{chk_neg:X}",
                    "校验一致": chk_ok,
                }
                if not chk_ok:
                    anomalies.append(
                        f"新协议开出校验正反码不匹配 (正=0x{chk_pos:X}, 反=0x{chk_neg:X})"
                    )
        elif ftype == 6:
            if dlc == 0:
                type_name = "IO 板启动探测报文"
            elif data[0] == 1:
                sub_type = 1
                type_name = "对时模式报文"
                sync_mode = data[1] if dlc >= 2 else None
                proto_flag = (data[2] & 0x03) if dlc >= 4 else 0
                protocol_ver = "new" if proto_flag != 0 else "old"
                fields = {
                    "对时模式": sync_mode,
                    "协议标志": proto_flag,
                    "校验字节": f"0x{data[-1]:02X}" if dlc >= 4 else "无",
                }
            elif data[0] == 2:
                sub_type = 2
                type_name = "AI 通道模式配置报文"
        elif ftype == 7 and dlc >= 1:
            sub_type = data[0]
            if sub_type == 0:
                type_name = "下发读取模拟量板参数"
            elif sub_type == 2:
                type_name = "模拟量输出报文"
    else:
        # Uplink (IO -> DSP)
        if ftype == 0 and dlc >= 1:
            sub_type = data[0]
            if sub_type == 1:
                type_name = "IO 板上送复位报文"
            elif sub_type == 2:
                type_name = "IO 板对时应答报文"
                if dlc >= 2:
                    b1 = data[1]
                    proto_flag = (b1 >> 5) & 0x03
                    protocol_ver = "new" if proto_flag != 0 else "old"
                    caps = [
                        name
                        for bit, name in ((4, "AI"), (3, "AO"), (2, "otm"), (1, "BO"), (0, "BI"))
                        if (b1 >> bit) & 1
                    ]
                    fields = {
                        "协议标志": proto_flag,
                        "板件属性": caps,
                        "校验字节": f"0x{data[2]:02X}" if dlc >= 3 else "无",
                    }
        elif ftype == 1:
            protocol_ver = "old"
            type_name = "IO 板上送开入报文（老协议）"
            if dlc >= 8:
                b0 = data[0]
                ms = (((b0 >> 6) & 0x03) << 8) | data[7]
                sub_ms = (data[6] >> 4) & 0x0F
                chk = data[6] & 0x0F
                di_active = _active_bits(data, 1, 24, index_base=1)
                if data[4] & 1:
                    di_active.append(25)
                readback = [i + 1 for i in range(7) if (data[4] >> (i + 1)) & 1]
                if data[5] & 1:
                    readback.append(8)
                fields = {
                    "开入激活": di_active,
                    "开出回读": readback,
                    "Ms": ms,
                    "百微秒": sub_ms,
                    "校验和": f"0x{chk:X}",
                    "跳闸出口报警": bool((b0 >> 2) & 1),
                    "BS": bool((b0 >> 1) & 1),
                    "BJ": bool(b0 & 1),
                    "QD24V": bool((b0 >> 4) & 1),
                }
                if (b0 >> 2) & 1:
                    anomalies.append("跳闸出口报警置位")
        elif ftype == 14:
            protocol_ver = "new"
            type_name = "IO 板上送开入报文（新协议）"
            if dlc >= 8:
                b0 = data[0]
                b6 = data[6]
                chk = (b0 >> 4) & 0x0F
                seq = (((b6 >> 5) & 1) << 1) | ((b0 >> 3) & 1)
                ms = (((b6 >> 6) & 0x03) << 8) | data[7]
                di_active = _active_bits(data, 1, 40, index_base=1)
                for k in range(5):
                    if (b6 >> k) & 1:
                        di_active.append(41 + k)
                fields = {
                    "开入激活": di_active,
                    "多帧序号": seq,
                    "Ms": ms,
                    "校验码": f"0x{chk:X}",
                    "跳闸出口报警": bool((b0 >> 2) & 1),
                    "BS": bool((b0 >> 1) & 1),
                    "BJ": bool(b0 & 1),
                }
                if (b0 >> 2) & 1:
                    anomalies.append("新协议开入跳闸出口报警置位")
        elif ftype == 5:
            anomalies.append(f"板件上报错误信息 (data={' '.join(f'{x:02X}' for x in data)})")
        elif ftype == 7 and dlc >= 1:
            sub_type = data[0]
            if sub_type in (1, 2):
                type_name = "光端机上送光强"
            elif sub_type in (3, 4):
                type_name = "模拟量板上送系数"

    return {
        "bus_type": "DSPCAN",
        "direction": direction,
        "frame_type": ftype,
        "sub_type": sub_type,
        "type_name": type_name,
        "protocol_ver": protocol_ver,
        "board_addr": board_addr,
        "fields": fields,
        "anomalies": anomalies,
    }


# ---------------------------------------------------------------------------
# CPUCAN 解析（含新老 SOE 报文）
# ---------------------------------------------------------------------------
def decode_cpucan(frame: Dict[str, Any]) -> Dict[str, Any]:
    data = _parse_data_bytes(frame)
    dlc = len(data)
    anomalies: List[str] = []
    if bool(frame.get("is_error_frame", False)):
        anomalies.append("CAN 总线错误帧")

    if dlc < 4:
        return {
            "bus_type": "CPUCAN",
            "direction": "uplink" if frame.get("is_rx", True) else "downlink",
            "frame_type": None,
            "sub_type": None,
            "type_name": "CPUCAN 短帧/分片",
            "protocol_ver": "unknown",
            "board_addr": int(frame.get("id", 0)) & 0x0F,
            "fields": {"dlc": dlc},
            "anomalies": anomalies,
        }

    dst_addr = data[0]
    src_addr = data[1]
    ftype = data[2]
    sub_type = data[3]
    payload_len = (
        int.from_bytes(data[4:8], "little") if dlc >= 8 else max(0, dlc - 4)
    )

    protocol_ver = "compat"
    type_name = f"CPUCAN Type={ftype} Sub={sub_type}"
    fields: Dict[str, Any] = {
        "目的地址": dst_addr,
        "源地址": src_addr,
        "Len": payload_len,
    }

    if ftype == 0 and sub_type == 5:
        type_name = "参数注册及应答"
    elif ftype == 1:
        if sub_type == 1:
            type_name = "初始化复位及应答"
            if payload_len >= 3 and dlc >= 11 and data[10] == 3:
                protocol_ver = "new"
                fields["程序版本标识"] = data[10]
            else:
                protocol_ver = "old"
        elif sub_type == 2:
            type_name = "设置运行周期命令及应答"
        elif sub_type == 4:
            type_name = "设置参数命令及应答"
        elif sub_type == 12:
            type_name = "发送初始化命令"
        elif sub_type == 13:
            type_name = "发送运行命令"
    elif ftype == 26:
        # SOE 报文
        soe_map = {
            0: ("SOE 变化数据 (GOOSE)", "compat"),
            1: ("SOE 全数据 (GOOSE)", "compat"),
            2: ("SOE 变化数据 (IO 老协议)", "old"),
            3: ("SOE 全数据 (IO 老协议)", "old"),
            7: ("新 SOE 变化数据 (IO 新协议)", "new"),
            8: ("新 SOE 全数据 (IO 新协议)", "new"),
        }
        type_name, protocol_ver = soe_map.get(sub_type, (f"SOE 子类型 {sub_type}", "unknown"))
        if sub_type in (2, 3) and dlc >= 16:
            di_active = _active_bits(data, 8, 40, index_base=1)
            ms = (((data[13] >> 6) & 0x03) << 8) | data[14]
            fields.update({"开入激活": di_active, "秒": data[15], "毫秒": ms})
        elif sub_type in (7, 8) and dlc >= 13:
            di_bytes = dlc - 12  # Byte 8..N，末尾 3 字节时间 + 1 字节和校验
            di_active = _active_bits(data, 8, di_bytes * 8, index_base=1)
            t_off = 8 + di_bytes
            ms = (((data[t_off] >> 6) & 0x03) << 8) | data[t_off + 1]
            sec = data[t_off + 2]
            chk = data[t_off + 3]
            calc = sum(data[8 : t_off + 3]) & 0xFF
            chk_ok = calc == chk
            fields.update(
                {
                    "开入激活": di_active,
                    "开入字节数": di_bytes,
                    "秒": sec,
                    "毫秒": ms,
                    "和校验": f"0x{chk:02X}",
                    "校验通过": chk_ok,
                }
            )
            if not chk_ok:
                anomalies.append(f"新 SOE 和校验失败 (报文=0x{chk:02X}, 计算=0x{calc:02X})")

    return {
        "bus_type": "CPUCAN",
        "direction": "uplink" if frame.get("is_rx", True) else "downlink",
        "frame_type": ftype,
        "sub_type": sub_type,
        "type_name": type_name,
        "protocol_ver": protocol_ver,
        "board_addr": src_addr,
        "fields": fields,
        "anomalies": anomalies,
    }


def decode_frame(
    frame: Dict[str, Any],
    bus_mode: str = "dspcan",
    id_map: Optional[IdMapConfig] = None,
) -> Dict[str, Any]:
    cfg = id_map or IdMapConfig()
    mode = (bus_mode or "dspcan").lower()
    if mode == "cpucan":
        return decode_cpucan(frame)
    if mode == "auto":
        data = _parse_data_bytes(frame)
        # CPUCAN 报文通常 > 8 字节（如 16 字节 SOE 或 CAN FD），或 Type=26/1 带 4 字节 Len
        if len(data) > 8 or (len(data) >= 8 and data[2] == 26 and data[3] in (0, 1, 2, 3, 7, 8)):
            return decode_cpucan(frame)
    return decode_dspcan(frame, cfg)


# ---------------------------------------------------------------------------
# 统计与聚合分析
# ---------------------------------------------------------------------------
def analyze_frames(
    frames: Iterable[Dict[str, Any]],
    bus_mode: str = "dspcan",
    id_map: Optional[IdMapConfig] = None,
    sample_limit: int = 40,
) -> Dict[str, Any]:
    """对一批 CAN 帧执行私有协议统计与异常诊断。"""
    cfg = id_map or IdMapConfig()
    total = 0
    ver_counts: Dict[str, int] = {"new": 0, "old": 0, "compat": 0, "unknown": 0}
    type_stats: Dict[Tuple[str, Any, Any, str], Dict[str, Any]] = {}
    board_stats: Dict[int, Dict[str, Any]] = {}
    anomaly_list: List[Dict[str, Any]] = []
    decoded_samples: List[Dict[str, Any]] = []

    first_ts: Optional[float] = None
    last_ts: Optional[float] = None

    for f in frames:
        total += 1
        ts = float(f.get("timestamp") or 0.0)
        if ts > 0:
            if first_ts is None or ts < first_ts:
                first_ts = ts
            if last_ts is None or ts > last_ts:
                last_ts = ts

        dec = decode_frame(f, bus_mode=bus_mode, id_map=cfg)
        ver = dec["protocol_ver"]
        ver_counts[ver] = ver_counts.get(ver, 0) + 1

        # 按报文类型统计
        tkey = (dec["bus_type"], dec["frame_type"], dec["sub_type"], dec["type_name"])
        ts_entry = type_stats.get(tkey)
        if ts_entry is None:
            ts_entry = {
                "bus_type": dec["bus_type"],
                "frame_type": dec["frame_type"],
                "sub_type": dec["sub_type"],
                "type_name": dec["type_name"],
                "protocol_ver": ver,
                "direction": dec["direction"],
                "count": 0,
                "_last_ts": None,
                "_dt_sum": 0.0,
                "_dt_cnt": 0,
            }
            type_stats[tkey] = ts_entry
        ts_entry["count"] += 1
        if ts > 0 and ts_entry["_last_ts"] is not None:
            dt = (ts - ts_entry["_last_ts"]) * 1000.0
            if 0 < dt < 60000:
                ts_entry["_dt_sum"] += dt
                ts_entry["_dt_cnt"] += 1
        if ts > 0:
            ts_entry["_last_ts"] = ts

        # 按板卡地址统计
        addr = int(dec["board_addr"])
        b_entry = board_stats.get(addr)
        if b_entry is None:
            b_entry = {
                "board_addr": addr,
                "frames": 0,
                "versions": set(),
                "capabilities": set(),
                "di_seen": set(),
                "do_seen": set(),
                "anomalies": 0,
            }
            board_stats[addr] = b_entry
        b_entry["frames"] += 1
        if ver in ("new", "old"):
            b_entry["versions"].add(ver)
        fields = dec.get("fields") or {}
        for cap in fields.get("板件属性") or []:
            b_entry["capabilities"].add(cap)
        for ch in fields.get("开入激活") or []:
            b_entry["di_seen"].add(ch)
        for ch in fields.get("开出动作") or []:
            b_entry["do_seen"].add(ch)

        if dec["anomalies"]:
            b_entry["anomalies"] += len(dec["anomalies"])
            if len(anomaly_list) < 50:
                anomaly_list.append(
                    {
                        "timestamp": ts,
                        "id_hex": f.get("id_hex") or f"0x{int(f.get('id', 0)):X}",
                        "board_addr": addr,
                        "type_name": dec["type_name"],
                        "issues": dec["anomalies"],
                    }
                )

        if len(decoded_samples) < sample_limit:
            decoded_samples.append(
                {
                    "timestamp": ts,
                    "id_hex": f.get("id_hex") or f"0x{int(f.get('id', 0)):X}",
                    "data": f.get("data", ""),
                    "board_addr": addr,
                    "direction": dec["direction"],
                    "protocol_ver": ver,
                    "type_name": dec["type_name"],
                    "fields": fields,
                    "anomalies": dec["anomalies"],
                }
            )

    # 检测同一板卡同时出现新老协议（兼容切换或混发冲突）
    boards_out: List[Dict[str, Any]] = []
    mixed_boards: List[int] = []
    for addr in sorted(board_stats.keys()):
        b = board_stats[addr]
        vers = sorted(b["versions"])
        mixed = "new" in vers and "old" in vers
        if mixed:
            mixed_boards.append(addr)
        boards_out.append(
            {
                "board_addr": addr,
                "frames": b["frames"],
                "versions": vers or ["compat"],
                "mixed_protocol": mixed,
                "capabilities": sorted(b["capabilities"]),
                "active_di_count": len(b["di_seen"]),
                "active_di_sample": sorted(b["di_seen"])[:16],
                "active_do_count": len(b["do_seen"]),
                "active_do_sample": sorted(b["do_seen"])[:16],
                "anomalies": b["anomalies"],
            }
        )

    types_out: List[Dict[str, Any]] = []
    for entry in sorted(type_stats.values(), key=lambda x: x["count"], reverse=True):
        avg_period = (
            round(entry["_dt_sum"] / entry["_dt_cnt"], 2) if entry["_dt_cnt"] > 0 else None
        )
        types_out.append(
            {
                "bus_type": entry["bus_type"],
                "frame_type": entry["frame_type"],
                "sub_type": entry["sub_type"],
                "type_name": entry["type_name"],
                "protocol_ver": entry["protocol_ver"],
                "direction": entry["direction"],
                "count": entry["count"],
                "ratio_pct": round((entry["count"] / total) * 100.0, 1) if total else 0.0,
                "avg_period_ms": avg_period,
            }
        )

    duration_s = round(last_ts - first_ts, 3) if (first_ts and last_ts and last_ts >= first_ts) else 0.0

    # 离线规则诊断摘要
    diagnostics: List[str] = []
    if total == 0:
        diagnostics.append("未收到可分析的 CAN 帧，请先打开通道采集或选择录波文件。")
    else:
        if ver_counts["new"] > 0 and ver_counts["old"] > 0:
            diagnostics.append(
                f"总线处于新老协议混合运行状态：新协议 {ver_counts['new']} 帧、老协议 {ver_counts['old']} 帧、通用/兼容 {ver_counts['compat']} 帧。"
            )
        elif ver_counts["new"] > 0:
            diagnostics.append(f"当前捕获全部为新协议扩容报文（{ver_counts['new']} 帧）及通用报文。")
        elif ver_counts["old"] > 0:
            diagnostics.append(f"当前捕获全部为老协议报文（{ver_counts['old']} 帧）及通用报文。")
        if mixed_boards:
            diagnostics.append(
                f"注意：板卡地址 {mixed_boards} 同时检测到新协议与老协议报文，请核查初始化对时/reset 协议协商是否一致。"
            )
        if anomaly_list:
            diagnostics.append(f"共检出 {len(anomaly_list)} 条异常/校验告警，请优先检查校验码与错误帧。")
        else:
            diagnostics.append("未检出校验码错误、总线错误帧或跳闸出口报警。")

    return {
        "summary": {
            "total_frames": total,
            "duration_s": duration_s,
            "bus_mode": bus_mode,
            "protocol_counts": ver_counts,
            "board_count": len(boards_out),
            "mixed_boards": mixed_boards,
            "anomaly_count": len(anomaly_list),
        },
        "message_types": types_out,
        "boards": boards_out,
        "anomalies": anomaly_list,
        "diagnostics": diagnostics,
        "samples": decoded_samples,
    }
