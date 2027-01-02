"""Tests for asyncio.all_done(), all_of(), any_of() and as_done()."""

import asyncio
import gc
import inspect
import typing
import unittest
import weakref
from test.support import disable_gc


def tearDownModule():
    asyncio.set_event_loop(None)


class MyExc(Exception):
    pass


async def value(v, delay=0):
    await asyncio.sleep(delay)
    return v


async def fail(exc, delay=0):
    await asyncio.sleep(delay)
    raise exc


async def cancelled():
    # As if cancelled from outside, but without another task.
    asyncio.current_task().cancel('external')
    await asyncio.sleep(0)


async def slow_cleanup(delay=0.05):
    try:
        await asyncio.sleep(10)
    finally:
        await asyncio.sleep(delay)


class BaseTests:
    eager = False

    async def asyncSetUp(self):
        if self.eager:
            asyncio.get_running_loop().set_task_factory(
                asyncio.eager_task_factory)

    async def started(self, coro):
        """Return a coroutine that records the task it runs in."""
        self.children = getattr(self, 'children', [])

        async def wrapper():
            self.children.append(asyncio.current_task())
            return await coro
        return wrapper()

    async def cancel_soon(self, task, msg=None):
        await asyncio.sleep(0.01)
        task.cancel(msg)


class AllOfTests(BaseTests):

    async def test_results_in_argument_order(self):
        res = await asyncio.all_of(value(1, 0.02), value(2), value(3, 0.01))
        self.assertEqual(res, (1, 2, 3))

    async def test_empty(self):
        self.assertEqual(await asyncio.all_of(), ())

    async def test_failure_cancels_siblings(self):
        slow = await self.started(value(1, 10))
        with self.assertRaises(ExceptionGroup) as cm:
            await asyncio.all_of(slow, fail(MyExc()))
        self.assertEqual([type(e) for e in cm.exception.exceptions], [MyExc])
        [child] = self.children
        self.assertTrue(child.cancelled())

    async def test_child_cancelled_from_outside_is_a_failure(self):
        slow = await self.started(value(1, 10))
        victim = await self.started(value(2, 10))
        waiter = asyncio.create_task(asyncio.all_of(slow, victim))
        await asyncio.sleep(0.01)
        self.children[1].cancel('external')
        with self.assertRaises(ExceptionGroup) as cm:
            await waiter
        [err] = cm.exception.exceptions
        self.assertIsInstance(err, asyncio.ChildCancelledError)
        self.assertIsInstance(err.__cause__, asyncio.CancelledError)
        self.assertEqual(err.__cause__.args, ('external',))
        self.assertTrue(self.children[0].cancelled())
        # The waiter itself is not reported as cancelled.
        self.assertFalse(waiter.cancelled())

    async def test_child_cancelling_itself_is_a_failure(self):
        async def quitter():
            raise asyncio.CancelledError
        with self.assertRaises(ExceptionGroup) as cm:
            await asyncio.all_of(value(1), quitter())
        self.assertEqual([type(e) for e in cm.exception.exceptions],
                         [asyncio.ChildCancelledError])

    async def test_awaiter_cancelled(self):
        slow = await self.started(value(1, 10))
        waiter = asyncio.create_task(asyncio.all_of(slow))
        await asyncio.sleep(0.01)
        waiter.cancel('stop')
        with self.assertRaises(asyncio.CancelledError) as cm:
            await waiter
        self.assertEqual(cm.exception.args, ('stop',))
        self.assertTrue(waiter.cancelled())
        self.assertTrue(self.children[0].cancelled())

    async def test_timeout(self):
        slow = await self.started(value(1, 10))
        with self.assertRaises(TimeoutError):
            async with asyncio.timeout(0.01):
                await asyncio.all_of(slow)
        self.assertTrue(self.children[0].cancelled())
        self.assertEqual(asyncio.current_task().cancelling(), 0)

    async def test_rejects_non_coroutines(self):
        coro = value(1)
        fut = asyncio.get_running_loop().create_future()
        msg = (r'^all_of\(\) expects coroutines, '
               r'not Future \(argument 2\), int \(argument 3\)$')
        with self.assertRaisesRegex(TypeError, msg):
            await asyncio.all_of(coro, fut, 1)
        self.assertEqual(inspect.getcoroutinestate(coro),
                         inspect.CORO_CLOSED)
        self.assertFalse(fut.done())

    async def test_child_cancelled_no_refcycles(self):
        for func in asyncio.all_of, asyncio.any_of:
            with self.subTest(func=func.__name__), disable_gc():
                try:
                    await func(cancelled())
                except* asyncio.ChildCancelledError as eg:
                    ref = weakref.ref(eg.exceptions[0])
                    self.assertEqual(eg.exceptions[0].__cause__.args,
                                     ('external',))
                self.assertIsNone(ref())


    async def test_failed_task_creation_cleans_up(self):
        async def as_done(*coros):
            async with asyncio.as_done(*coros):
                self.fail('entered')

        loop = asyncio.get_running_loop()
        old_factory = loop.get_task_factory()

        def failing_factory(loop, coro, **kwargs):
            if created:
                raise MyExc
            if old_factory is None:
                task = asyncio.Task(coro, loop=loop, **kwargs)
            else:
                task = old_factory(loop, coro, **kwargs)
            created.append(task)
            return task

        for func in asyncio.all_of, asyncio.all_done, asyncio.any_of, as_done:
            with self.subTest(func=func.__name__):
                created = []
                coros = [value(1, 10), value(2), value(3)]
                loop.set_task_factory(failing_factory)
                try:
                    with self.assertRaises((MyExc, ExceptionGroup)):
                        await func(*coros)
                finally:
                    loop.set_task_factory(old_factory)
                self.assertTrue(created[0].cancelled())
                for coro in coros:
                    self.assertEqual(inspect.getcoroutinestate(coro),
                                     inspect.CORO_CLOSED)


