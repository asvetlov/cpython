"""Tests for the size class freelists of the object allocator."""

import re
import textwrap
import unittest
from test import support
from test.support import script_helper

if support.with_pymalloc():
    ALLOCATORS = ('pymalloc', 'pymalloc_debug', 'malloc')
elif support.Py_GIL_DISABLED:
    # It only supports mimalloc
    ALLOCATORS = ('default', 'debug')
else:
    ALLOCATORS = ('malloc', 'malloc_debug')

# Prints the state of the freelists to stderr after a "== NAME" line
PRELUDE = """
import gc, sys

def dump(name):
    print("==", name, file=sys.stderr, flush=True)
    sys._debugmallocstats()

"""


def with_sized_freelists():
    return (support.with_pymalloc()
            and not support.Py_GIL_DISABLED
            and support.calcobjsize('') == 16)


@support.cpython_only
@support.requires_subprocess()
@unittest.skipUnless(with_sized_freelists(), "needs size class freelists")
class ReuseTests(unittest.TestCase):
    """Check which blocks the freelists hold.  They only take every kind of
    block if the allocator is pymalloc."""

    def run_code(self, code):
        """Return {name: {block size: number of free blocks}}."""
        code = PRELUDE + textwrap.dedent(code)
        _, _, err = script_helper.assert_python_ok(
            '-c', code, PYTHONMALLOC='pymalloc')
        dumps = {}
        for part in err.decode().split('== ')[1:]:
            name, _, text = part.partition('\n')
            dumps[name.strip()] = {
                int(size): int(count) for count, size in
                re.findall(r'(\d+) free blocks \* (\d+) bytes each', text)}
        return dumps

    def check_freed(self, create, *sizes, count=20):
        """Check that freeing count results of create frees as many blocks of
        each size."""
        dumps = self.run_code(f"""
            def create(i):
                return {create}
            create(0)
            objs = [None] * {count}
            for i in range({count}):
                objs[i] = create(i)
            dump("before")
            for i in range({count}):
                objs[i] = None
            dump("after")
        """)
        for size in sizes:
            with self.subTest(create=create, size=size):
                freed = dumps['after'][size] - dumps['before'][size]
                # Leave room for what dump() itself uses
                self.assertGreaterEqual(freed, count - 5)

    def test_classes(self):
        dumps = self.run_code("dump('x')")
        self.assertEqual(sorted(dumps['x']), list(range(16, 513, 16)))

    def test_smallest_class(self):
        self.check_freed("object()", 16)

    def test_list_items(self):
        self.check_freed("[i, i, i, i]", 32, 64)
        self.check_freed("[None] * 20", 160)
        self.check_freed("[None] * 64", 512)

    def test_dict_keys(self):
        # 32 bytes of header, then 1-byte indices and the entries
        self.check_freed("{'a': i}", 128)
        self.check_freed("{1: i}", 160)
        self.check_freed("{str(j): i for j in range(9)}", 208)
        self.check_freed("{'a': i}.copy()", 128)

    def test_writers(self):
        # Nested, so that they are all in use at once
        dumps = self.run_code("""
            class Nested:
                def __init__(self, depth):
                    self.depth = depth
                def __bytes__(self):
                    if self.depth == 0:
                        return b'x'
                    return b'<%b>' % Nested(self.depth - 1)
            gc.collect()
            dump("before")
            assert bytes(Nested(20)) == b'<' * 20 + b'x' + b'>' * 20
            dump("after")
        """)
        # sizeof(PyBytesWriter)
        freed = dumps['after'][288] - dumps['before'][288]
        self.assertGreaterEqual(freed, 15)

    def test_list_growth_returns_blocks(self):
        # Growing past the largest class must not lose the old block
        dumps = self.run_code("""
            lists = [[None] * 64 for i in range(20)]
            dump("before")
            for x in lists:
                x.append(None)
            dump("after")
        """)
        freed = dumps['after'][512] - dumps['before'][512]
        self.assertGreaterEqual(freed, 15)

    def test_limit(self):
        # The freelists don't keep an unlimited amount of memory
        dumps = self.run_code("""
            objs = [object() for i in range(200_000)]
            del objs
            dump("after")
        """)
        self.assertLess(dumps['after'][16], 100_000)

    def test_full_collection_clears(self):
        dumps = self.run_code("""
            objs = [object() for i in range(1000)]
            del objs
            dump("before")
            gc.collect()
            dump("after")
        """)
        self.assertGreaterEqual(dumps['before'][16], 1000)
        self.assertLess(dumps['after'][16], 100)


