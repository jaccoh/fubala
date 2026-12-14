import asyncio

from conftest import SPEC_MARKER, FakeGateway, _PumpCoderGuard


def test_guard_records_code_and_fix_ignores_spec_and_delegates():
    inner = FakeGateway()
    own: list = []
    guard = _PumpCoderGuard(inner, own)

    async def drain(content):
        async for _ in guard.stream_chat(
            model="m", messages=[{"role": "user", "content": content}]
        ):
            pass

    async def run():
        await drain(SPEC_MARKER + "\nspec")
        await drain("=== CODE REQUEST ===\ncode")
        await drain("=== FIX REQUEST ===\nfix")

    asyncio.run(run())
    assert len(own) == 2
    assert own[0].startswith("=== CODE REQUEST ===")
    assert own[1].startswith("=== FIX REQUEST ===")
    assert len(inner.calls) == 3
    assert guard.chunks == inner.chunks  # attribute pass-through


def test_guard_tolerates_list_content_and_empty_messages():
    own: list = []
    guard = _PumpCoderGuard(FakeGateway(), own)

    async def run():
        async for _ in guard.stream_chat(
            model="m", messages=[{"role": "user", "content": [{"type": "text"}]}]
        ):
            pass
        async for _ in guard.stream_chat(model="m", messages=[]):
            pass

    asyncio.run(run())
    assert own == []
