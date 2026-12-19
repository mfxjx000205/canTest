"""变电 NSD500V/NSD500M 智能 IO 板私有协议解析与统计分析引擎。

完整实现：
1. 《CAN_DSP 通信协议 V1.09》29 位扩展标识符与全部 0~15 帧类型解析
   - Bit 28..27: 优先级（0=出口最高, 1=错误, 2=变化, 3=周期/版本）
   - Bit 26..24: 板卡类型（IO 板硬件口线决定，其他板填 0）
   - Bit 23..16: 源地址（0..255，发送插件号）
   - Bit 15..8 : 目的地址（0..255，接收插件号）
   - Bit 7..4  : 帧类型（0..15）
   - Bit 3..0  : 变化发送循环序列号（Type 9 时低 2 位为 ms 高 2bit）
2. 《智能 IO 板通道扩容设计 V0.10》新老协议兼容：
   - DSPCAN：老开入(Type 1) vs 新开入(Type 14, 45~180点)；老开出(Type 3) vs 新开出(Type 10, 正反校验码)；
     对时模式(Type 6 Sub 1) 与对时应答(Type 0 Sub 2) 协议协商与板件属性(AI/AO/otm/BO/BI)
   - CPUCAN：初始化复位版本协商(Type 1 Sub 1)；老 SOE(Type 26 Sub 2/3) vs 新 SOE(Type 26 Sub 7/8, 变长+和校验)
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Tuple


@dataclass
class IdMapConfig:
    """CAN_DSP 29 位扩展 ID 位段映射（默认严格按 CAN_DSP 1.09 定义，支持自定义覆盖）。"""

    type_start: int = 4
    type_end: int = 7
    addr_start: int = 16
    addr_end: int = 23
    dst_start: int = 8
    dst_end: int = 15
    prio_start: int = 27
    prio_end: int = 28
    btype_start: int = 24
    btype_end: int = 26
    seq_start: int = 0
    seq_end: int = 3
    # direction_mode: "auto"(结合协议语义+优先级+is_rx), "bit", "uplink", "downlink"
    direction_mode: str = "auto"
    dir_bit: int = 28
    dir_uplink_val: int = 1


_PRIORITY_NAMES: Dict[int, str] = {
    0: "P0-出口/控制",
    1: "P1-错误告警",
    2: "P2-变化上送",
    3: "P3-周期/版本",
}

# Page 26 MCU 告警参数（INT8-7 & INT8-8, 错误 50~63）
_MCU_ERROR_BITS: Dict[int, str] = {
    50: "校准系数错误",
    51: "电源1异常告警",
    52: "电源2异常告警",
    53: "电源3异常告警",
    54: "电源4异常告警",
    55: "前4片DAC异常告警",
    56: "后4片DAC异常告警",
    57: "总线告警信号输入",
    58: "总线闭锁信号输入",
    59: "FPGA闭锁信号输出回读",
    60: "FPGA告警信号输出回读",
    61: "MCU告警信号输出回读",
    62: "MCU STALL信号输出回读",
    63: "STALL信号输出回读",
}


def _extract_bits(val: int, start: int, end: int) -> int:
    if start < 0 or end < start:
        return 0
    width = end - start + 1
    return (val >> start) & ((1 << width) - 1)


def _active_bits(data: List[int], start_byte: int, count: int, index_base: int = 1) -> List[int]:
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


def _u16_le(data: List[int], offset: int) -> int:
    return data[offset] | (data[offset + 1] << 8)


def _i16_le(data: List[int], offset: int) -> int:
    v = _u16_le(data, offset)
    return v - 0x10000 if v >= 0x8000 else v


def _u32_le(data: List[int], offset: int) -> int:
    return (
        data[offset]
        | (data[offset + 1] << 8)
        | (data[offset + 2] << 16)
        | (data[offset + 3] << 24)
    )


def _f32_le(data: List[int], offset: int) -> float:
    return round(struct.unpack("<f", bytes(data[offset : offset + 4]))[0], 4)


def _is_printable_board_name(data: List[int]) -> bool:
    if len(data) < 8:
        return False
    # Page 12: NAME[0..4] 为 ASCII 字符, NAME[5] == '\0'
    if data[5] != 0:
        return False
    chars = [b for b in data[:5] if b != 0]
    return len(chars) >= 2 and all(32 <= b <= 126 for b in chars)


def _infer_dspcan_direction(
    ftype: int, priority: int, data: List[int], is_rx: bool, mode: str, can_id: int, id_map: IdMapConfig
) -> str:
    if mode == "bit":
        bit_v = (can_id >> id_map.dir_bit) & 1
        return "uplink" if bit_v == id_map.dir_uplink_val else "downlink"
    if mode in ("uplink", "downlink"):
        return mode

    # 按 CAN_DSP 1.09 + V0.10 协议语义精确判定方向
    if ftype in (3, 4, 15):
        return "downlink"
    if ftype in (1, 2, 5, 9, 11, 13, 14):
        return "uplink"
    if ftype == 10:
        # 优先级 0 或 TX 为新协议 DSP->IO 开出；优先级 3 且非 TX 为 IO->DSP 程序时间/CRC
        if priority == 0 or not is_rx:
            return "downlink"
        return "uplink"
    if ftype == 6:
        if len(data) == 0:
            return "downlink"
        if _is_printable_board_name(data):
            return "uplink"
        if data[0] in (1, 2) and len(data) <= 8:
            return "downlink"
    if ftype == 0 and len(data) >= 1:
        if data[0] == 3:
            return "downlink"
        if data[0] in (0, 1, 2):
            return "uplink"
    return "uplink" if is_rx else "downlink"


# ---------------------------------------------------------------------------
# DSPCAN 1.09 + V0.10 完整解析
# ---------------------------------------------------------------------------
def decode_dspcan(frame: Dict[str, Any], id_map: IdMapConfig) -> Dict[str, Any]:
    can_id = int(frame.get("id", 0))
    data = _parse_data_bytes(frame)
    dlc = len(data)
    is_rx = bool(frame.get("is_rx", True))
    is_err = bool(frame.get("is_error_frame", False))

    ftype = _extract_bits(can_id, id_map.type_start, id_map.type_end)
    src_addr = _extract_bits(can_id, id_map.addr_start, id_map.addr_end)
    dst_addr = _extract_bits(can_id, id_map.dst_start, id_map.dst_end)
    priority = _extract_bits(can_id, id_map.prio_start, id_map.prio_end)
    board_type = _extract_bits(can_id, id_map.btype_start, id_map.btype_end)
    cycle_seq = _extract_bits(can_id, id_map.seq_start, id_map.seq_end)

    direction = _infer_dspcan_direction(ftype, priority, data, is_rx, id_map.direction_mode, can_id, id_map)
    # 上行报文源地址为 IO 板插件号，下行报文目的地址为 IO 板插件号
    board_addr = src_addr if direction == "uplink" else (dst_addr if dst_addr else src_addr)

    sub_type: Optional[int] = None
    protocol_ver = "compat"
    type_name = f"DSPCAN 帧类型 {ftype}"
    fields: Dict[str, Any] = {
        "优先级": _PRIORITY_NAMES.get(priority, f"P{priority}"),
        "源→目的": f"{src_addr}→{dst_addr}",
        "循环序号": cycle_seq,
    }
    if board_type:
        fields["板卡类型码"] = board_type
    anomalies: List[str] = []

    if is_err:
        anomalies.append("CAN 总线错误帧")

    # ---- Type 0: 上电 / 复位 / 对时应答 / 闰秒 / RP6202 ----
    if ftype == 0:
        if dlc >= 1 and data[0] == 0 and direction == "uplink":
            sub_type = 0
            type_name = "IO 板上电报文（热拔插）"
        elif dlc >= 1 and data[0] == 1 and direction == "uplink":
            sub_type = 1
            type_name = "IO 板复位报文"
            if dlc >= 3:
                fields["复位状态寄存器"] = f"0x{_u16_le(data, 1):04X}"
        elif dlc >= 1 and data[0] == 2 and direction == "uplink":
            sub_type = 2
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
                fields["协议标志"] = proto_flag
                fields["板件属性"] = caps
                if dlc >= 3:
                    fields["校验字节"] = f"0x{data[2]:02X}"
        elif dlc >= 1 and data[0] == 3:
            sub_type = 3
            type_name = "DSP 闰秒信息报文"
        elif dlc == 8:
            type_name = "光电池电压/电流反馈 (RP6202)"
            fields["通道1~4电压"] = [data[0], data[2], data[4], data[6]]
            fields["通道1~4电流"] = [data[1], data[3], data[5], data[7]]

    # ---- Type 1: 老协议开入（普通 25 点+8 回读 / 自适应 32 点） ----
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
            # 自适应开入板 Byte 4 bit7..1 为开入 32..26；普通板为非智能开出板卡回读开入 7..1
            ext_di_or_rb = [i + 1 for i in range(7) if (data[4] >> (i + 1)) & 1]
            rb8 = bool(data[5] & 1)
            qual_alm = bool((data[5] >> 7) & 1)
            reset_rb = bool((data[5] >> 1) & 1)
            fields.update(
                {
                    "开入激活": di_active,
                    "回读/扩展开入": ext_di_or_rb + ([8] if rb8 else []),
                    "Ms": ms,
                    "百微秒": sub_ms,
                    "校验和": f"0x{chk:X}",
                    "跳闸出口报警": bool((b0 >> 2) & 1),
                    "BS": bool((b0 >> 1) & 1),
                    "BJ": bool(b0 & 1),
                    "QD24V": bool((b0 >> 4) & 1),
                    "PPM": bool((b0 >> 3) & 1),
                    "校验标志": bool((b0 >> 5) & 1),
                }
            )
            if reset_rb:
                fields["复归回读"] = True
            if qual_alm:
                fields["品质异常监视位"] = True
                anomalies.append("自适应开入板品质异常监视位置位")
            if (b0 >> 2) & 1:
                anomalies.append("跳闸出口报警置位")

    # ---- Type 2: GOOSE 板变化/周期开入 ----
    elif ftype == 2:
        type_name = "GOOSE 板上送开入报文"
        if dlc >= 8:
            b0 = data[0]
            seg = (b0 >> 3) & 0x1F
            goose_alm = bool((b0 >> 2) & 1)
            active_ch: List[int] = []
            for idx in range(14):
                byte_v = data[1 + (idx // 2)]
                nibble = (byte_v >> 4) & 0x0F if (idx % 2 == 1) else (byte_v & 0x0F)
                if nibble & 1:
                    active_ch.append(seg * 14 + idx + 1)
            fields.update(
                {
                    "GOOSE段序号": seg,
                    "GOOSE总告警": goose_alm,
                    "BS": bool((b0 >> 1) & 1),
                    "BJ": bool(b0 & 1),
                    "开入激活": active_ch,
                }
            )
            if goose_alm:
                anomalies.append("GOOSE 总告警置位")

    # ---- Type 3: 老协议 DSP->IO 开出 ----
    elif ftype == 3:
        protocol_ver = "old"
        type_name = "DSP→IO 开出报文（老协议）"
        if dlc >= 8:
            do_active = _active_bits(data, 0, 31, index_base=0)
            do_started = _active_bits(data, 4, 31, index_base=0)
            sig_reset = bool((data[3] >> 7) & 1)
            fields.update(
                {
                    "开出动作": do_active,
                    "经启动动作": do_started,
                    "信号复归": sig_reset,
                }
            )

    # ---- Type 4: DSP->GOOSE 开出 ----
    elif ftype == 4:
        type_name = "DSP→GOOSE 开出报文"
        if dlc >= 8:
            seg = (data[0] >> 3) & 0x1F
            quality = bool((data[0] >> 2) & 1)
            do_active = _active_bits(data, 1, 56, index_base=seg * 56)
            fields.update({"GOOSE段序号": seg, "开出品质": quality, "开出动作": do_active})

    # ---- Type 5: 板件错误信息（含 Page 26 MCU 告警 50~63） ----
    elif ftype == 5:
        type_name = "板件错误信息报文"
        std_errs = _active_bits(data, 0, min(32, dlc * 8), index_base=0)
        mcu_errs: List[str] = []
        if dlc >= 8:
            for bit_no, label in _MCU_ERROR_BITS.items():
                byte_idx = bit_no // 8
                bit_idx = bit_no % 8
                if byte_idx < dlc and ((data[byte_idx] >> bit_idx) & 1):
                    mcu_errs.append(f"错误{bit_no}:{label}")
        fields["标准错误位"] = std_errs
        if mcu_errs:
            fields["MCU告警项"] = mcu_errs
            anomalies.append("MCU告警: " + "、".join(mcu_errs))
        elif std_errs:
            anomalies.append(f"板件上报错误位: {std_errs}")
        else:
            anomalies.append(f"板件上报错误信息 (data={' '.join(f'{x:02X}' for x in data)})")

    # ---- Type 6: 启动探测 / 对时模式 / AI通道配置 / 板件名称版本 ----
    elif ftype == 6:
        if direction == "uplink" and _is_printable_board_name(data):
            type_name = "IO 板件名称与版本信息"
            name_str = bytes(data[:5]).rstrip(b"\x00").decode("ascii", errors="replace")
            ver_num = _u16_le(data, 6)
            fields["板件名称"] = name_str
            fields["程序版本"] = f"v{ver_num >> 8}.{ver_num & 0xFF:02d} (0x{ver_num:04X})"
        elif dlc == 0:
            type_name = "IO 板启动探测报文"
        elif data[0] == 1:
            sub_type = 1
            type_name = "对时模式配置报文"
            sync_mode = data[1] if dlc >= 2 else None
            proto_flag = (data[2] & 0x03) if dlc >= 4 else 0
            protocol_ver = "new" if proto_flag != 0 else "old"
            fields["对时模式"] = sync_mode
            fields["协议标志"] = proto_flag
            if dlc >= 4:
                fields["校验字节"] = f"0x{data[-1]:02X}"
        elif data[0] == 2:
            sub_type = 2
            type_name = "直流采样/AI 通道模式配置"
            curr_ch = _active_bits(data, 1, min(32, max(0, dlc - 1) * 8), index_base=1)
            fields["电流型通道"] = curr_ch
        else:
            type_name = "IO 板配置/版本报文"

    # ---- Type 7: 光强 / 直流采集 / 模拟量参数与 DAC 输出 ----
    elif ftype == 7:
        sub_type = data[0] if dlc >= 1 else None
        if sub_type == 0:
            type_name = "模拟量板参数读取/上送"
            if dlc >= 8:
                fields.update(
                    {
                        "通道号": data[1],
                        "K参数": _u16_le(data, 2),
                        "b参数": _u16_le(data, 4),
                        "参数类型": "I" if (data[6] & 1) else "U",
                        "结束标志": data[7],
                    }
                )
        elif sub_type == 1:
            type_name = "光端机光强(CH1~3) / 参数设置"
            if dlc >= 8:
                fields.update(
                    {
                        "HDLC指示": data[1] & 0x0F,
                        "CH1光强": _u16_le(data, 2),
                        "CH2光强": _u16_le(data, 4),
                        "CH3光强": _u16_le(data, 6),
                    }
                )
        elif sub_type == 2:
            if direction == "downlink" and dlc >= 8:
                type_name = "DAC 模拟量输出 (RP2102/7302)"
                fields.update(
                    {
                        "电流DAC1": _u16_le(data, 1),
                        "电压DAC2": _u16_le(data, 3),
                        "Out1类型": data[7] & 0x03,
                        "Out2类型": (data[7] >> 2) & 0x03,
                    }
                )
            else:
                type_name = "光端机光强(CH4)"
                if dlc >= 4:
                    fields.update({"HDLC指示": data[1] & 0x0F, "CH4光强": _u16_le(data, 2)})
        elif sub_type in (3, 4):
            if direction == "downlink" and sub_type == 4 and dlc >= 3:
                type_name = "交流励磁 RPA442 DAC 类型配置"
                ch_types = {}
                tmap = {0: "无", 1: "U", 2: "I"}
                for idx in range(4):
                    ch_types[f"CH{idx + 1}"] = tmap.get((data[1] >> (idx * 2)) & 0x03, "?")
                    ch_types[f"CH{idx + 5}"] = tmap.get((data[2] >> (idx * 2)) & 0x03, "?")
                fields["通道类型"] = ch_types
            else:
                type_name = f"直流采集量上送 (子类型 {sub_type})"
                if dlc >= 8:
                    b1 = data[1]
                    ref_alm = bool(b1 & 1)
                    coef_err = bool((b1 >> 1) & 1)
                    opt_flg = bool((b1 >> 7) & 1)
                    base_ch = 1 if sub_type == 3 else 4
                    fields.update(
                        {
                            f"CH{base_ch}": _i16_le(data, 2),
                            f"CH{base_ch + 1}": _i16_le(data, 4),
                            f"CH{base_ch + 2}": _i16_le(data, 6),
                            "optial_flg": opt_flg,
                        }
                    )
                    if ref_alm:
                        anomalies.append("直流采集参考电压异常报警")
                    if coef_err:
                        anomalies.append("直流采集修正系数读写出错")
        elif sub_type == 6:
            type_name = "RPA442 AO 板参数上送"
            if dlc >= 8:
                fields.update(
                    {
                        "通道号": data[1],
                        "K参数": _u16_le(data, 2),
                        "b参数": _u16_le(data, 4),
                        "参数类型": "I" if (data[6] & 1) else "U",
                        "CRC": f"0x{data[7]:02X}",
                    }
                )
        else:
            type_name = f"光强/模拟量报文 (子类型 {sub_type})"

    # ---- Type 8: 非智能板配置信息 ----
    elif ftype == 8:
        type_name = "非智能板配置信息"
        if dlc >= 2:
            fields["帧序号/总数"] = f"{(data[0] >> 4) & 0x0F}/{data[0] & 0x0F}"
            if dlc >= 8:
                fields["板卡地址列表"] = data[2:8]

    # ---- Type 9: 非智能板采集内容 ----
    elif ftype == 9:
        type_name = "非智能板采集内容"
        if dlc >= 8:
            ms = ((cycle_seq & 0x03) << 8) | data[1]
            fields["帧序号/总数"] = f"{(data[0] >> 4) & 0x0F}/{data[0] & 0x0F}"
            fields["Ms"] = ms
            fields["板卡0~5回读"] = [f"0x{b:02X}" for b in data[2:8]]

    # ---- Type 10: 下行=新协议开出 / 上行=程序时间与CRC ----
    elif ftype == 10:
        if direction == "downlink":
            protocol_ver = "new"
            type_name = "DSP→IO 开出报文（新协议）"
            if dlc >= 8:
                do_active = _active_bits(data, 0, 24, index_base=0)
                do_started = _active_bits(data, 3, 24, index_base=0)
                seq = data[6] & 0x03
                chk_pos = data[7] & 0x0F
                chk_neg = (data[7] >> 4) & 0x0F
                chk_ok = chk_neg == ((~chk_pos) & 0x0F)
                fields.update(
                    {
                        "开出动作": do_active,
                        "经启动动作": do_started,
                        "报文序号": seq,
                        "校验正码": f"0x{chk_pos:X}",
                        "校验反码": f"0x{chk_neg:X}",
                        "校验一致": chk_ok,
                    }
                )
                if not chk_ok:
                    anomalies.append(
                        f"新协议开出校验正反码不匹配 (正=0x{chk_pos:X}, 反=0x{chk_neg:X})"
                    )
        else:
            type_name = "IO 板程序时间与 CRC"
            if dlc >= 7:
                fields.update(
                    {
                        "程序时间": f"0x{_u32_le(data, 0):08X}",
                        "CRC": f"0x{_u16_le(data, 4):04X}",
                        "时钟模式镜像": data[6],
                    }
                )

    # ---- Type 11: GOOSE 控制块信息 ----
    elif ftype == 11:
        type_name = "GOOSE 控制块信息"
        if dlc >= 1:
            fields["接收控制块个数"] = data[0]

    # ---- Type 12: GOOSE 温湿度信息（2 个 float32） ----
    elif ftype == 12:
        type_name = "GOOSE 温湿度信息"
        if dlc >= 8:
            fields["OUT1(温度)"] = _f32_le(data, 0)
            fields["OUT2(湿度)"] = _f32_le(data, 4)

    # ---- Type 13: SV 控制块内容 ----
    elif ftype == 13:
        type_name = "SV 控制块内容"
        if dlc >= 1:
            fields["SV接收控制块个数"] = data[0]

    # ---- Type 14: 新协议 IO 开入（45~180点） / 老 GOOSE SOE ----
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
            fields.update(
                {
                    "开入激活": di_active,
                    "多帧序号": seq,
                    "Ms": ms,
                    "校验码": f"0x{chk:X}",
                    "跳闸出口报警": bool((b0 >> 2) & 1),
                    "BS": bool((b0 >> 1) & 1),
                    "BJ": bool(b0 & 1),
                }
            )
            if (b0 >> 2) & 1:
                anomalies.append("新协议开入跳闸出口报警置位")

    # ---- Type 15: 单板测试 ----
    elif ftype == 15:
        type_name = "单板测试报文"

    return {
        "bus_type": "DSPCAN",
        "direction": direction,
        "frame_type": ftype,
        "sub_type": sub_type,
        "type_name": type_name,
        "protocol_ver": protocol_ver,
        "board_addr": board_addr,
        "src_addr": src_addr,
        "dst_addr": dst_addr,
        "priority": priority,
        "board_type": board_type,
        "cycle_seq": cycle_seq,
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
            "board_addr": int(frame.get("id", 0)) & 0xFF,
            "src_addr": 0,
            "dst_addr": 0,
            "priority": 0,
            "board_type": 0,
            "cycle_seq": 0,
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
        "源→目的": f"{src_addr}→{dst_addr}",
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
            di_bytes = dlc - 12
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
        "src_addr": src_addr,
        "dst_addr": dst_addr,
        "priority": 0,
        "board_type": 0,
        "cycle_seq": 0,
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
    sample_limit: int = 30,
) -> Dict[str, Any]:
    """对一批 CAN 帧执行私有协议统计与异常诊断。"""
    cfg = id_map or IdMapConfig()
    total = 0
    ver_counts: Dict[str, int] = {"new": 0, "old": 0, "compat": 0, "unknown": 0}
    prio_counts: Dict[int, int] = {0: 0, 1: 0, 2: 0, 3: 0}
    type_stats: Dict[Tuple[str, Any, Any, str], Dict[str, Any]] = {}
    board_stats: Dict[int, Dict[str, Any]] = {}
    seq_tracker: Dict[Tuple[int, Any], int] = {}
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
        p = int(dec.get("priority", 0))
        prio_counts[p] = prio_counts.get(p, 0) + 1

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
                "change_events": 0,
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

        # 追踪循环序列号变化（CAN_DSP 1.09: 有内容变化则 cycle_seq 递增）
        addr = int(dec["board_addr"])
        skey = (addr, dec["frame_type"])
        cseq = int(dec.get("cycle_seq", 0))
        if skey in seq_tracker and seq_tracker[skey] != cseq:
            ts_entry["change_events"] += 1
        seq_tracker[skey] = cseq

        # 按板卡地址统计
        b_entry = board_stats.get(addr)
        if b_entry is None:
            b_entry = {
                "board_addr": addr,
                "board_name": None,
                "board_version": None,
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
        if fields.get("板件名称"):
            b_entry["board_name"] = fields["板件名称"]
        if fields.get("程序版本"):
            b_entry["board_version"] = fields["程序版本"]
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
                        "id_hex": f.get("id_hex") or f"0x{int(f.get('id', 0)):08X}",
                        "board_addr": addr,
                        "type_name": dec["type_name"],
                        "issues": dec["anomalies"],
                    }
                )

        if len(decoded_samples) < sample_limit:
            decoded_samples.append(
                {
                    "timestamp": ts,
                    "id_hex": f.get("id_hex") or f"0x{int(f.get('id', 0)):08X}",
                    "data": f.get("data", ""),
                    "board_addr": addr,
                    "src_addr": dec["src_addr"],
                    "dst_addr": dec["dst_addr"],
                    "priority": p,
                    "cycle_seq": cseq,
                    "direction": dec["direction"],
                    "protocol_ver": ver,
                    "type_name": dec["type_name"],
                    "fields": fields,
                    "anomalies": dec["anomalies"],
                }
            )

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
                "board_name": b["board_name"],
                "board_version": b["board_version"],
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
                "change_events": entry["change_events"],
                "ratio_pct": round((entry["count"] / total) * 100.0, 1) if total else 0.0,
                "avg_period_ms": avg_period,
            }
        )

    duration_s = round(last_ts - first_ts, 3) if (first_ts and last_ts and last_ts >= first_ts) else 0.0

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
                f"注意：插件地址 {mixed_boards} 同时检测到新协议与老协议报文，请核查对时/复位协商标志。"
            )
        if anomaly_list:
            diagnostics.append(f"共检出 {len(anomaly_list)} 条异常/校验告警，请优先检查校验码与错误帧。")
        else:
            diagnostics.append("未检出校验码错误、总线错误帧、品质异常或跳闸出口报警。")

    return {
        "summary": {
            "total_frames": total,
            "duration_s": duration_s,
            "bus_mode": bus_mode,
            "protocol_counts": ver_counts,
            "priority_counts": prio_counts,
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
