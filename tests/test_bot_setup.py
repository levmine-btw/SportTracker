import asyncio
from types import SimpleNamespace

from sporttracker.bot_setup import wait_for_owner


def update(number, text, *, private=True, user=101, bot=False):
    return SimpleNamespace(
        update_id=number,
        message=SimpleNamespace(text=text, chat=SimpleNamespace(type="private" if private else "group"),
                                from_user=SimpleNamespace(id=user, is_bot=bot)),
    )


def test_pairing_ignores_unrelated_or_nonprivate_updates():
    class FakeBot:
        async def get_updates(self, *, offset, timeout, allowed_updates):
            assert allowed_updates == ["message"]
            if offset is None:
                return [update(1, "/start"), update(2, "/start unique", private=False)]
            assert offset == 3
            return [update(3, "/start unique", bot=True), update(4, "/start unique", user=202)]

    assert asyncio.run(wait_for_owner(FakeBot(), "/start unique")) == 202