class AllDoneTests(BaseTests):

    async def test_returns_finished_tasks(self):
        victim = await self.started(value(3, 10))
        waiter = asyncio.create_task(
            asyncio.all_done(value(1), fail(MyExc(), 0.02), victim))
        await asyncio.sleep(0.01)
        self.children[0].cancel()
        ok, bad, cancelled = await waiter
        self.assertEqual(ok.result(), 1)
        self.assertIsInstance(bad.exception(), MyExc)
        self.assertTrue(cancelled.cancelled())

    async def test_failure_does_not_cancel_siblings(self):
        res = await asyncio.all_done(fail(MyExc()), value(2, 0.02))
        self.assertEqual(res[1].result(), 2)

    async def test_no_unretrieved_exception_warning(self):
        loop = asyncio.get_running_loop()
        logged = []
        loop.set_exception_handler(lambda loop, ctx: logged.append(ctx))
        await asyncio.all_done(fail(MyExc()))
        gc.collect()
        await asyncio.sleep(0)
        self.assertEqual(logged, [])

    async def test_awaiter_cancelled(self):
        slow = await self.started(value(1, 10))
        waiter = asyncio.create_task(asyncio.all_done(slow))
        await asyncio.sleep(0.01)
        waiter.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiter
        self.assertTrue(self.children[0].cancelled())

    async def test_empty(self):
        self.assertEqual(await asyncio.all_done(), ())


