"""总线生命周期与状态接口。"""

from __future__ import annotations

from typing import Any, Dict, List

from fastapi import APIRouter, Body, Depends

from ..manager import BusManager
from ..models import BusConfig, FilterSpec, FrameFilter, FrameFilterRequest
from .common import get_manager, ok

router = APIRouter(prefix="/buses", tags=["bus"])


@router.post("", summary="打开一条 CAN 通道")
def open_bus(config: BusConfig, manager: BusManager = Depends(get_manager)) -> Dict[str, Any]:
    session = manager.open(config)
    return ok(session.info())


@router.get("", summary="列出所有已打开的会话")
def list_buses(manager: BusManager = Depends(get_manager)) -> Dict[str, Any]:
    return ok([session.info() for session in manager.list()])


@router.get("/{bus_id}", summary="会话详情")
def get_bus(bus_id: str, manager: BusManager = Depends(get_manager)) -> Dict[str, Any]:
    return ok(manager.get(bus_id).info())


@router.delete("/{bus_id}", summary="关闭会话")
def close_bus(bus_id: str, manager: BusManager = Depends(get_manager)) -> Dict[str, Any]:
    manager.close(bus_id)
    return ok({"closed": bus_id})


@router.get("/{bus_id}/stats", summary="实时统计与总线负载")
def bus_stats(bus_id: str, manager: BusManager = Depends(get_manager)) -> Dict[str, Any]:
    session = manager.get(bus_id)
    return ok(
        {
            "id": session.id,
            "state": session.state(),
            "stats": session.snapshot_stats(),
            "cyclic_tasks": sum(1 for t in session.cyclic_tasks() if t.running),
            "recording": session.record_info(),
            "buffer": session.buffer_info(),
            "frame_filter": session.frame_filter,
            "dropped_by_filter": session.dropped_by_filter,
        }
    )


@router.post("/{bus_id}/reset", summary="从 Bus-Off / Error-Passive 恢复")
def reset_bus(bus_id: str, manager: BusManager = Depends(get_manager)) -> Dict[str, Any]:
    session = manager.get(bus_id)
    ok_flag = session.reset()
    return ok({"reset": ok_flag, "state": session.state()})


@router.post("/{bus_id}/flush", summary="清空本地历史缓冲")
def flush_bus(bus_id: str, manager: BusManager = Depends(get_manager)) -> Dict[str, Any]:
    session = manager.get(bus_id)
    dropped = session.flush()
    return ok({"dropped": dropped})


@router.get("/{bus_id}/filters", summary="读取当前过滤器")
def get_filters(bus_id: str, manager: BusManager = Depends(get_manager)) -> Dict[str, Any]:
    session = manager.get(bus_id)
    return ok(
        {
            "filters": session.get_filters(),
            "hw_filters_active": session.meta.get("hw_filters", False),
        }
    )


@router.put("/{bus_id}/filters", summary="设置过滤器（硬件过滤 + 软件兜底）")
def set_filters(
    bus_id: str,
    filters: List[FilterSpec] = Body(default_factory=list, embed=True),
    manager: BusManager = Depends(get_manager),
) -> Dict[str, Any]:
    session = manager.get(bus_id)
    hw_ok = session.set_filters(filters)
    return ok({"filters": filters, "hw_filters_active": hw_ok})


@router.delete("/{bus_id}/filters", summary="清除所有过滤器")
def clear_filters(bus_id: str, manager: BusManager = Depends(get_manager)) -> Dict[str, Any]:
    session = manager.get(bus_id)
    hw_ok = session.set_filters([])
    return ok({"filters": [], "hw_filters_active": hw_ok})


# --------------------------------------------------------------------------
# 分类过滤：只想看某类帧（扩展/标准、正常/错误）
# --------------------------------------------------------------------------
@router.get("/{bus_id}/frame-filter", summary="读取分类过滤（滤掉扩展帧 / 标准帧 / 错误帧）")
def get_frame_filter(bus_id: str, manager: BusManager = Depends(get_manager)) -> Dict[str, Any]:
    session = manager.get(bus_id)
    spec = session.frame_filter
    return ok(
        {
            "frame_filter": spec,
            # 说明这一层在哪生效：硬件拿不到「错误帧开关」，扩展/标准又会让硬件过滤
            # 退化成通配，所以两类都在收帧入口做软件过滤
            "applied_at": "software",
            "hw_frame_filter": False,
        }
    )


@router.put("/{bus_id}/frame-filter", summary="设置分类过滤（只对新到达的帧生效）")
def set_frame_filter(
    bus_id: str,
    req: FrameFilterRequest,
    manager: BusManager = Depends(get_manager),
) -> Dict[str, Any]:
    """两种最常见用法的等价写法：

    - **仅扩展帧**（滤掉标准帧）：``{"frame_filter": {"is_extended_id": false}}``
    - **仅正确帧**（滤掉错误帧）：``{"frame_filter": {"is_error_frame": true}}``

    两个都给就是「扩展帧且正确」，即
    ``{"is_extended_id": false, "is_error_frame": true}``。都置空（``{}``）表示不过滤。
    """
    session = manager.get(bus_id)
    applied = session.set_frame_filter(req.frame_filter)
    return ok({"frame_filter": applied, "applied_at": "software", "hw_frame_filter": False})


@router.delete("/{bus_id}/frame-filter", summary="清除分类过滤（恢复接收全部类别）")
def clear_frame_filter(bus_id: str, manager: BusManager = Depends(get_manager)) -> Dict[str, Any]:
    session = manager.get(bus_id)
    applied = session.set_frame_filter(FrameFilter())
    return ok({"frame_filter": applied, "cleared": True})


@router.get("/{bus_id}/buffer", summary="帧缓冲状态（存了多少、换出多少、折叠多少）")
def buffer_info(bus_id: str, manager: BusManager = Depends(get_manager)) -> Dict[str, Any]:
    session = manager.get(bus_id)
    return ok(session.buffer_info())


@router.get("/{bus_id}/capabilities", summary="该会话所走后端的能力")
def capabilities(bus_id: str, manager: BusManager = Depends(get_manager)) -> Dict[str, Any]:
    caps = dict(manager.capabilities(bus_id))
    # 分类过滤一律在软件层做，硬件过滤器只负责 ID / 掩码
    caps["hw_frame_filter"] = False
    caps["infinite_buffer"] = True
    return ok(caps)
