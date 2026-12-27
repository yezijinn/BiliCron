"""A single transfer lane per platform, shared across all task origins."""

import asyncio
import random
import re
import time
from contextlib import asynccontextmanager
from functools import wraps


class Cooling(RuntimeError):
    pass


def limited(exc):
    return (
        isinstance(exc, Cooling)
        or getattr(exc, "code", None) in (-352, -412, 412, 429)
        or getattr(getattr(exc, "response", None), "status_code", None) in (412, 429)
        or bool(
            re.search(
                r"(?<!\d)(?:412|429|-352)(?!\d)|too many requests|rate limit|验证码|confirm you.re not a bot",
                str(exc),
                re.I,
            )
        )
    )


class Platform:
    def __init__(self, name):
        self.name = name
        self.reset()

    def reset(self):
        self.lane = asyncio.Lock()
        self.checks = asyncio.Lock()
        self.owner = None
        self.until = self.next_file = 0

    def suspend(self):
        if self.until <= time.monotonic():
            self.until = time.monotonic() + random.uniform(1800, 3600)

    def check(self):
        left = self.until - time.monotonic()
        if left > 0:
            raise Cooling(
                f"{self.name} 风控冷却中，约 {int(left // 60) + 1} 分钟后可重试"
            )

    async def interval(self):
        async with self.checks:
            self.check()
            await asyncio.sleep(random.uniform(3, 8))
            self.check()

    @asynccontextmanager
    async def transfer(self):
        self.check()
        wait = self.next_file - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        self.check()
        try:
            yield
        except Exception as ex:
            if limited(ex):
                self.suspend()
            raise
        finally:
            self.next_file = time.monotonic() + random.uniform(12, 30)

    def serial(self, fn):
        @wraps(fn)
        async def run(*a, **kw):
            if self.owner is asyncio.current_task():
                return await fn(*a, **kw)
            async with self.lane:
                self.check()
                self.owner = asyncio.current_task()
                try:
                    return await fn(*a, **kw)
                except Exception as ex:
                    if limited(ex):
                        self.suspend()
                    raise
                finally:
                    self.owner = None

        return run

    def download(self, fn):
        @self.serial
        @wraps(fn)
        async def run(*a, **kw):
            async with self.transfer():
                return await fn(*a, **kw)

        return run


bili = Platform("B 站")
dy = Platform("抖音")
yt = Platform("YouTube")