class AnyOfTests(BaseTests):

    async def test_first_success_wins(self):
        slow = await self.started(value('slow', 10))
        res = await asyncio.any_of(
            fail(MyExc()), slow, value('fast', 0.01))
        self.assertEqual(res, (2, 'fast'))
        self.assertTrue(self.children[0].cancelled())
        self.assertEqual(asyncio.current_task().cancelling(), 0)

    async def test_last_child_wins(self):
        res = await asyncio.any_of(fail(MyExc()), value('x', 0.01))
        self.assertEqual(res, (1, 'x'))

    async def test_all_fail(self):
        victim = await self.started(value(1, 10))
        waiter = asyncio.create_task(asyncio.any_of(
            fail(MyExc('a')), victim, fail(MyExc('c'), 0.02)))
        await asyncio.sleep(0.01)
        self.children[0].cancel()
        with self.assertRaises(ExceptionGroup) as cm:
            await waiter
        errs = cm.exception.exceptions
        self.assertEqual([type(e) for e in errs],
                         [MyExc, asyncio.ChildCancelledError, MyExc])
        self.assertEqual(errs[0].args, ('a',))
        self.assertEqual(errs[2].args, ('c',))

    async def test_empty(self):
        with self.assertRaises(ValueError):
            await asyncio.any_of()

    async def test_awaiter_cancelled(self):
        slow = await self.started(value(1, 10))
        waiter = asyncio.create_task(asyncio.any_of(slow))
        await asyncio.sleep(0.01)
        waiter.cancel('stop')
        with self.assertRaises(asyncio.CancelledError) as cm:
            await waiter
        self.assertEqual(cm.exception.args, ('stop',))
        self.assertTrue(self.children[0].cancelled())

    async def test_awaiter_cancelled_as_child_wins(self):
        # The group cancelling the losers must not swallow a cancellation
        # of the awaiter that arrives at the same time.
        async def winner():
            # any_of() adds its callbacks before this task resumes, so the
            # one added here runs right after they cancel the losers.
            await asyncio.sleep(0)
            asyncio.current_task().add_done_callback(
                lambda task: waiter.cancel('stop'))
            return 1
        waiter = asyncio.create_task(asyncio.any_of(winner(), value(2, 10)))
        with self.assertRaises(asyncio.CancelledError) as cm:
            await waiter
        self.assertEqual(cm.exception.args, ('stop',))

    async def test_awaiter_cancelled_while_losers_finish(self):
        waiter = asyncio.create_task(
            asyncio.any_of(value(1), slow_cleanup()))
        await asyncio.sleep(0.01)
        waiter.cancel('stop')
        with self.assertRaises(asyncio.CancelledError) as cm:
            await waiter
        self.assertEqual(cm.exception.args, ('stop',))

    async def test_in_task_being_cancelled(self):
        # The winner is returned even if the awaiter has a cancellation
        # that is already delivered, as in cleanup code.
        async def body():
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                res = await asyncio.any_of(value(1), value(2, 10))
                return res, asyncio.current_task().cancelling()

        waiter = asyncio.create_task(body())
        await asyncio.sleep(0)
        waiter.cancel()
        self.assertEqual(await waiter, ((0, 1), 1))


