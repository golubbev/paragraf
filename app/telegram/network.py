from contextlib import suppress

from aiogram.exceptions import TelegramNetworkError, TelegramServerError


class MonitorConnection:
    """Observe polling and sends without adding Telegram requests."""

    def __init__(self, jobs):
        self.jobs = jobs
        self.interrupted = False

    async def __call__(self, next_request, bot, method):
        try:
            result = await next_request(bot, method)
        except (TelegramNetworkError, TelegramServerError, TimeoutError):
            self.interrupted = True
            raise
        if self.interrupted:
            self.interrupted = False
            with suppress(Exception):
                await self.jobs.report_problem("связь с Telegram восстановлена", "Связь с Telegram восстановлена.")
        return result
