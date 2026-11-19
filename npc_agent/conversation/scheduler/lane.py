"""lane：一条串行执行队列的票号闸门。

预约时拿票，执行前等票；同 lane 内严格按预约顺序执行，跨 lane 并行。
取消/过期/合并的回合也要 advance，否则会堵住后面的票。
"""

import asyncio
from dataclasses import dataclass, field


@dataclass
class Lane:
    name: str
    next_ticket: int = 0
    now_serving: int = 0
    _wakeup: asyncio.Event = field(default_factory=asyncio.Event)
    _released: set[int] = field(default_factory=set)

    def reserve(self) -> int:
        ticket = self.next_ticket
        self.next_ticket += 1
        return ticket

    async def wait(self, ticket: int) -> None:
        while True:
            while self.now_serving in self._released:
                self._released.discard(self.now_serving)
                self.now_serving += 1
            if self.now_serving >= ticket:
                return
            self._wakeup.clear()
            await self._wakeup.wait()

    def advance(self, ticket: int) -> None:
        if ticket == self.now_serving:
            self.now_serving += 1
            self._wakeup.set()
        elif ticket > self.now_serving:
            self._released.add(ticket)

    def snapshot(self) -> dict:
        return {
            "now_serving": self.now_serving,
            "next_ticket": self.next_ticket,
            "released": sorted(self._released),
        }
