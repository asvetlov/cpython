# Adapted with permission from the EdgeDB project;
# license: PSFL.


__all__ = ("TaskGroup", "TaskBag", "all_done", "all_of", "any_of", "as_done")

import collections
import functools
from types import GenericAlias

from . import coroutines
from . import events
from . import exceptions
from . import futures
from . import tasks


class TaskGroup:
    """Asynchronous context manager for managing groups of tasks.

    Example use:

        async with asyncio.TaskGroup() as group:
            task1 = group.create_task(some_coroutine(...))
            task2 = group.create_task(other_coroutine(...))
        print("Both tasks have completed now.")

    All tasks are awaited when the context manager exits.

    Any exceptions other than `asyncio.CancelledError` raised within
    a task will cancel all remaining tasks and wait for them to exit.
    The exceptions are then combined and raised as an `ExceptionGroup`.
    """
    def __init__(self):
        self._entered = False
        self._exiting = False
        self._aborting = False
        self._loop = None
        self._parent_task = None
        self._parent_cancel_requested = False
        self._tasks = set()
        self._errors = []
        self._base_error = None
        self._on_completed_fut = None
        self._cancel_on_enter = False
        # Used by all_of(): a child cancelled while the group is not
        # aborting is a failure, not a silent skip.
        self._child_cancel_fails = False
        # Used by all_done(), any_of() and as_done(): child exceptions stay in
        # their tasks.  SystemExit and KeyboardInterrupt still propagate.
        self._keep_child_errors = False

    def __repr__(self):
        info = ['']
        if self._tasks:
            info.append(f'tasks={len(self._tasks)}')
        if self._errors:
            info.append(f'errors={len(self._errors)}')
        if self._aborting:
            info.append('cancelling')
        elif self._entered:
            info.append('entered')

        info_str = ' '.join(info)
        return f'<TaskGroup{info_str}>'

    async def __aenter__(self):
        if self._entered:
            raise RuntimeError(
                f"TaskGroup {self!r} has already been entered")
        if self._loop is None:
            self._loop = events.get_running_loop()
        self._parent_task = tasks.current_task(self._loop)
        if self._parent_task is None:
            raise RuntimeError(
                f'TaskGroup {self!r} cannot determine the parent task')
        self._entered = True
        if self._cancel_on_enter:
            self.cancel()

        return self

    async def __aexit__(self, et, exc, tb):
        tb = None
        try:
            return await self._aexit(et, exc)
        finally:
            # Exceptions are heavy objects that can have object
            # cycles (bad for GC); let's not keep a reference to
            # a bunch of them. It would be nicer to use a try/finally
            # in __aexit__ directly but that introduced some diff noise
            self._parent_task = None
            self._errors = None
            self._base_error = None
            exc = None

    async def _aexit(self, et, exc):
        self._exiting = True

        if (exc is not None and
                self._is_base_error(exc) and
                self._base_error is None):
            self._base_error = exc

        if et is not None and issubclass(et, exceptions.CancelledError):
            propagate_cancellation_error = exc
        else:
            propagate_cancellation_error = None

        if et is not None:
            if not self._aborting:
                # Our parent task is being cancelled:
                #
                #    async with TaskGroup() as g:
                #        g.create_task(...)
                #        await ...  # <- CancelledError
                #
                # or there's an exception in "async with":
                #
                #    async with TaskGroup() as g:
                #        g.create_task(...)
                #        1 / 0
                #
                self._abort()

        # We use while-loop here because "self._on_completed_fut"
        # can be cancelled multiple times if our parent task
        # is being cancelled repeatedly (or even once, when
        # our own cancellation is already in progress)
        pending_cancellation_error = None
        while self._tasks:
            if self._on_completed_fut is None:
                self._on_completed_fut = self._loop.create_future()

            try:
                await self._on_completed_fut
            except exceptions.CancelledError as ex:
                pending_cancellation_error = ex
                if not self._aborting:
                    # Our parent task is being cancelled:
                    #
                    #    async def wrapper():
                    #        async with TaskGroup() as g:
                    #            g.create_task(foo)
                    #
                    # "wrapper" is being cancelled while "foo" is
                    # still running.
                    propagate_cancellation_error = ex
                    self._abort()

            self._on_completed_fut = None

        assert not self._tasks

        if self._base_error is not None:
            # self._base_error (SystemExit or KeyboardInterrupt) is about
            # to propagate out of this method, which discards any other
            # collected task errors silently.  Report them instead of
            # losing them.  See gh-135736.
            for suppressed_exc in self._errors:
                if suppressed_exc is self._base_error:
                    continue
                self._loop.call_exception_handler({
                    'message': 'TaskGroup task exception was not '
                               'propagated because the TaskGroup body '
                               'is being closed with a BaseException',
                    'exception': suppressed_exc,
                    'task_group': self,
                })
            try:
                raise self._base_error
            finally:
                exc = None
                pending_cancellation_error = None

        if self._parent_cancel_requested:
            # If this flag is set we *must* call uncancel().
            if self._parent_task.uncancel() == 0:
                # If there are no pending cancellations left,
                # don't propagate CancelledError.
                propagate_cancellation_error = None
            elif propagate_cancellation_error is None:
                # gh-155433: the remaining cancellation is not ours, don't drop it
                propagate_cancellation_error = pending_cancellation_error
        elif et is None and propagate_cancellation_error is None:
            # any_of() and as_done() abort the group without cancelling the
            # parent task, so a cancellation that arrived later is not ours.
            propagate_cancellation_error = pending_cancellation_error

        # Propagate CancelledError if there is one, except if there
        # are other errors -- those have priority.
        try:
            if propagate_cancellation_error is not None and not self._errors:
                try:
                    raise propagate_cancellation_error
                finally:
                    exc = None
        finally:
            propagate_cancellation_error = None
            pending_cancellation_error = None

        if et is not None and not issubclass(et, exceptions.CancelledError):
            self._errors.append(exc)

        if self._errors:
            # If the parent task is being cancelled from the outside
            # of the taskgroup, un-cancel and re-cancel the parent task,
            # which will keep the cancel count stable.
            if self._parent_task.cancelling():
                self._parent_task.uncancel()
                self._parent_task.cancel()
            try:
                # If the *only* error is a GeneratorExit from the body
                # of the group, then instead of raising an
                # ExceptionGroup we raise GeneratorExit. This ensures
                # that async generators that use TaskGroup properly
                # swallow the exception on `aclose()` while ensuring
                # that no exceptions from subtasks are swallowed.
                if (
                    et is not None
                    and issubclass(et, GeneratorExit)
                    and len(self._errors) == 1
                ):
                    raise exc
                else:
                    raise BaseExceptionGroup(
                        'unhandled errors in a TaskGroup',
                        self._errors,
                    ) from None
            finally:
                exc = None

        # Suppress any remaining exception (exceptions deserving to be raised
        # were raised above).
        return True

    def create_task(self, coro, **kwargs):
        """Create a new task in this group and return it.

        Similar to `asyncio.create_task`.
        """
        if not self._entered:
            coro.close()
            raise RuntimeError(f"TaskGroup {self!r} has not been entered")
        if self._exiting and not self._tasks:
            coro.close()
            raise RuntimeError(f"TaskGroup {self!r} is finished")
        if self._aborting:
            coro.close()
            raise RuntimeError(f"TaskGroup {self!r} is shutting down")
        task = self._loop.create_task(coro, **kwargs)

        futures.future_add_to_awaited_by(task, self._parent_task)

        # Always schedule the done callback even if the task is
        # already done (e.g. if the coro was able to complete eagerly),
        # otherwise if the task completes with an exception then it will cancel
        # the current task too early. gh-128550, gh-128588
        self._tasks.add(task)
        task.add_done_callback(self._on_task_done)
        # gh-155418: an eager task can cancel the group before joining _tasks
        if self._aborting and not task.done():
            task.cancel()
        try:
            return task
        finally:
            # gh-128552: prevent a refcycle of
            # task.exception().__traceback__->TaskGroup.create_task->task
            del task

    # Since Python 3.8 Tasks propagate all exceptions correctly,
    # except for KeyboardInterrupt and SystemExit which are
    # still considered special.

    def _is_base_error(self, exc: BaseException) -> bool:
        assert isinstance(exc, BaseException)
        return isinstance(exc, (SystemExit, KeyboardInterrupt))

    def _abort(self):
        self._aborting = True

        for t in self._tasks:
            if not t.done():
                t.cancel()

    def _on_task_done(self, task):
        self._tasks.discard(task)

        futures.future_discard_from_awaited_by(task, self._parent_task)

        if self._on_completed_fut is not None and not self._tasks:
            if not self._on_completed_fut.done():
                self._on_completed_fut.set_result(True)

        if task.cancelled():
            if not self._child_cancel_fails or self._aborting:
                return
            exc = _child_cancelled_error(task)
        else:
            exc = task.exception()
            if exc is None:
                return
            if self._keep_child_errors and not self._is_base_error(exc):
                return

        self._errors.append(exc)
        if self._is_base_error(exc) and self._base_error is None:
            self._base_error = exc

        if self._parent_task.done():
            # Not sure if this case is possible, but we want to handle
            # it anyways.
            self._loop.call_exception_handler({
                'message': f'Task {task!r} has errored out but its parent '
                           f'task {self._parent_task} is already completed',
                'exception': exc,
                'task': task,
            })
            return

        if not self._aborting and not self._parent_cancel_requested:
            # If parent task *is not* being cancelled, it means that we want
            # to manually cancel it to abort whatever is being run right now
            # in the TaskGroup.  But we want to mark parent task as
            # "not cancelled" later in __aexit__.  Example situation that
            # we need to handle:
            #
            #    async def foo():
            #        try:
            #            async with TaskGroup() as g:
            #                g.create_task(crash_soon())
            #                await something  # <- this needs to be canceled
            #                                 #    by the TaskGroup, e.g.
            #                                 #    foo() needs to be cancelled
            #        except Exception:
            #            # Ignore any exceptions raised in the TaskGroup
            #            pass
            #        await something_else     # this line has to be called
            #                                 # after TaskGroup is finished.
            self._abort()
            self._parent_cancel_requested = True
            self._parent_task.cancel()

    def cancel(self):
        """Cancel the task group

        `cancel()` will be called on any tasks in the group that aren't yet
        done, as well as the parent (body) of the group.  This will cause
        the task group context manager to exit *without*
        `asyncio.CancelledError` being raised.

        If `cancel()` is called before entering the task group, the group
        will be cancelled upon entry.  This is useful for patterns where
        one piece of code passes an unused TaskGroup instance to another in
        order to have the ability to cancel anything run within the group.

        `cancel()` is idempotent and may be called after the task group has
        already exited.
        """
        if not self._entered:
            self._cancel_on_enter = True
            return
        if self._exiting and not self._tasks:
            return
        if not self._aborting:
            self._abort()
            if self._parent_task and not self._parent_cancel_requested:
                self._parent_cancel_requested = True
                self._parent_task.cancel()


