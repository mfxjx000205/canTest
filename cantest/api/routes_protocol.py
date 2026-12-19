"""私有协议解析统计与独立 AI 分析接口。"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional

import httpx
from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from ..errors import BadRequest
from ..manager import BusManager
from ..models import Frame
from ..protocol import IdMapConfig, analyze_frames
from .common import get_manager, ok

router = APIRouter(prefix="/protocol", tags=["protocol"])


class IdMapPayload(BaseModel):
    type_start: int = Field(default=4, ge=0, le=28)
    type_end: int = Field(default=7, ge=0, le=28)
    addr_start: int = Field(default=16, ge=0, le=28)
    addr_end: int = Field(default=23, ge=0, le=28)
    dst_start: int = Field(default=8, ge=0, le=28)
    dst_end: int = Field(default=15, ge=0, le=28)
    prio_start: int = Field(default=27, ge=0, le=28)
    prio_end: int = Field(default=28, ge=0, le=28)
    btype_start: int = Field(default=24, ge=0, le=28)
    btype_end: int = Field(default=26, ge=0, le=28)
    seq_start: int = Field(default=0, ge=0, le=28)
    seq_end: int = Field(default=3, ge=0, le=28)
    direction_mode: str = Field(default="auto", pattern="^(auto|bit|uplink|downlink)$")
    dir_bit: int = Field(default=28, ge=0, le=28)
    dir_uplink_val: int = Field(default=1, ge=0, le=1)


class ProtocolAnalyzeRequest(BaseModel):
    bus_id: Optional[str] = Field(default=None, description="从指定活动会话缓冲取帧")
    recording_path: Optional[str] = Field(default=None, description="从指定录波文件取帧")
    frames: Optional[List[Dict[str, Any]]] = Field(default=None, description="直接传入帧数组")
    since: Optional[float] = Field(default=None, description="起始时间戳（仅 bus_id 有效，用于录波区间分析）")
    until: Optional[float] = Field(default=None, description="结束时间戳（仅 bus_id 有效，用于录波区间分析）")
    limit: int = Field(default=50000, ge=1, le=200000, description="最多分析多少帧")
    bus_mode: str = Field(default="auto", pattern="^(auto|dspcan|cpucan)$")
    id_map: IdMapPayload = Field(default_factory=IdMapPayload)


class AiAnalyzeRequest(BaseModel):
    analysis: Dict[str, Any] = Field(..., description="私有协议统计分析结果（/protocol/analyze 的 data）")
    prompt: str = Field(
        default="请基于 NSD500V/NSD500M 智能 IO 板新老兼容协议，对本次 CAN 统计结果进行深度诊断，指出新老协议混发风险、校验异常、板卡状态与优化建议。",
        description="分析指令或提问",
    )
    api_url: Optional[str] = Field(
        default=None,
        description="OpenAI 兼容 Chat Completions 接口地址（留空则读取环境变量 CANTEST_AI_URL）",
    )
    api_key: Optional[str] = Field(
        default=None,
        description="API Key（留空则读取环境变量 CANTEST_AI_KEY）",
    )
    model: Optional[str] = Field(
        default=None,
        description="模型名称（留空则读取环境变量 CANTEST_AI_MODEL）",
    )
    offline_only: bool = Field(
        default=False,
        description="true 时仅执行本地内置规则诊断，不发起外部 AI 请求",
    )


_SYSTEM_PROMPT = (
    "你是变电测控装置（NSD500V/NSD500M）CAN 总线与智能 IO 板协议分析专家。"
    "DSPCAN 采用 29 位扩展标识符：Bit28..27 优先级(0=出口/1=错误/2=变化/3=周期)，Bit26..24 板卡类型，"
    "Bit23..16 源地址，Bit15..8 目的地址，Bit7..4 帧类型(0..15)，Bit3..0 变化发送循环序列号。"
    "当前现场同时运行老协议（CAN_DSP 1.09 / 开入 Type=1 / 开出 Type=3 / 老 CPUCAN SOE 子类型 2,3）"
    "与新协议扩容版（V0.10 / 开入 Type=14 支持 45~180 点 / 开出 Type=10 带正反校验码 / 新 CPUCAN SOE 子类型 7,8 带和校验）。"
    "请根据输入的统计 JSON 数据，输出简洁、工程化、可执行的中文诊断结论，重点关注：\n"
    "1. 新老协议并行兼容状态、同插件混发冲突及板件名称/版本；\n"
    "2. 校验码正反码错误、MCU 告警（电源/DAC/FPGA/STALL）、品质异常、总线错误帧与跳闸出口报警；\n"
    "3. 各板卡活跃开入/开出状态、优先级分布、变化循环序列号与通信周期稳定性；\n"
    "4. 下一步排查或测试建议。"
)


def _offline_ai_report(analysis: Dict[str, Any], prompt: str) -> str:
    summary = analysis.get("summary") or {}
    counts = summary.get("protocol_counts") or {}
    boards = analysis.get("boards") or []
    anomalies = analysis.get("anomalies") or []
    types = analysis.get("message_types") or []
    diagnostics = analysis.get("diagnostics") or []

    lines: List[str] = [
        "### 离线规则诊断报告（未接入外部大模型）",
        f"- **分析目标**：{prompt}",
        f"- **总帧数**：{summary.get('total_frames', 0)} 帧（时长 {summary.get('duration_s', 0)} s，模式 {summary.get('bus_mode', 'dspcan')}）",
        f"- **协议构成**：新协议 `{counts.get('new', 0)}` / 老协议 `{counts.get('old', 0)}` / 通用兼容 `{counts.get('compat', 0)}` / 未识别 `{counts.get('unknown', 0)}`",
        "",
        "#### 1. 核心诊断结论",
    ]
    for item in diagnostics:
        lines.append(f"- {item}")

    if boards:
        lines.append("")
        lines.append("#### 2. 板卡级状态摘要")
        for b in boards[:12]:
            vers = "/".join(b.get("versions") or [])
            mix_tag = " **[新老混发]**" if b.get("mixed_protocol") else ""
            caps = ",".join(b.get("capabilities") or []) or "未上报"
            lines.append(
                f"- 板卡 `{b['board_addr']}`：共 {b['frames']} 帧，协议 `{vers}`{mix_tag}，"
                f"属性 `{caps}`，活跃开入 {b['active_di_count']} 路 / 开出 {b['active_do_count']} 路，"
                f"异常 {b['anomalies']} 条"
            )

    if types:
        lines.append("")
        lines.append("#### 3. 高频报文分布（Top 5）")
        for t in types[:5]:
            period = f"{t['avg_period_ms']} ms" if t.get("avg_period_ms") is not None else "—"
            lines.append(
                f"- `{t['type_name']}`（{t['protocol_ver']} / {t['direction']}）："
                f"{t['count']} 帧（{t['ratio_pct']}%），平均周期 {period}"
            )

    if anomalies:
        lines.append("")
        lines.append("#### 4. 异常告警详情（前 10 条）")
        for a in anomalies[:10]:
            lines.append(
                f"- `{a['id_hex']}` 板卡 {a['board_addr']} [{a['type_name']}]：{'；'.join(a.get('issues') or [])}"
            )

    lines.append("")
    lines.append("> 提示：在下方配置任意 OpenAI 兼容接口（或服务端环境变量 `CANTEST_AI_URL` / `CANTEST_AI_KEY` / `CANTEST_AI_MODEL`）即可一键切换至在线大模型深度分析。")
    return "\n".join(lines)


@router.post("/analyze", summary="按私有协议统计分析 CAN 帧（兼容新老协议）")
def protocol_analyze(
    req: ProtocolAnalyzeRequest,
    manager: BusManager = Depends(get_manager),
) -> Dict[str, Any]:
    id_map = IdMapConfig(
        type_start=req.id_map.type_start,
        type_end=req.id_map.type_end,
        addr_start=req.id_map.addr_start,
        addr_end=req.id_map.addr_end,
        dst_start=req.id_map.dst_start,
        dst_end=req.id_map.dst_end,
        prio_start=req.id_map.prio_start,
        prio_end=req.id_map.prio_end,
        btype_start=req.id_map.btype_start,
        btype_end=req.id_map.btype_end,
        seq_start=req.id_map.seq_start,
        seq_end=req.id_map.seq_end,
        direction_mode=req.id_map.direction_mode,
        dir_bit=req.id_map.dir_bit,
        dir_uplink_val=req.id_map.dir_uplink_val,
    )

    source = "frames"
    frame_dicts: List[Dict[str, Any]] = []

    if req.recording_path:
        from ..recorder import iter_frames

        source = f"recording:{req.recording_path}"
        for msg in iter_frames(req.recording_path):
            frame_dicts.append(Frame.from_message(msg).model_dump())
            if len(frame_dicts) >= req.limit:
                break
    elif req.bus_id:
        source = f"bus:{req.bus_id}"
        session = manager.get(req.bus_id)
        messages, _ = session.history_page(req.limit, None, req.since, req.until)
        frame_dicts = [Frame.from_message(msg).model_dump() for msg in messages]
    elif req.frames is not None:
        source = "inline"
        frame_dicts = req.frames[: req.limit]
    else:
        raise BadRequest("请指定 bus_id、recording_path 或 frames 之一作为分析数据源")

    result = analyze_frames(frame_dicts, bus_mode=req.bus_mode, id_map=id_map)
    result["source"] = source
    return ok(result)


@router.get("/ai-config", summary="查询服务端预置 AI 接口状态（不泄露密钥）")
def ai_config_status() -> Dict[str, Any]:
    url = os.environ.get("CANTEST_AI_URL", "").strip()
    model = os.environ.get("CANTEST_AI_MODEL", "").strip()
    has_key = bool(os.environ.get("CANTEST_AI_KEY", "").strip())
    return ok(
        {
            "server_configured": bool(url),
            "default_url": url,
            "default_model": model,
            "has_server_key": has_key,
        }
    )


@router.post("/ai-analyze", summary="独立 AI 协议分析（支持外部 OpenAI 兼容接口或离线规则诊断）")
def protocol_ai_analyze(req: AiAnalyzeRequest) -> Dict[str, Any]:
    api_url = (req.api_url or os.environ.get("CANTEST_AI_URL") or "").strip()
    api_key = (req.api_key or os.environ.get("CANTEST_AI_KEY") or "").strip()
    model = (req.model or os.environ.get("CANTEST_AI_MODEL") or "gpt-4o-mini").strip()

    if req.offline_only or not api_url:
        return ok(
            {
                "mode": "offline",
                "model": "builtin-rules",
                "content": _offline_ai_report(req.analysis, req.prompt),
            }
        )

    # 裁剪发送给大模型的上下文大小，避免 token 爆炸
    compact = {
        "summary": req.analysis.get("summary"),
        "diagnostics": req.analysis.get("diagnostics"),
        "message_types": (req.analysis.get("message_types") or [])[:20],
        "boards": (req.analysis.get("boards") or [])[:16],
        "anomalies": (req.analysis.get("anomalies") or [])[:20],
        "samples": (req.analysis.get("samples") or [])[:12],
    }

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    body = {
        "model": model,
        "temperature": 0.2,
        "messages": [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    f"{req.prompt}\n\n"
                    "以下是 CAN 私有协议统计与解析结果 JSON：\n"
                    f"```json\n{json.dumps(compact, ensure_ascii=False, indent=2)}\n```"
                ),
            },
        ],
    }

    try:
        with httpx.Client(timeout=45.0) as client:
            resp = client.post(api_url, headers=headers, json=body)
    except Exception as exc:
        raise BadRequest(f"AI 接口请求失败：{exc}") from exc

    if resp.status_code >= 400:
        snippet = resp.text[:300]
        raise BadRequest(f"AI 接口返回 HTTP {resp.status_code}：{snippet}")

    try:
        data = resp.json()
        content = data["choices"][0]["message"]["content"]
    except Exception as exc:
        raise BadRequest(f"AI 响应解析失败（需 OpenAI 兼容格式）：{exc}") from exc

    return ok({"mode": "remote", "model": model, "content": content})
