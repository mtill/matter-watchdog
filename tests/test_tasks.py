import asyncio

from matter_watchdog.tasks import KeyedTasks


def test_start_replaces_cancel_and_cleanup():
    async def scenario():
        tasks: KeyedTasks[str] = KeyedTasks()
        log = []

        async def job(name, seconds):
            try:
                await asyncio.sleep(seconds)
                log.append(f"{name} done")
            except asyncio.CancelledError:
                log.append(f"{name} cancelled")
                raise

        tasks.start("a", job("first", 0.05))
        assert "a" in tasks and "b" not in tasks
        await asyncio.sleep(0)                            # let the first task begin
        tasks.start("a", job("second", 0.01))             # replaces: the first one is cancelled
        await asyncio.sleep(0.1)
        assert "a" not in tasks                           # finished tasks remove themselves
        tasks.start("b", job("third", 1))
        await asyncio.sleep(0)
        assert tasks.cancel("b") is True and tasks.cancel("b") is False
        await asyncio.sleep(0.01)
        return log

    assert asyncio.run(scenario()) == ["first cancelled", "second done", "third cancelled"]


def test_a_replaced_task_does_not_remove_its_successor_and_aclose_cancels_everything():
    async def scenario():
        tasks: KeyedTasks[int] = KeyedTasks()
        finished = []

        async def job(tag, seconds):
            await asyncio.sleep(seconds)
            finished.append(tag)

        tasks.start(1, job("old", 0.01))
        tasks.start(1, job("new", 0.2))                   # old's done-callback must not delete this entry
        await asyncio.sleep(0.05)
        still_registered = 1 in tasks
        tasks.start(2, job("other", 5))
        await tasks.aclose()
        return still_registered, finished, 1 in tasks, 2 in tasks

    assert asyncio.run(scenario()) == (True, [], False, False)
