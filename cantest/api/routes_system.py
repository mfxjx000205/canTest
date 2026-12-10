"""系统级接口：健康检查、后端与通道枚举。"""

from __future__ import annotations

import os
import platform
import time
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Query

from .. import __version__
from ..backends import BACKEND_CAPS, available_backends, default_interface, list_channels, probe
from ..hub import FrameHub
from ..manager import BusManager
from ..models import BusStats
from .common import get_hub, get_manager, ok

router = APIRouter(tags=["system"])


@router.get("/health", summary="健康检查")
def health(hub: FrameHub = Depends(get_hub)) -> Dict[str, Any]:
    return ok(
        {
            "status": "ok",
            "version": __version__,
            "server_time": time.time(),
            "ws_subscribers": hub.total_subscribers(),
        }
    )


@router.get("/info", summary="运行环境与服务信息")
def info(manager: BusManager = Depends(get_manager)) -> Dict[str, Any]:
    import can

    from .. import clock

    return ok(
        {
            "version": __version__,
            "python": platform.python_version(),
            "platform": platform.system(),
            "python_can": can.__version__,
            "default_interface": default_interface(),
            "open_buses": len(manager.list()),
            "capabilities": BACKEND_CAPS,
            # 帧时间戳实际用哪个时钟、能分到多细。Python 3.10/Windows 的
            # time.time() 只有 15.6 ms，这项会如实报出来。
            "clock": clock.describe(),
        }
    )


@router.get("/interfaces", summary="列出可用后端及其能力")
def interfaces() -> Dict[str, Any]:
    return ok(available_backends())


@router.get("/channels", summary="枚举通道")
def channels(
    interface: Optional[str] = Query(default=None, description="留空则用默认后端"),
) -> Dict[str, Any]:
    return ok({"interface": interface or default_interface(), "channels": list_channels(interface)})


@router.get("/probe", summary="硬件自检（DLL / 通道 / 驱动）")
def hardware_probe() -> Dict[str, Any]:
    return ok(probe())


@router.get("/stats", summary="所有会话的统计汇总")
def all_stats(manager: BusManager = Depends(get_manager)) -> Dict[str, Any]:
    items: List[Dict[str, Any]] = []
    for session in manager.list():
        stats: BusStats = session.snapshot_stats()
        items.append(
            {
                "id": session.id,
                "interface": session.interface,
                "channel": session.channel,
                "state": session.state(),
                "stats": stats.model_dump(),
            }
        )
    return ok({"count": len(items), "items": items})


@router.get("/recordings", summary="列出录制目录里的文件")
def list_recordings(
    limit: int = Query(default=200, ge=1, le=2000),
) -> Dict[str, Any]:
    """给前端「选一个文件回放」用。

    只读录制目录、不递归，避免变成一个能列举任意路径的接口。
    """
    from ..recorder import RECORD_DIR

    items: List[Dict[str, Any]] = []
    if os.path.isdir(RECORD_DIR):
        for name in os.listdir(RECORD_DIR):
            full = os.path.join(RECORD_DIR, name)
            if not os.path.isfile(full):
                continue
            try:
                st = os.stat(full)
            except OSError:
                continue
            items.append(
                {
                    "name": name,
                    "path": full,
                    "size": st.st_size,
                    "mtime": st.st_mtime,
                }
            )
    items.sort(key=lambda item: item["mtime"], reverse=True)
    return ok({"dir": RECORD_DIR, "count": len(items), "files": items[:limit]})


# 回放窗口一次最多扫这么多帧，防止几百 MB 的 asc 文件把请求拖死
_SCAN_CAP = 200_000


@router.get("/recordings/frames", summary="读取录制文件里的帧（回放窗口用）")
def recording_frames(
    path: str = Query(..., description="录制文件路径，与回放接口同一个 path"),
    offset: int = Query(default=0, ge=0, description="跳过前面多少个匹配帧"),
    limit: int = Query(default=2000, ge=1, le=20000),
    bit_start: Optional[int] = Query(default=None, ge=0, le=63),
    bit_end: Optional[int] = Query(default=None, ge=0, le=63),
    bit_value: Optional[str] = Query(
        default=None, description="十六进制，不用写 0x"
    ),
    bit_target: str = Query(default="data", pattern="^(data|id)$"),
) -> Dict[str, Any]:
    """把一个录制文件解析成帧列表，供回放窗口直接展示。

    用法和回放一致（``path`` 就是 ``POST /buses/{id}/replay`` 的那个 path），
    区别只是这里不往总线上发，只把内容读出来。``offset`` + ``limit`` 分页，
    前端「加载更多」从这里取。
    """
    from ..models import Frame
    from ..recorder import iter_frames
    from .common import build_bit_field

    bits = build_bit_field(bit_start, bit_end, bit_value, bit_target)

    total = 0
    matched = 0
    picked: List[Dict[str, Any]] = []
    for msg in iter_frames(path):
        total += 1
        if total > _SCAN_CAP:
            break
        if bits is not None and not bits.matches(msg):
            continue
        matched += 1
        if matched <= offset:
            continue
        if len(picked) < limit:
            picked.append(Frame.from_message(msg).model_dump())

    return ok(
        {
            "path": path,
            "total": total,
            "matched": matched,
            "offset": offset,
            "limit": limit,
            "returned": len(picked),
            # 扫描到上限就停：不是整个文件都读过了，前端要提示用户别当成全部
            "truncated": total > _SCAN_CAP,
            "frames": picked,
        }
    )

