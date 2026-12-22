"""Structured task combinators: all_of(), all_settled(), any_of(), as_done().

Each one creates and owns its child tasks: when it returns or raises,
every child is done.
"""

__all__ = ('AsDone', 'all_of', 'all_settled', 'any_of', 'as_done')

import collections
import functools

from . import coroutines
from . import exceptions
from . import taskgroups


def _check_coros(func, coros):
    bad = [f'{type(arg).__name__} (argument {i})'
           for i, arg in enumerate(coros, 1)
           if not coroutines.iscoroutine(arg)]
    if bad:
        # We own the coroutines once passed in; don't leave them
        # to warn about never being awaited.
        for coro in coros:
            if coroutines.iscoroutine(coro):
                coro.close()
        raise TypeError(f'{func}() expects coroutines, not {", ".join(bad)}')


async def all_of(*coros):
    """Run coroutines concurrently and return their results in order.

    The first failure cancels the others; once all of them are done,
    the failures are raised as an ExceptionGroup.  A child cancelled
    from outside counts as a failure (ChildCancelledError).  If the
    awaiting task is cancelled, the children are cancelled and awaited
    first.
    """
    _check_coros('all_of', coros)
    group = taskgroups.TaskGroup()
    group._child_cancel_fails = True
    async with group:
        children = [group.create_task(coro) for coro in coros]
    return [task.result() for task in children]


async def all_settled(*coros):
    """Run coroutines concurrently until all of them are done.

    Return the finished tasks in argument order.  A child's exception
    or cancellation stays in its task and is never raised here.  If the
    awaiting task is cancelled, the children are cancelled and awaited
    first.
    """
    _check_coros('all_settled', coros)
    group = taskgroups.TaskGroup()
    group._keep_child_errors = True
    async with group:
        children = [group.create_task(coro) for coro in coros]
    return children


async def any_of(*coros):
    """Return (index, result) of the first coroutine to succeed.

    The other children are cancelled and awaited.  If every child
    fails, the failures are raised as an ExceptionGroup; a child
    cancelled from outside counts as a failure (ChildCancelledError).
    """
    _check_coros('any_of', coros)
    if not coros:
        raise ValueError('any_of() requires at least one coroutine')
    group = taskgroups.TaskGroup()
    group._keep_child_errors = True
    winner = None

    def on_done(index, task):
        nonlocal winner
        if (winner is None and not task.cancelled()
                and task.exception() is None):
            winner = index
            group.cancel()

    async with group:
        children = []
        for index, coro in enumerate(coros):
            task = group.create_task(coro)
            task.add_done_callback(functools.partial(on_done, index))
            children.append(task)
        del task
    if winner is not None:
        return winner, children[winner].result()
    errors = [taskgroups._child_cancelled_error(t) if t.cancelled()
              else t.exception()
              for t in children]
    try:
        raise BaseExceptionGroup('all coroutines failed in any_of()', errors)
    finally:
        errors = None


class AsDone:
    """Asynchronous context manager and iterator returned by as_done().

    Use `as_done()` rather than instantiating this class directly.
    """

    # Note: the class is final, it is not intended for inheritance.

    def __init__(self, coros):
        _check_coros('as_done', coros)
        self._coros = coros
        self._group = None
        self._exited = False
        self._done = collections.deque()
        self._waiter = None
        self._remaining = len(coros)

    async def __aenter__(self):
        if self._group is not None:
            raise RuntimeError('as_done() has already been entered')
        group = taskgroups.TaskGroup()
        group._keep_child_errors = True
        await group.__aenter__()
        self._group = group
        coros, self._coros = self._coros, None
        for coro in coros:
            group.create_task(coro).add_done_callback(self._on_done)
        return self

    async def __aexit__(self, et, exc, tb):
        tb = None
        group = self._group
        self._exited = True
        self._done.clear()
        # Leaving the block, by break or otherwise, cancels what is left.
        if not group._aborting:
            group._abort()
        if et is None or issubclass(et, exceptions.CancelledError):
            return await group.__aexit__(et, exc, None)
        # Children's errors stay in their tasks, so an error from the
        # block is the only one to report: raise it as is, not grouped.
        await group.__aexit__(None, None, None)
        return False

    def cancel(self):
        """Cancel the children that are still running.

        Unlike TaskGroup.cancel(), the task running the block is not
        cancelled.  Iteration goes on until every child is done, so
        results that arrive late, and the cancelled tasks, are still
        yielded and can be cleaned up.  Calling it again, or after
        the block has exited, does nothing.
        """
        if self._group is None:
            raise RuntimeError('as_done() has not been entered')
        if not self._group._aborting:
            self._group._abort()

    def _on_done(self, task):
        if self._exited:
            return
        self._done.append(task)
        if self._waiter is not None and not self._waiter.done():
            self._waiter.set_result(None)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._group is None or self._exited:
            raise RuntimeError(
                'as_done() can only be iterated inside its "async with" block')
        if not self._remaining:
            raise StopAsyncIteration
        while not self._done:
            if self._waiter is not None:
                raise RuntimeError('as_done() is already being iterated')
            self._waiter = self._group._loop.create_future()
            try:
                await self._waiter
            finally:
                self._waiter = None
        self._remaining -= 1
        return self._done.popleft()


def as_done(*coros):
    """Run coroutines concurrently and yield their tasks as they finish.

        async with asyncio.as_done(coro1, coro2) as tasks:
            async for task in tasks:
                ...

    A child's exception or cancellation stays in its task and is never
    raised here.  Leaving the block, for any reason, cancels the
    unfinished children and waits for them.  To stop early but still
    see every result, for example to close the losers of a race, call
    tasks.cancel() and keep iterating.
    """
    return AsDone(coros)
