from threading import BoundedSemaphore

from fastapi import HTTPException

# Each slot covers the whole response, including streamed queries.
_slots = BoundedSemaphore(4)


def reserve_capacity():
    if not _slots.acquire(blocking=False):
        raise HTTPException(
            429, "查询或导出正在排队，请稍后重试。", headers={"Retry-After": "2"}
        )
    try:
        yield
    finally:
        _slots.release()