class AsDoneTests(BaseTests):

    async def test_completion_order(self):
        async def step(v, ready, following):
            await ready.wait()
            following.set()
            return v

        a, b, c, d = [asyncio.Event() for _ in range(4)]
        a.set()
        got = []
        async with asyncio.as_done(
                step(1, c, d), step(2, a, b), step(3, b, c)) as done_tasks:
            async for task in done_tasks:
                got.append(task.result())
        self.assertEqual(got, [2, 3, 1])

    async def test_failed_and_cancelled_children_are_yielded(self):
        victim = await self.started(value(3, 10))
        got = []
        async with asyncio.as_done(
                fail(MyExc()), victim, value(2, 0.02)) as done_tasks:
            async for task in done_tasks:
                if not self.children[0].done():
                    self.children[0].cancel()
                got.append(task)
        self.assertIsInstance(got[0].exception(), MyExc)
        self.assertTrue(got[1].cancelled())
        self.assertEqual(got[2].result(), 2)

    async def test_break_cancels_the_rest(self):
        slow = await self.started(value(1, 10))
        async with asyncio.as_done(value(0), slow) as done_tasks:
            async for task in done_tasks:
                break
        self.assertEqual(task.result(), 0)
        self.assertTrue(self.children[0].cancelled())

    async def test_unyielded_failure_is_not_logged(self):
        loop = asyncio.get_running_loop()
        logged = []
        loop.set_exception_handler(lambda loop, ctx: logged.append(ctx))
        async with asyncio.as_done(
                value(0), fail(MyExc(), 0.01)) as done_tasks:
            async for task in done_tasks:
                await asyncio.sleep(0.02)
                break
        gc.collect()
        await asyncio.sleep(0)
        self.assertEqual(logged, [])

    async def test_body_error_is_not_grouped(self):
        slow = await self.started(value(1, 10))
        with self.assertRaises(MyExc):
            async with asyncio.as_done(value(0), slow) as done_tasks:
                async for task in done_tasks:
                    raise MyExc
        self.assertTrue(self.children[0].cancelled())

    async def test_awaiter_cancelled(self):
        slow = await self.started(value(1, 10))

        async def body():
            async with asyncio.as_done(slow) as done_tasks:
                async for task in done_tasks:
                    pass

        waiter = asyncio.create_task(body())
        await asyncio.sleep(0.01)
        waiter.cancel('stop')
        with self.assertRaises(asyncio.CancelledError) as cm:
            await waiter
        self.assertEqual(cm.exception.args, ('stop',))
        self.assertTrue(self.children[0].cancelled())

    async def test_timeout(self):
        slow = await self.started(value(1, 10))
        with self.assertRaises(TimeoutError):
            async with asyncio.timeout(0.01):
                async with asyncio.as_done(slow) as done_tasks:
                    async for task in done_tasks:
                        pass
        self.assertTrue(self.children[0].cancelled())
        self.assertEqual(asyncio.current_task().cancelling(), 0)

    async def test_empty(self):
        async with asyncio.as_done() as done_tasks:
            async for task in done_tasks:
                self.fail('nothing to yield')

    async def test_rejects_non_coroutines_at_call(self):
        coro = value(1)
        with self.assertRaisesRegex(
                TypeError, r'as_done\(\) .* int \(argument 2\)$'):
            asyncio.as_done(coro, 1)
        self.assertEqual(inspect.getcoroutinestate(coro),
                         inspect.CORO_CLOSED)

    async def test_misuse(self):
        cm = asyncio.as_done(value(1))
        self.assertIsInstance(cm, asyncio.TaskBag)
        async with cm as done_tasks:
            with self.assertRaises(RuntimeError):
                async with cm:
                    pass
            await anext(done_tasks)
        with self.assertRaises(RuntimeError):
            await anext(done_tasks)

    async def test_iterate_without_entering(self):
        coros = [value(1), value(2)]
        cm = asyncio.as_done(*coros)
        with self.assertRaisesRegex(RuntimeError, 'async with'):
            async for task in cm:
                self.fail('not entered')
        for coro in coros:
            self.assertEqual(inspect.getcoroutinestate(coro),
                             inspect.CORO_CLOSED)
        with self.assertRaises(RuntimeError):
            await anext(cm)
        with self.assertRaises(RuntimeError):
            async with cm:
                self.fail('entered after a failed iteration')

    async def test_cancel_drains_every_child(self):
        slow = await self.started(value(3, 10))
        got = []
        async with asyncio.as_done(value(1), value(2), slow) as done_tasks:
            async for task in done_tasks:
                if not got:
                    done_tasks.cancel()
                got.append(task)
            # Not cancelled itself: the block can still await.
            await asyncio.sleep(0)
        self.assertEqual(len(got), 3)
        self.assertEqual(sorted(t.result() for t in got[:2]), [1, 2])
        self.assertIs(got[2], self.children[0])
        self.assertTrue(got[2].cancelled())
        self.assertEqual(asyncio.current_task().cancelling(), 0)

    async def test_create_task_while_iterating(self):
        # Each child leads to more children, like the pages of a web site.
        links = {0: [1, 2], 1: [3], 2: [4, 5], 3: [], 4: [], 5: []}
        got = []
        async with asyncio.as_done(value(0)) as done_tasks:
            async for task in done_tasks:
                got.append(task.result())
                for n in links[task.result()]:
                    done_tasks.create_task(value(n))
        self.assertEqual(sorted(got), [0, 1, 2, 3, 4, 5])

    async def test_create_task_returns_yielded_task(self):
        async with asyncio.as_done() as done_tasks:
            created = done_tasks.create_task(value(1), name='child')
            self.assertEqual(created.get_name(), 'child')
            self.assertEqual(repr(done_tasks),
                             '<TaskBag tasks=1 entered>')
            self.assertEqual([task async for task in done_tasks], [created])

    async def test_create_task_after_iteration_ended(self):
        async with asyncio.as_done(value(1)) as done_tasks:
            self.assertEqual([t.result() async for t in done_tasks], [1])
            done_tasks.create_task(value(2))
            self.assertEqual([t.result() async for t in done_tasks], [2])

    async def test_create_task_from_child(self):
        async def parent():
            await asyncio.sleep(0)
            done_tasks.create_task(value(2))
            return 1

        async with asyncio.as_done() as done_tasks:
            done_tasks.create_task(parent())
            self.assertEqual([t.result() async for t in done_tasks], [1, 2])

    async def test_create_task_failure_stays_in_task(self):
        async with asyncio.as_done(value(1)) as done_tasks:
            await anext(done_tasks)
            done_tasks.create_task(fail(MyExc()))
            done_tasks.create_task(cancelled())
            done = [task async for task in done_tasks]
        self.assertEqual(len(done), 2)
        for task in done:
            if not task.cancelled():
                self.assertIsInstance(task.exception(), MyExc)
        self.assertEqual(sum(task.cancelled() for task in done), 1)

    async def test_create_task_cancelled_on_exit(self):
        async with asyncio.as_done() as done_tasks:
            task = done_tasks.create_task(value(1, 10))
        self.assertTrue(task.cancelled())

    async def test_create_task_misuse(self):
        def check(msg):
            coro = value(2)
            with self.assertRaisesRegex(RuntimeError, msg):
                cm.create_task(coro)
            self.assertEqual(inspect.getcoroutinestate(coro),
                             inspect.CORO_CLOSED)

        cm = asyncio.as_done(value(1, 10))
        check('not been entered')
        async with cm as done_tasks:
            done_tasks.cancel()
            check('shutting down')
            # The failed call doesn't leave iteration waiting for a child.
            self.assertEqual(len([task async for task in done_tasks]), 1)
        check('finished')

    async def test_generic_alias(self):
        for cls in asyncio.TaskScope, asyncio.TaskBag:
            with self.subTest(cls=cls):
                alias = cls[int]
                self.assertIs(typing.get_origin(alias), cls)
                self.assertEqual(typing.get_args(alias), (int,))

    async def test_repr(self):
        cm = asyncio.as_done(value(1), value(2, delay=3600))
        self.assertEqual(repr(cm), '<TaskBag coros=2>')
        async with cm as done_tasks:
            self.assertEqual(repr(cm), '<TaskBag tasks=2 entered>')
            # Let the first child finish, however slow the machine is.
            async with asyncio.timeout(10):
                while 'ready' not in repr(cm):
                    await asyncio.sleep(0)
            self.assertEqual(repr(cm),
                             '<TaskBag ready=1 tasks=1 entered>')
            await anext(done_tasks)
            self.assertEqual(repr(cm), '<TaskBag tasks=1 entered>')
            done_tasks.cancel()
            self.assertEqual(repr(cm), '<TaskBag tasks=1 cancelling>')
        self.assertEqual(repr(cm), '<TaskBag exited>')

    async def test_cancel_is_idempotent(self):
        cm = asyncio.as_done(value(1))
        with self.assertRaises(RuntimeError):
            cm.cancel()
        async with cm as done_tasks:
            done_tasks.cancel()
            done_tasks.cancel()
            [task] = [t async for t in done_tasks]
        done_tasks.cancel()
        # An eager child may have finished before cancel() was called.
        self.assertTrue(task.cancelled() or task.result() == 1)

    async def test_child_cancels_before_first_await(self):
        # An eager child runs while the others are not created yet.
        started = []

        async def first():
            cm.cancel()
            return 1

        async def other():
            started.append(asyncio.current_task())

        cm = asyncio.as_done(first(), other(), other())
        async with cm as done_tasks:
            done = [task async for task in done_tasks]
        self.assertEqual(len(done), 3)
        self.assertEqual(sum(task.cancelled() for task in done),
                         2 if self.eager else 3)
        if self.eager:
            self.assertEqual(done[0].result(), 1)
        self.assertEqual(started, [])

    async def test_concurrent_iteration(self):
        async with asyncio.as_done(value(1, 0.01)) as done_tasks:
            first = asyncio.create_task(anext(done_tasks))
            await asyncio.sleep(0)
            with self.assertRaises(RuntimeError):
                await anext(done_tasks)
            self.assertEqual((await first).result(), 1)

    async def test_concurrent_iteration_cannot_steal_result(self):
        loop = asyncio.get_running_loop()
        gate = loop.create_future()

        async def child():
            await gate
            return 1

        async with asyncio.as_done(child()) as done_tasks:
            first = asyncio.create_task(anext(done_tasks))
            await asyncio.sleep(0)
            gate.set_result(None)
            # Run after the child is done but before the first reader resumes.
            while 'ready' not in repr(done_tasks):
                await asyncio.sleep(0)
                if first.done():
                    break
                with self.assertRaises(RuntimeError):
                    await anext(done_tasks)
            async with asyncio.timeout(10):
                self.assertEqual((await first).result(), 1)

    async def test_iterate_after_cancelling_reader(self):
        # A cancelled reader must finish before another one can start,
        # whether or not a child is done when it is cancelled.
        for ready in False, True:
            with self.subTest(ready=ready):
                gate = asyncio.Event()

                async def child():
                    await gate.wait()
                    return 1

                async with asyncio.as_done(child()) as done_tasks:
                    reader = asyncio.create_task(anext(done_tasks))
                    await asyncio.sleep(0)
                    if ready:
                        gate.set()
                        while 'ready' not in repr(done_tasks):
                            await asyncio.sleep(0)
                    self.assertFalse(reader.done())
                    reader.cancel()
                    with self.assertRaisesRegex(RuntimeError, 'already'):
                        await anext(done_tasks)
                    await asyncio.wait([reader])
                    self.assertTrue(reader.cancelled())
                    gate.set()
                    task = await anext(done_tasks)
                    self.assertEqual(task.result(), 1)

    async def test_reader_in_other_task_fails_on_exit(self):
        async with asyncio.as_done(value(1, 10)) as done_tasks:
            reader = asyncio.create_task(anext(done_tasks))
            await asyncio.sleep(0)
        async with asyncio.timeout(10):
            with self.assertRaises(RuntimeError):
                await reader

    async def check_cancelled_during_exit(self, body, exc_type):
        # Cancel the task while the block waits for its children.
        async def run():
            nonlocal resumed
            with self.assertRaises(exc_type):
                await body()
            await asyncio.sleep(0)
            resumed = True

        resumed = False
        waiter = asyncio.create_task(run())
        await asyncio.sleep(0.01)
        waiter.cancel('stop')
        with self.assertRaises(asyncio.CancelledError):
            await waiter
        self.assertFalse(resumed)
        self.assertEqual(waiter.cancelling(), 1)

    async def test_cancelled_during_exit_after_break(self):
        async def run(cancel):
            async with asyncio.as_done(value(0), slow_cleanup()) as done_tasks:
                async for task in done_tasks:
                    if cancel:
                        done_tasks.cancel()
                    break

        for cancel in False, True:
            with self.subTest(cancel=cancel):
                waiter = asyncio.create_task(run(cancel))
                await asyncio.sleep(0.01)
                waiter.cancel('stop')
                with self.assertRaises(asyncio.CancelledError) as cm:
                    await waiter
                self.assertEqual(cm.exception.args, ('stop',))

    async def test_cancelled_during_exit_after_error(self):
        async def body():
            async with asyncio.as_done(value(0), slow_cleanup()) as done_tasks:
                await anext(done_tasks)
                raise MyExc

        # The error propagates, and the next await is cancelled.
        await self.check_cancelled_during_exit(body, MyExc)

    async def test_cancelled_before_error(self):
        async def body():
            async with asyncio.as_done(value(1, 10)) as done_tasks:
                try:
                    await anext(done_tasks)
                finally:
                    raise MyExc

        # The error replaces CancelledError, but the cancellation isn't lost.
        await self.check_cancelled_during_exit(body, MyExc)

    async def test_cancelled_before_entering(self):
        # The request is still to be delivered when the block is entered.
        async def run():
            asyncio.current_task().cancel()
            with self.assertRaises(MyExc):
                async with asyncio.as_done(value(1, 10)) as done_tasks:
                    try:
                        await anext(done_tasks)
                    finally:
                        raise MyExc
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.sleep(0)
            self.assertEqual(asyncio.current_task().cancelling(), 1)

        await asyncio.create_task(run())

    async def test_error_in_cleanup_of_cancelled_task(self):
        # A cancellation delivered before entering the block
        # must not be delivered again.
        async def run():
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                with self.assertRaises(MyExc):
                    async with asyncio.as_done(value(1, 10)):
                        raise MyExc
                await asyncio.sleep(0)
                return 'cleaned up'

        waiter = asyncio.create_task(run())
        await asyncio.sleep(0)
        waiter.cancel()
        self.assertEqual(await waiter, 'cleaned up')

    async def test_uncancelled_during_exit(self):
        async def child():
            try:
                await asyncio.sleep(10)
            finally:
                await cleanup.wait()

        async def run():
            with self.assertRaises(MyExc):
                async with asyncio.as_done(child()):
                    await asyncio.sleep(0)
                    leaving.set()
                    raise MyExc
            await asyncio.sleep(0)
            return 'not cancelled'

        cleanup = asyncio.Event()
        leaving = asyncio.Event()
        waiter = asyncio.create_task(run())
        await leaving.wait()
        waiter.cancel()
        await asyncio.sleep(0)
        waiter.uncancel()
        cleanup.set()
        self.assertEqual(await waiter, 'not cancelled')

    async def generator(self):
        async with asyncio.as_done(value(0), slow_cleanup()) as done_tasks:
            async for task in done_tasks:
                yield task.result()

    async def test_cancelled_while_closing_generator(self):
        # One task enters the block, another one leaves it.
        async def close():
            if cancel_before:
                asyncio.current_task().cancel()
            await gen.aclose()
            await asyncio.sleep(0)

        this = asyncio.current_task()
        for cancel_before in False, True:
            with self.subTest(cancel_before=cancel_before):
                gen = self.generator()
                await anext(gen)
                closer = asyncio.create_task(close())
                await asyncio.sleep(0.01)
                if not cancel_before:
                    closer.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await closer
                self.assertEqual(closer.cancelling(), 1)
                self.assertEqual(this.cancelling(), 0)

    async def test_close_generator_in_cancelled_task(self):
        # CancelledError is propagating already, don't raise it again.
        async def run():
            gen = self.generator()
            await anext(gen)
            entered.set()
            try:
                await asyncio.sleep(10)
            finally:
                await gen.aclose()
                await asyncio.sleep(0)
                closed.append(True)

        closed = []
        entered = asyncio.Event()
        waiter = asyncio.create_task(run())
        await entered.wait()
        waiter.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiter
        self.assertEqual(closed, [True])

    async def test_timeout_during_exit(self):
        with self.assertRaises(TimeoutError):
            async with asyncio.timeout(0.01):
                async with asyncio.as_done(
                        value(0), slow_cleanup()) as done_tasks:
                    await anext(done_tasks)
        self.assertEqual(asyncio.current_task().cancelling(), 0)

    @unittest.skipIf(asyncio.Future is asyncio.futures._PyFuture,
                     'the pure-Python Future creates reference cycles')
    async def test_no_refcycles(self):
        async def body(fail):
            async with asyncio.as_done(value(1, 10)) as done_tasks:
                if fail:
                    raise MyExc
                await anext(done_tasks)

        # A CancelledError and another error both propagate from __aexit__().
        for exc_type in TimeoutError, MyExc:
            with self.subTest(exc_type=exc_type), disable_gc():
                try:
                    async with asyncio.timeout(0.01):
                        await body(exc_type is MyExc)
                except exc_type as e:
                    ref = weakref.ref(e if e.__cause__ is None
                                      else e.__cause__)
                self.assertIsNone(ref())