@support.cpython_only
@support.requires_subprocess()
class IntegrityTests(unittest.TestCase):
    """Reuse blocks in ways that corrupt memory if one joins a class larger
    than itself."""

    def check(self, code):
        for allocator in ALLOCATORS:
            with self.subTest(allocator=allocator):
                script_helper.assert_python_ok(
                    '-c', PRELUDE + textwrap.dedent(code),
                    PYTHONMALLOC=allocator)

    def test_list_resize(self):
        # Cross the borders between classes, and that of the largest one
        self.check("""
            import random
            rnd = random.Random(12345)
            sizes = (0, 1, 2, 3, 5, 9, 30, 62, 63, 64, 65, 66, 80, 200)
            for i in range(300):
                if i % 50 == 0:
                    gc.collect()
                x, expected = [], ()
                for _ in range(30):
                    n = rnd.choice(sizes)
                    match rnd.randrange(7):
                        case 0:
                            x.extend(range(n))
                            expected += tuple(range(n))
                        case 1:
                            x.append(n)
                            expected += (n,)
                        case 2:
                            del x[n:]
                            expected = expected[:n]
                        case 3:
                            x[:n] = [7] * (n // 2)
                            expected = (7,) * (n // 2) + expected[n:]
                        case 4:
                            x = [None] * n
                            expected = (None,) * n
                        case 5:
                            x = x[::-1]
                            expected = expected[::-1]
                        case 6:
                            x.clear()
                            expected = ()
                    assert tuple(x) == expected
        """)

    def test_list_changed_by_sort(self):
        self.check("""
            for n in (3, 40, 64, 70):
                x = list(range(n))
                def key(value):
                    x.extend(range(n))
                    return value
                try:
                    x.sort(key=key)
                except ValueError:
                    pass
                else:
                    raise AssertionError("ValueError not raised")
                assert x == list(range(n))
        """)

    def test_dict_resize(self):
        self.check("""
            for n in range(70):
                for key in (int, str):
                    d = {}
                    for i in range(n):
                        d[key(i)] = i
                        c = d.copy()
                        assert c == d
                    for i in range(0, n, 2):
                        del d[key(i)]
                    d[None] = 1
                    assert len(d) == n // 2 + 1
        """)

    def test_shared_keys(self):
        self.check("""
            for n in range(40):
                class C:
                    pass
                objs = [C() for i in range(5)]
                for obj in objs:
                    for i in range(n):
                        setattr(obj, f'a{i}', i)
                dicts = [obj.__dict__.copy() for obj in objs]
                objs = [obj.__dict__ for obj in objs]
                assert objs == dicts
        """)

    def test_shrunk_objects(self):
        # The size of these objects no longer tells that of their first block
        self.check("""
            for i in range(3000):
                n = i % 500
                data = b'x' * n
                # A bytes object that is allocated larger, then resized
                a = bytes(iter(data))
                b = data.decode().join('ab')
                c = (1 << n) * (1 << n) - (1 << 2 * n) + i
                new = [bytes([j]) * n for j in range(4)]
                assert a == data
                assert b == 'a' + 'x' * n + 'b'
                assert c == i
                assert new == [bytes([j]) * n for j in range(4)]
        """)

    def test_frames(self):
        # Generators and frames of different sizes
        self.check("""
            def make(n):
                names = ''.join(f'v{i} = {i}; ' for i in range(n))
                ns = {}
                exec(f'def gen():\\n {names}yield {n}\\n'
                     f'def frame():\\n {names}return sys._getframe()\\n'
                     f'async def coro():\\n {names}return {n}',
                     globals(), ns)
                return ns['gen'], ns['frame'], ns['coro']

            funcs = [make(n) for n in range(0, 60, 3)]
            for _ in range(50):
                for n, (gen, frame, coro) in enumerate(funcs):
                    n *= 3
                    assert list(gen()) == [n]
                    unfinished = gen()
                    next(unfinished)
                    assert len(frame().f_locals) == n
                    try:
                        coro().send(None)
                    except StopIteration as exc:
                        assert exc.value == n
                    del unfinished
        """)

    def test_class_assignment(self):
        self.check("""
            class A:
                def __init__(self):
                    self.x = [1]
            class B(A):
                pass
            for i in range(2000):
                obj = A()
                obj.__class__ = B
                del obj
                obj = B()
                assert obj.x == [1]
        """)

    def test_reuse_triggers_collections(self):
        # Containers in blocks from a freelist still count for the GC, even
        # if other objects of their size keep the freelist from running empty
        self.check("""
            size = sys.getsizeof([]) - sys.getsizeof(b'')
            others = [bytes([i % 256]) * size for i in range(50_000)]
            gc.collect()
            before = gc.get_stats()[0]['collections']
            for i in range(50_000):
                others[i] = None
                x = []
                x.append(x)
            assert gc.get_stats()[0]['collections'] - before >= 15
        """)


if __name__ == "__main__":
    unittest.main()
