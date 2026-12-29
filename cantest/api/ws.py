"""WebSocket 实时帧流。

    ws://127.0.0.1:8700/api/v1/ws/buses/{bus_id}?can_id=0x181&id_mask=0x7FF

订阅时可直接带 ID / 数据 / 帧类别过滤条件，服务端在推流前就过滤掉无关帧，省带宽。

帧类别过滤（对应「过滤」选项卡的两类开关，只作用在这条订阅上，不改会话）：

- ``only_extended=1``：只看扩展帧（滤掉标准帧）
- ``only_valid=1``：只看正常帧（滤掉错误帧）

两者都不给 = 全收。会话自己的分类过滤（``PUT /buses/{id}/frame-filter``）是
另一种用法：它作用在**收帧入口**，被挡掉的帧根本不进缓冲，所有客户端都看不到。

客户端发送 ``ping`` 会收到 ``pong``，用于保活探测。
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import Any, Dict, Optional

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect

from ..errors import CanTestError
from ..frame import FrameMatcher, parse_data
from ..hub import FrameHub
from ..manager import BusManager
from ..models import FrameFilter

router = APIRouter(tags=["websocket"])


def _class_spec_for(only_extended: bool, only_valid: bool) -> Optional[FrameFilter]:
    """把 WS 的两个「只看…」参数翻译成 ``FrameFilter``。

    方向很容易搞反，所以单独抽出来并有测试钉住：

    - ``only_extended``（只看扩展帧）= **滤掉**标准帧 = ``is_extended_id=False``
    - ``only_valid``（只看正常帧）= **滤掉**错误帧 = ``is_error_frame=True``
    - 两个都不给 = ``None``（不过滤）

    ``FrameFilter`` 的字段语义是「滤掉这一类的某个值」，比如
    ``is_extended_id=True`` 是「滤掉扩展帧」；而 WS 参数说的是「**只看**」，
    所以翻译时必须取反——这也是为什么这里不直接拿参数去构造模型。
    """
    if not only_extended and not only_valid:
        return None
    return FrameFilter(
        is_extended_id=False if only_extended else None,
        is_error_frame=True if only_valid else None,
    )


@router.websocket("/ws/buses/{bus_id}")
async def ws_frames(
    websocket: WebSocket,
    bus_id: str,
    can_id: Optional[int] = Query(default=None, description="只看这个 ID"),
    id_mask: Optional[int] = Query(default=None, description="ID 掩码，用于位段匹配"),
    data: Optional[str] = Query(default=None, description="数据前缀（hex），如 1122"),
    only_extended: bool = Query(default=False, description="只看扩展帧（滤掉标准帧）"),
    only_valid: bool = Query(default=False, description="只看正常帧（滤掉错误帧）"),
) -> None:
    await websocket.accept()

    manager: BusManager = websocket.app.state.manager
    hub: FrameHub = websocket.app.state.hub

    try:
        session = manager.get(bus_id)
    except CanTestError as exc:
        await websocket.send_json({"ok": False, "error": exc.to_payload()})
        await websocket.close(code=4404)
        return

    try:
        pattern = parse_data(data) if data else None
    except ValueError:
        await websocket.send_json(
            {"ok": False, "error": {"code": "bad_request", "message": "data 参数不是合法十六进制"}}
        )
        await websocket.close(code=4400)
        return

    matcher = (
        FrameMatcher(can_id=can_id, id_mask=id_mask, data=pattern)
        if (can_id is not None or pattern is not None)
        else None
    )

    # 显示层的类别过滤：只影响推给这个订阅者的帧，不动会话的收帧入口
    class_spec = _class_spec_for(only_extended, only_valid)

    def _predicate(frame: Dict[str, Any]) -> bool:
        return class_spec.allows_flags(
            bool(frame.get("is_extended_id")), bool(frame.get("is_error_frame"))
        )

    queue = hub.subscribe(bus_id, matcher, _predicate if class_spec is not None else None)

    await websocket.send_json(
        {
            "ok": True,
            "data": {
                "type": "hello",
                "bus_id": bus_id,
                "channel": session.channel,
                "state": session.state(),
                "filter": {
                    "can_id": can_id,
                    "id_mask": id_mask,
                    "data": data,
                    "only_extended": only_extended,
                    "only_valid": only_valid,
                },
                "server_time": time.time(),
            },
        }
    )

    async def sender() -> None:
        while True:
            if session.closed:
                await websocket.send_json({"ok": True, "data": {"type": "bus_closed"}})
                return
            try:
                item = await asyncio.wait_for(queue.get(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            await websocket.send_json({"ok": True, "data": item})

    async def receiver() -> None:
        while True:
            text = await websocket.receive_text()
            if text.strip().lower() in ("ping", '{"type":"ping"}'):
                await websocket.send_json(
                    {"ok": True, "data": {"type": "pong", "ts": time.time()}}
                )

    sender_task = asyncio.create_task(sender())
    receiver_task = asyncio.create_task(receiver())
    try:
        await asyncio.wait(
            {sender_task, receiver_task}, return_when=asyncio.FIRST_COMPLETED
        )
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        for task in (sender_task, receiver_task):
            task.cancel()
        for task in (sender_task, receiver_task):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        hub.unsubscribe(bus_id, queue)
        with contextlib.suppress(Exception):
            await websocket.close()
