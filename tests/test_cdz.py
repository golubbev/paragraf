from types import SimpleNamespace
from unittest.mock import AsyncMock

from telethon import Button

from app.study import cdz


def test_cdz_accepts_a_single_https_assignment_link():
    assert cdz.public_link("https://example.test/assignment?id=123")
    for value in ("", "http://example.test/", "https://user:pass@example.test/", "https://127.0.0.1/",
                  "https://example.test/ | Фамилия Имя | 5", "https://example.test/\nhttps://second.test/"):
        assert not cdz.public_link(value)


async def test_cdz_reads_only_the_requested_bot_and_activates_only_answers(monkeypatch):
    monkeypatch.setattr(cdz, "POLL_SECONDS", 0)
    automatic = SimpleNamespace(text="⚡ Авторешение", button=Button.inline("Авторешение", b"auto"),
                                click=AsyncMock())
    answer = SimpleNamespace(text="📝 Ответы", button=Button.inline("Ответы", b"answers"),
                             click=AsyncMock(return_value=None))
    unrelated = SimpleNamespace(text="Ответы", button=Button.inline("Ответы", b"other"), click=AsyncMock())
    answers_url = "https://example.test/answers"
    link = SimpleNamespace(text="Открыть ответы", url=answers_url,
                           button=Button.url("Открыть ответы", answers_url))

    def message(id, buttons, **fields):
        return SimpleNamespace(**({"id": id, "out": False, "sender_id": 4, "reply_to_msg_id": 10,
                                   "raw_text": "Готово", "buttons": [buttons], "get_entities_text": lambda _: []} | fields))

    client = SimpleNamespace(get_messages=AsyncMock(side_effect=[
        [message(16, [unrelated], sender_id=5), message(15, [unrelated], reply_to_msg_id=7),
         message(9, [unrelated]), message(13, [automatic, answer])],
        [message(14, [link])],
    ]))
    assert await cdz.CDZRelay().read_reply(client, SimpleNamespace(id=4), 10) == ("Готово", answers_url)
    answer.click.assert_awaited_once()
    automatic.click.assert_not_awaited()
    unrelated.click.assert_not_awaited()
