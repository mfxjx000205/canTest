"""API 公共工具：响应信封、依赖注入、请求到匹配器的转换。"""

from __future__ import annotations

import time
from typing import Any, Dict, Optional

from fastapi import Request

from ..bus import BusSession
from ..errors import BadRequest
from ..frame import BitField, FrameMatcher, parse_bit_content, parse_data
from ..hub import FrameHub
from ..manager import BusManager
from ..models import ExpectRequest

__all__ = [
    "ok",
    "get_manager",
    "get_hub",
    "get_session",
    "build_matcher",
    "build_bit_field",
]


def ok(data: Any = None, **extra: Any) -> Dict[str, Any]:
    payload: Dict[str, Any] = {"ok": True, "data": data}
    payload.update(extra)
    return payload


def get_manager(request: Request) -> BusManager:
    return request.app.state.manager


def get_hub(request: Request) -> FrameHub:
    return request.app.state.hub


def get_session(request: Request, bus_id: str) -> BusSession:
    return get_manager(request).get(bus_id)


def build_matcher(req: ExpectRequest) -> FrameMatcher:
    """把 API 的期望条件翻译成内部匹配器。"""
    data = parse_data(req.data) if req.data else None
    data_mask = parse_data(req.data_mask) if req.data_mask else None
    if data_mask is not None and data is None:
        raise BadRequest("data_mask 必须与 data 一起使用")
    if data is not None and data_mask is not None and len(data_mask) != len(data):
        raise BadRequest("data_mask 与 data 长度必须一致")
    return FrameMatcher(
        can_id=req.can_id,
        id_mask=req.id_mask,
        data=data,
        data_mask=data_mask,
        is_extended_id=req.is_extended_id,
        is_fd=req.is_fd,
        bits=req.bits.to_bit_field() if req.bits is not None else None,
    )


def build_bit_field(
    start: Optional[int],
    end: Optional[int],
    value: Optional[str],
    target: str = "data",
) -> Optional[BitField]:
    """把「起始位 / 终止位 / 内容」三个查询参数拼成位段条件。

    三者都不给 → ``None``（不筛选）；给了一部分 → 400 并把缺的那几个点名列出来，
    免得用户以为自己筛成功了其实一半条件被忽略。
    """
    if start is None and end is None and value in (None, ""):
        return None
    missing = [
        name
        for name, item in (("起始位", start), ("终止位", end), ("筛选内容", value))
        if item is None or item == ""
    ]
    if missing:
        raise BadRequest(f"按位筛选缺少：{'、'.join(missing)}（起始位/终止位/内容必须同时给出）")
    try:
        return BitField(
            start=int(start), end=int(end), value=parse_bit_content(value), target=target  # type: ignore[arg-type]
        )
    except (TypeError, ValueError) as exc:
        raise BadRequest(str(exc)) from exc