def _child_cancelled_error(task):
    err = exceptions.ChildCancelledError(f'{task!r} was cancelled')
    # Don't get it by calling task.result(): the traceback would refer to
    # this frame, which refers to err, and that is a reference cycle.
    err.__cause__ = task._make_cancelled_error()
    return err


# Structured task combinators.  Each one creates and owns its child
# tasks: when it returns or raises, every child is done.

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


def _delivered_cancellations(task):
    # How many of the task's cancellation requests it has already received.
    count = task.cancelling()
    if count and getattr(task, '_must_cancel', True):
        # The last one is still to be delivered.  Assume the same
        # if a custom task can't tell.
        count -= 1
    return count


def _create_children(group, coros):
    children = []
    try:
        for coro in coros:
            children.append(group.create_task(coro))
    except BaseException:
        # Close the coroutines that didn't become tasks.
        for coro in coros[len(children):]:
            coro.close()
        raise
    return children


async def all_of(*coros):
    """Run coroutines concurrently and return a tuple of their results.

    The results are in argument order.

    The first failure cancels the others; once all of them are done,
    the failures are raised as an ExceptionGroup.  A child cancelled
    from outside counts as a failure (ChildCancelledError).  If the
    awaiting task is cancelled, the children are cancelled and awaited
    first.
    """
    _check_coros('all_of', coros)
    group = TaskGroup()
    group._child_cancel_fails = True
    async with group:
        children = _create_children(group, coros)
    return tuple([task.result() for task in children])


