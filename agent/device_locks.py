"""语音和定时任务按 HA 物理设备互斥，同一设备的多个实体共用一个锁位。"""
import asyncio
from contextlib import asynccontextmanager


class DeviceLocks:
    def __init__(self):
        self._changed = asyncio.Condition()
        self._active = set()

    def busy(self, owners):
        return not self._active.isdisjoint(owners)

    @asynccontextmanager
    async def hold(self, owners):
        # 一次取得整组设备。等待时不占用部分设备，反向执行多设备计划也不会死锁。
        owners = frozenset(owners)
        async with self._changed:
            await self._changed.wait_for(lambda: not self.busy(owners))
            self._active.update(owners)
        try:
            yield
        finally:
            async with self._changed:
                self._active.difference_update(owners)
                self._changed.notify_all()