class TaskScopeTests(unittest.IsolatedAsyncioTestCase):

    async def test_abstract(self):
        with self.assertRaisesRegex(TypeError, 'abstract'):
            asyncio.TaskScope()

    async def test_common_interface(self):
        def spawn(scope):
            self.assertIsInstance(scope, asyncio.TaskScope)
            return scope.create_task(value(1))

        for factory in asyncio.TaskGroup, asyncio.as_done:
            with self.subTest(factory=factory):
                async with factory() as scope:
                    self.assertEqual(await spawn(scope), 1)
                async with factory() as scope:
                    task = scope.create_task(value(1, 10))
                    scope.cancel()
                self.assertTrue(task.cancelled())

        self.assertNotIsInstance(asyncio.as_done(), asyncio.TaskGroup)


class AllOfLazyTests(AllOfTests, unittest.IsolatedAsyncioTestCase):
    pass


class AllOfEagerTests(AllOfTests, unittest.IsolatedAsyncioTestCase):
    eager = True


class AllDoneLazyTests(AllDoneTests, unittest.IsolatedAsyncioTestCase):
    pass


class AllDoneEagerTests(AllDoneTests, unittest.IsolatedAsyncioTestCase):
    eager = True


class AnyOfLazyTests(AnyOfTests, unittest.IsolatedAsyncioTestCase):
    pass


class AnyOfEagerTests(AnyOfTests, unittest.IsolatedAsyncioTestCase):
    eager = True


class AsDoneLazyTests(AsDoneTests, unittest.IsolatedAsyncioTestCase):
    pass


class AsDoneEagerTests(AsDoneTests, unittest.IsolatedAsyncioTestCase):
    eager = True


if __name__ == '__main__':
    unittest.main()