async def all_done(*coros):
    """Run coroutines concurrently until all of them are done.

    Return a tuple of the finished tasks in argument order.  A child's
    exception or cancellation stays in its task and is never raised
    here.  If the awaiting task is cancelled, the children are cancelled
    and awaited first.  In that case their exceptions are discarded.
    """
    _check_coros('all_done', coros)
    group = TaskGroup()
    group._keep_child_errors = True
    async with group:
        children = _create_children(group, coros)
    return tuple(children)


def _any_of_done(group, winners, task):
    if not winners and not task.cancelled() and task.exception() is None:
        winners.append(task)
        # Don't use group.cancel(): it also cancels the awaiting task,
        # and if that task is already being cancelled the group
        # re-raises CancelledError and loses the winner.
        if not group._aborting:
            group._abort()


async def any_of(*coros):
    """Return (index, result) of the first coroutine to succeed.

    The other children are cancelled and awaited.  If a child succeeds,
    the other children's exceptions are discarded; use as_done() to see
    them.  If every child fails, the failures are raised as an
    ExceptionGroup; a child cancelled from outside counts as a failure
    (ChildCancelledError).
    """
    _check_coros('any_of', coros)
    if not coros:
        raise ValueError('any_of() requires at least one coroutine')
    group = TaskGroup()
    group._keep_child_errors = True
    winners = []  # the first child to succeed, if any
    async with group:
        children = _create_children(group, coros)
        on_done = functools.partial(_any_of_done, group, winners)
        for task in children:
            task.add_done_callback(on_done)
        del task
    if winners:
        return children.index(winners[0]), winners[0].result()
    errors = [_child_cancelled_error(t) if t.cancelled()
              else t.exception()
              for t in children]
    try:
        raise BaseExceptionGroup('all coroutines failed in any_of()', errors)
    finally:
        errors = None


