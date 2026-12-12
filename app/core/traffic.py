import asyncio
from collections import Counter, OrderedDict, deque
from datetime import datetime
import os
import sys
from time import monotonic


class Traffic:
    def __init__(self):
        self.started = monotonic()
        self.buckets = deque([self._bucket()], maxlen=30)
        self.minute = int(self.started // 60)

    @staticmethod
    def _bucket():
        return Counter(), set(), set()

    def _roll(self):
        minute = int(monotonic() // 60)
        for _ in range(min(minute - self.minute, self.buckets.maxlen)):
            self.buckets.append(self._bucket())
        self.minute = minute
        return self.buckets[-1]

    def update(self, user_id, start=False):
        _, users, starts = self._roll()
        users.add(user_id)
        if start:
            starts.add(user_id)

    def count(self, event):
        self._roll()[0][event] += 1

    @staticmethod
    def _line(title, values, total=None):
        peak = max(values, default=0) or 1
        chars = "·▁▂▃▄▅▆▇█"
        graph = "".join(chars[0 if not n else max(1, round(8 * n / peak))] for n in values)
        return f"{title:22} {graph:30}  {sum(values) if total is None else total:>5}   пик {max(values)}"

    def frame(self, active=0, pending=0):
        self._roll()
        buckets = list(self.buckets)
        lines = [
            f"ПараГраф · {datetime.now():%H:%M:%S}",
            "Последние 30 минут. Один столбец — одна минута.",
            self._line("Уникальные в боте", [len(users) for _, users, _ in buckets],
                       len(set().union(*(users for _, users, _ in buckets)))),
            self._line("Открыли через /start", [len(starts) for _, _, starts in buckets],
                       len(set().union(*(starts for _, _, starts in buckets)))),
            self._line("Запросы к ИИ", [counts["ai_requests"] for counts, _, _ in buckets]),
            self._line("Вызовы моделей", [counts["model_calls"] for counts, _, _ in buckets]),
            self._line("Отсечено защитой", [counts["throttled"] for counts, _, _ in buckets]),
            f"ИИ · выполняется {active}  ·  в очереди {pending}",
        ]
        return "\n".join(lines)

    async def watch(self, queue, output=None):
        output = output or sys.stdout
        if not output.isatty():
            return
        restore = None
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.GetStdHandle.restype = wintypes.HANDLE
            kernel.GetConsoleMode.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
            kernel.SetConsoleMode.argtypes = (wintypes.HANDLE, wintypes.DWORD)
            handle = kernel.GetStdHandle(-11)
            mode = wintypes.DWORD()
            if kernel.GetConsoleMode(handle, ctypes.byref(mode)) and kernel.SetConsoleMode(handle, mode.value | 4):
                restore = lambda: kernel.SetConsoleMode(handle, mode.value)
        redraw = os.name != "nt" or restore is not None
        try:
            while True:
                output.write(("\x1b[H\x1b[J" if redraw else "") + self.frame(queue.active, queue.pending) + "\n")
                output.flush()
                await asyncio.sleep(2 if redraw else 60)
        finally:
            if restore:
                restore()


class TokenBuckets:
    """Fixed memory and constant work per admitted Telegram update."""

    def __init__(self, burst, rate, capacity):
        self.burst = burst
        self.rate = rate
        self.capacity = capacity
        self.entries = OrderedDict()

    def allow(self, key, now):
        tokens, previous = self.entries.pop(key, (self.burst, now))
        tokens = min(self.burst, tokens + max(0, now - previous) * self.rate)
        allowed = tokens >= 1
        self.entries[key] = (tokens - int(allowed), now)
        if len(self.entries) > self.capacity:
            self.entries.popitem(last=False)
        return allowed