class TaskBag:
    """Asynchronous context manager and iterator returned by as_done().

    Use `as_done()` rather than instantiating this class directly.
    """

    # Note: the class is final, it is not intended for inheritance.

    def __init__(self, coros):
        _check_coros('as_done', coros)
        self._coros = coros
        self._group = None
        self._cancelling = 0
        self._exited = False
        self._done = collections.deque()
        self._waiter = None
        self._remaining = len(coros)

    __class_getitem__ = classmethod(GenericAlias)

    def __repr__(self):
        if self._exited:
            state = 'exited'
        elif self._group is None:
            state = 'created'
        elif self._group._aborting:
            state = 'cancelling'
        else:
            state = 'entered'
        info = ['']
        if self._remaining:
            info.append(f'remaining={self._remaining}')
        if self._done:
            info.append(f'ready={len(self._done)}')
        info_str = ' '.join(info)
        return f'<TaskBag [{state}]{info_str}>'

    async def __aenter__(self):
        if self._group is not None or self._exited:
            raise RuntimeError('as_done() has already been used')
        group = TaskGroup()
        group._keep_child_errors = True
        await group.__aenter__()
        self._cancelling = _delivered_cancellations(group._parent_task)
        self._group = group
        coros, self._coros = self._coros, None
        try:
            children = _create_children(group, coros)
        except BaseException as exc:
            # __aexit__() is not called if __aenter__() fails: clean up here.
            await self.__aexit__(type(exc), exc, None)
            raise
        for task in children:
            task.add_done_callback(self._on_done)
        return self

    async def __aexit__(self, et, exc, tb):
        tb = None
        group = self._group
        self._exited = True
        self._done.clear()
        if self._waiter is not None and not self._waiter.done():
            # Another task is iterating; don't leave it waiting forever.
            self._waiter.set_result(None)
        # Leaving the block, by break or otherwise, cancels what is left.
        if not group._aborting:
            group._abort()
        # Not always the task that entered the block: an asynchronous
        # generator can be closed by another task.
        task = tasks.current_task(group._loop)
        try:
            if et is None or issubclass(et, exceptions.CancelledError):
                return await group.__aexit__(et, exc, None)
            # Children's errors stay in their tasks, so an error from the
            # block is the only one to report: raise it as is, not grouped.
            if task is None:
                cancelling = 0
            elif (task is group._parent_task
                  and not issubclass(et, GeneratorExit)):
                cancelling = self._cancelling
            else:
                # Cancellations received before closing the generator
                # are not ours to repeat.
                cancelling = _delivered_cancellations(task)
            try:
                await group.__aexit__(None, None, None)
            except exceptions.CancelledError:
                pass
            if task is not None and task.cancelling() > cancelling:
                # The error from the block has priority over a cancellation
                # received inside the block or while leaving it.  Like
                # TaskGroup, re-cancel the task, keeping the cancel count
                # stable.
                task.uncancel()
                task.cancel()
            return False
        finally:
            # Prevent reference cycles through the traceback, like TaskGroup.
            exc = None
            task = None

    def create_task(self, coro, **kwargs):
        """Create one more child task and return it.

        Similar to `asyncio.create_task`.  The task is yielded when it is
        done, like the others.  Children can be added from the block or
        from another child, even after iteration has ended: a new
        "async for" then yields them.
        """
        if self._group is None:
            msg = 'as_done() has not been entered'
        elif self._exited:
            msg = 'as_done() is finished'
        elif self._group._aborting:
            msg = 'as_done() is shutting down'
        else:
            msg = None
        if msg is not None:
            coro.close()
            raise RuntimeError(msg)
        task = self._group.create_task(coro, **kwargs)
        self._remaining += 1
        task.add_done_callback(self._on_done)
        try:
            return task
        finally:
            # Prevent a reference cycle, like TaskGroup.create_task().
            del task

    def cancel(self):
        """Cancel the children that are still running.

        Unlike TaskGroup.cancel(), the task running the block is not
        cancelled.  Iteration goes on until every child is done, so
        results that arrive late, and the cancelled tasks, are still
        yielded and can be cleaned up.  No more children can be added.
        Calling it again, or after the block has exited, does nothing.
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
        if self._group is None and not self._exited:
            # "async for" without "async with": the error below is enough,
            # don't let the coroutines warn about never being awaited.
            self._exited = True
            coros, self._coros = self._coros, None
            for coro in coros:
                coro.close()
        self._check_active()
        # A cancelled waiter belongs to a task that is no longer iterating.
        if self._waiter is not None and not self._waiter.cancelled():
            raise RuntimeError('as_done() is already being iterated')
        if not self._remaining:
            raise StopAsyncIteration
        if not self._done:
            # Keep the waiter until this task resumes, so that nobody else
            # can take the result that wakes it.
            self._waiter = waiter = self._group._loop.create_future()
            try:
                await waiter
            finally:
                if self._waiter is waiter:
                    self._waiter = None
            # The block may have exited in the meantime.
            self._check_active()
        self._remaining -= 1
        return self._done.popleft()

    def _check_active(self):
        if self._group is None or self._exited:
            raise RuntimeError(
                'as_done() can only be iterated inside its "async with" block')


def as_done(*coros):
    """Run coroutines concurrently and yield their tasks as they finish.

        async with asyncio.as_done(coro1, coro2) as done_tasks:
            async for task in done_tasks:
                ...

    Iteration stops when every child has been yielded, including those
    added meanwhile by done_tasks.create_task().

    A child's exception or cancellation stays in its task and is never
    raised here.  Leaving the block, for any reason, cancels the
    unfinished children and waits for them.  To stop early but still
    see every result, for example to close the losers of a race, call
    done_tasks.cancel() and keep iterating.
    """
    return TaskBag(coros)
