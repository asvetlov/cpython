#ifndef Py_INTERNAL_OBJECT_ALLOC_H
#define Py_INTERNAL_OBJECT_ALLOC_H

#include "pycore_bitutils.h"    // _Py_bit_length()
#include "pycore_freelist.h"    // _Py_freelists_GET()
#include "pycore_object.h"      // _PyType_HasFeature()
#include "pycore_pystate.h"     // _PyThreadState_GET()
#include "pycore_runtime.h"     // _PyRuntime
#include "pycore_tstate.h"      // _PyThreadStateImpl

#ifdef __cplusplus
extern "C" {
#endif

#ifndef Py_BUILD_CORE
#  error "this header requires Py_BUILD_CORE define"
#endif

#ifdef Py_GIL_DISABLED
static inline mi_heap_t *
_PyObject_GetAllocationHeap(_PyThreadStateImpl *tstate, PyTypeObject *tp)
{
    struct _mimalloc_thread_state *m = &tstate->mimalloc;
    if (_PyType_HasFeature(tp, Py_TPFLAGS_PREHEADER)) {
        return &m->heaps[_Py_MIMALLOC_HEAP_GC_PRE];
    }
    else if (_PyType_IS_GC(tp)) {
        return &m->heaps[_Py_MIMALLOC_HEAP_GC];
    }
    else {
        return &m->heaps[_Py_MIMALLOC_HEAP_OBJECT];
    }
}
#endif

// Sets the heap used for PyObject_Malloc(), PyObject_Realloc(), etc. calls in
// Py_GIL_DISABLED builds. We use different heaps depending on if the object
// supports GC and if it has a pre-header. We smuggle the choice of heap
// through the _mimalloc_thread_state. In the default build, this simply
// calls PyObject_Malloc().
static inline void *
_PyObject_MallocWithType(PyTypeObject *tp, size_t size)
{
#ifdef Py_GIL_DISABLED
    _PyThreadStateImpl *tstate = (_PyThreadStateImpl *)_PyThreadState_GET();
    struct _mimalloc_thread_state *m = &tstate->mimalloc;
    m->current_object_heap = _PyObject_GetAllocationHeap(tstate, tp);
#endif
    void *mem = PyObject_Malloc(size);
#ifdef Py_GIL_DISABLED
    m->current_object_heap = &m->heaps[_Py_MIMALLOC_HEAP_OBJECT];
#endif
    return mem;
}

static inline void *
_PyObject_ReallocWithType(PyTypeObject *tp, void *ptr, size_t size)
{
#ifdef Py_GIL_DISABLED
    _PyThreadStateImpl *tstate = (_PyThreadStateImpl *)_PyThreadState_GET();
    struct _mimalloc_thread_state *m = &tstate->mimalloc;
    m->current_object_heap = _PyObject_GetAllocationHeap(tstate, tp);
#endif
    void *mem = PyObject_Realloc(ptr, size);
#ifdef Py_GIL_DISABLED
    m->current_object_heap = &m->heaps[_Py_MIMALLOC_HEAP_OBJECT];
#endif
    return mem;
}

// ob_flags & _Py_SIZE_CLASS_MASK is the size class index + 1, or 0 if unknown
#define _Py_SIZE_CLASS_SHIFT 4
static_assert(Py_SIZED_FREELIST_CLASSES
              <= (_Py_SIZE_CLASS_MASK >> _Py_SIZE_CLASS_SHIFT),
              "size class must fit in ob_flags");
static_assert(Py_SIZED_FREELIST_MAXSIZE
              == (Py_SIZED_FREELIST_LINEAR_MAX << Py_SIZED_FREELIST_DOUBLINGS),
              "Py_SIZED_FREELIST_MAXSIZE must be a power of two");

// Size class index, or -1 if none
static inline Py_ssize_t
_Py_SizeClass(size_t size)
{
    // Sizes below the smallest class wrap around and fail the check
    size_t off = size - (Py_SIZED_FREELIST_MINSIZE - Py_SIZED_FREELIST_ALIGN + 1);
    if (off < Py_SIZED_FREELIST_LINEAR_CLASSES * Py_SIZED_FREELIST_ALIGN) {
        return (Py_ssize_t)(off / Py_SIZED_FREELIST_ALIGN);
    }
#if Py_SIZED_FREELIST_MAXSIZE > Py_SIZED_FREELIST_LINEAR_MAX
    if (size - (Py_SIZED_FREELIST_LINEAR_MAX + 1)
        < Py_SIZED_FREELIST_MAXSIZE - Py_SIZED_FREELIST_LINEAR_MAX)
    {
        int log2 = _Py_bit_length((unsigned long)(size - 1)) - 1;
        size_t step = ((size - 1) >> (log2 - Py_SIZED_FREELIST_LOG2_STEPS))
                      & (Py_SIZED_FREELIST_STEPS - 1);
        return (Py_ssize_t)(Py_SIZED_FREELIST_LINEAR_CLASSES
            + (log2 - 9) * Py_SIZED_FREELIST_STEPS + step);
    }
#endif
    return -1;
}
static_assert(Py_SIZED_FREELIST_LINEAR_MAX == 1 << 9, "see log2 - 9 above");

// _Py_SizeClass() without the range check, for sizes known to have a class
static inline Py_ssize_t
_Py_SizeClassOf(size_t size)
{
    assert(_Py_SizeClass(size) >= 0);
#if Py_SIZED_FREELIST_MAXSIZE > Py_SIZED_FREELIST_LINEAR_MAX
    if (size > Py_SIZED_FREELIST_LINEAR_MAX) {
        return _Py_SizeClass(size);
    }
#endif
    return (Py_ssize_t)((size - (Py_SIZED_FREELIST_MINSIZE
                                 - Py_SIZED_FREELIST_ALIGN + 1))
                        / Py_SIZED_FREELIST_ALIGN);
}

// The shift is masked to be a valid constant expression for any idx
#define _Py_SIZE_CLASS_BYTES(idx) \
    ((size_t)(idx) < Py_SIZED_FREELIST_LINEAR_CLASSES \
     ? Py_SIZED_FREELIST_MINSIZE + (size_t)(idx) * Py_SIZED_FREELIST_ALIGN \
     : ((size_t)Py_SIZED_FREELIST_LINEAR_MAX / Py_SIZED_FREELIST_STEPS \
        << ((((size_t)(idx) - Py_SIZED_FREELIST_LINEAR_CLASSES) \
             >> Py_SIZED_FREELIST_LOG2_STEPS) & 15)) \
       * (Py_SIZED_FREELIST_STEPS + 1 \
          + (((size_t)(idx) - Py_SIZED_FREELIST_LINEAR_CLASSES) \
             & (Py_SIZED_FREELIST_STEPS - 1))))

// A table, since division is slow on the free path
static inline Py_ssize_t
_Py_SizedFreeListLimit(Py_ssize_t idx)
{
#define L(i) (uint32_t)((i) < Py_SIZED_FREELIST_CLASSES \
                        ? Py_sized_MAXFREELIST_BYTES / _Py_SIZE_CLASS_BYTES(i) \
                        : 0)
    static const uint32_t limits[] = {
        L(0), L(1), L(2), L(3), L(4), L(5), L(6), L(7), L(8), L(9),
        L(10), L(11), L(12), L(13), L(14), L(15), L(16), L(17), L(18), L(19),
        L(20), L(21), L(22), L(23), L(24), L(25), L(26), L(27), L(28), L(29),
        L(30), L(31), L(32), L(33), L(34), L(35), L(36), L(37), L(38), L(39),
        L(40), L(41), L(42), L(43), L(44), L(45), L(46), L(47), L(48), L(49),
        L(50), L(51), L(52), L(53), L(54), L(55), L(56), L(57), L(58), L(59),
        L(60), L(61), L(62),
    };
#undef L
    static_assert(Py_ARRAY_LENGTH(limits) >= Py_SIZED_FREELIST_CLASSES,
                  "one limit per size class");
    assert(idx >= 0 && idx < Py_SIZED_FREELIST_CLASSES);
    return limits[idx];
}

// Word of a freed object block that holds the freelist link. Debug builds keep
// the zero refcount in the first one, so that a stray Py_DECREF() still fails.
#ifdef Py_DEBUG
#  define _Py_SIZED_LINK_WORD 1
#else
#  define _Py_SIZED_LINK_WORD 0
#endif

static inline int
_PyObject_SizedPush(struct _Py_freelist *fl, void *mem, Py_ssize_t limit)
{
    return _PyFreeList_Push(fl, (void **)mem + _Py_SIZED_LINK_WORD, limit);
}

static inline void *
_PyObject_SizedPop(struct _Py_freelist *fl)
{
    void **link = (void **)_PyFreeList_PopMem(fl);
    if (link == NULL) {
        return NULL;
    }
    void *mem = link - _Py_SIZED_LINK_WORD;
    if (mem == NULL) {
        // Not deduced with -fwrapv: saves the caller a check
        Py_UNREACHABLE();
    }
    return mem;
}

// For small copies, a loop beats the "rep movs" that compilers may emit for
// memcpy().
static inline void
_Py_SizedCopy(void *dst, const void *src, size_t n)
{
    assert(n % 8 == 0);
    if (n > Py_SIZED_FREELIST_LINEAR_MAX) {
        memcpy(dst, src, n);
        return;
    }
    for (size_t i = 0; i < n; i += 8) {
        memcpy((char *)dst + i, (const char *)src + i, 8);
    }
}

// Inline pymalloc for the miss paths: PGO sees too few misses to do it.
// Not for extension modules, which can't see these symbols.
#if defined(_Py_SIZED_FREELISTS) && defined(WITH_PYMALLOC) \
    && !defined(Py_BUILD_CORE_MODULE) && !defined(Py_STATS)
extern void *_PyObject_Malloc(void *ctx, size_t size);
extern void _PyObject_Free(void *ctx, void *p);

static inline void *
_PyObject_MallocMiss(size_t size)
{
    PyMemAllocatorEx *alloc = &_PyRuntime.allocators.standard.obj;
    if (alloc->malloc == _PyObject_Malloc) {
        return _PyObject_Malloc(alloc->ctx, size);
    }
    return PyObject_Malloc(size);
}

static inline void
_PyObject_FreeMiss(void *mem)
{
    PyMemAllocatorEx *alloc = &_PyRuntime.allocators.standard.obj;
    if (alloc->free == _PyObject_Free) {
        _PyObject_Free(alloc->ctx, mem);
        return;
    }
    PyObject_Free(mem);
}
#else
#  define _PyObject_MallocMiss PyObject_Malloc
#  define _PyObject_FreeMiss PyObject_Free
#endif

// While the allocator is hooked, allocates the exact size and the block gets
// no size class.
static inline void *
_PyObject_MallocSized(PyTypeObject *tp, size_t size)
{
#ifdef _Py_SIZED_FREELISTS
    Py_ssize_t idx = _Py_SizeClass(size);
    if (idx >= 0 && !_PyRuntime.allocators.obj_hooked) {
        void *mem = _PyObject_SizedPop(&_Py_freelists_GET()->sized[idx]);
        if (mem != NULL) {
            return mem;
        }
        return _PyObject_MallocMiss(_Py_SIZE_CLASS_BYTES(idx));
    }
#endif
    return _PyObject_MallocWithType(tp, size);
}

// size includes the pre-header. Call after _PyObject_Init(), which clears
// ob_flags.
static inline void
_PyObject_SetSizeClass(PyObject *op, size_t size)
{
#ifdef _Py_SIZED_FREELISTS
    assert((op->ob_flags & _Py_SIZE_CLASS_MASK) == 0);
    Py_ssize_t idx = _Py_SizeClass(size);
    if (idx >= 0 && !_PyRuntime.allocators.obj_hooked) {
        op->ob_flags |= (uint16_t)((idx + 1) << _Py_SIZE_CLASS_SHIFT);
    }
#endif
}

static inline void
_PyObject_ClearSizeClass(PyObject *op)
{
#ifdef _Py_SIZED_FREELISTS
    op->ob_flags &= (uint16_t)~_Py_SIZE_CLASS_MASK;
#endif
}

// mem is the block of op, with its pre-header
static inline void
_PyObject_FreeSized(PyObject *op, void *mem)
{
#ifdef _Py_SIZED_FREELISTS
    size_t cls = (op->ob_flags & _Py_SIZE_CLASS_MASK) >> _Py_SIZE_CLASS_SHIFT;
    if (cls != 0 && !_PyRuntime.allocators.obj_hooked) {
        assert(cls <= Py_SIZED_FREELIST_CLASSES);
        Py_ssize_t limit = _Py_SizedFreeListLimit(cls - 1);
        if (_PyObject_SizedPush(&_Py_freelists_GET()->sized[cls - 1], mem, limit)) {
            return;
        }
    }
#endif
    _PyObject_FreeMiss(mem);
}

// For objects without a pre-header (not GC, no managed dict)
static inline void
_PyObject_FreeObject(void *op)
{
    _PyObject_FreeSized((PyObject *)op, op);
}

// For objects without a pre-header. Call _PyObject_SetSizeClass() on the result.
static inline void *
_PyObject_ReallocSized(PyObject *op, size_t size)
{
#ifdef _Py_SIZED_FREELISTS
    Py_ssize_t idx = _Py_SizeClass(size);
    if (idx >= 0 && !_PyRuntime.allocators.obj_hooked) {
        size = _Py_SIZE_CLASS_BYTES(idx);
        size_t cls = (op->ob_flags & _Py_SIZE_CLASS_MASK) >> _Py_SIZE_CLASS_SHIFT;
        if (cls != 0) {
            size_t old_size = _Py_SIZE_CLASS_BYTES(cls - 1);
            if (size == old_size) {
                return op;
            }
            void *mem = _PyObject_MallocSized(Py_TYPE(op), size);
            if (mem != NULL) {
                _Py_SizedCopy(mem, op, Py_MIN(old_size, size));
                _PyObject_FreeSized(op, op);
            }
            return mem;
        }
    }
#endif
    return PyObject_Realloc(op, size);
}

// For static types with a per-type freelist NAME. GC types must have no
// pre-header but the GC head.
#define _Py_FREELIST_NEW(TYPE, NAME, tp) \
    _Py_CAST(TYPE *, _PyFreeList_NewObject(&_Py_freelists_GET()->NAME, \
                                           (tp), sizeof(TYPE)))
#define _Py_FREELIST_GC_NEW(TYPE, NAME, tp) \
    _Py_CAST(TYPE *, _PyFreeList_GC_NewObject(&_Py_freelists_GET()->NAME, \
                                              (tp), sizeof(TYPE)))
#ifdef _Py_SIZED_FREELISTS
#define _Py_FREELIST_DEL(TYPE, NAME, op) \
    _PyObject_FreeFixed(_PyObject_CAST(op), sizeof(TYPE))
#define _Py_FREELIST_DEL_NOCHECK(TYPE, NAME, op) \
    _PyObject_FreeFixedNoCheck(_PyObject_CAST(op), sizeof(TYPE))
#define _Py_FREELIST_GC_DEL(TYPE, NAME, op) \
    _PyObject_GC_FreeFixed(_PyObject_CAST(op), sizeof(TYPE))
#else
#define _Py_FREELIST_DEL(TYPE, NAME, op) \
    _Py_FREELIST_FREE(NAME, op, PyObject_Free)
#define _Py_FREELIST_DEL_NOCHECK _Py_FREELIST_DEL
#define _Py_FREELIST_GC_DEL(TYPE, NAME, op) \
    _Py_FREELIST_FREE(NAME, op, PyObject_GC_Del)
#endif

#ifdef _Py_SIZED_FREELISTS
// Fast path for a compile-time constant size, which includes the pre-header.
// Like the per-type freelists, it reuses blocks while the allocator is hooked.

#define _Py_SIZE_CLASS_FLAGS(idx) \
    ((uint16_t)(((idx) + 1) << _Py_SIZE_CLASS_SHIFT))

extern void _Py_NewReferenceWithFlags(PyObject *op, uint16_t flags);

// Miss paths, called with the freelist known to be empty. flags is
// _Py_SIZE_CLASS_FLAGS() of the whole block. In the GC variant, size excludes
// the GC head and the result is not tracked.
extern PyObject *_PyObject_NewSized(PyTypeObject *tp, size_t size,
                                    uint16_t flags);
extern PyObject *_PyObject_GC_NewSized(PyTypeObject *tp, size_t size,
                                       uint16_t flags);

// Allocates a block for the miss paths. It has the full class size even while
// the allocator is hooked, so that frees can skip the class check.
static inline void *
_PyObject_MallocFixedMiss(size_t size, uint16_t *flags)
{
    assert(size <= Py_SIZED_FREELIST_LINEAR_MAX);
    assert(*flags == ((_Py_SizeClassOf(size) + 1) << _Py_SIZE_CLASS_SHIFT));
    size = _Py_SIZE_ROUND_UP(size, Py_SIZED_FREELIST_ALIGN);
    if (_PyRuntime.allocators.obj_hooked) {
        return PyObject_Malloc(size);
    }
    return _PyObject_MallocMiss(size);
}

static inline Py_ALWAYS_INLINE PyObject *
_PyObject_PopFixed(PyTypeObject *tp, size_t presize, size_t size)
{
    // The type is not increfed
    assert(!_PyType_HasFeature(tp, Py_TPFLAGS_HEAPTYPE));
    Py_ssize_t idx = _Py_SizeClassOf(size);
    char *mem = (char *)_PyObject_SizedPop(&_Py_freelists_GET()->sized[idx]);
    if (mem == NULL) {
        return NULL;
    }
    PyObject *op = (PyObject *)(mem + presize);
    if (op == NULL) {
        Py_UNREACHABLE();  // see _PyObject_SizedPop()
    }
    Py_SET_TYPE(op, tp);
    _Py_NewReferenceWithFlags(op, _Py_SIZE_CLASS_FLAGS(idx));
    return op;
}

// False if op was allocated while hooked
static inline Py_ALWAYS_INLINE int
_PyObject_HasFixedClass(PyObject *op, size_t size)
{
    Py_ssize_t idx = _Py_SizeClassOf(size);
    return (op->ob_flags & _Py_SIZE_CLASS_MASK) == _Py_SIZE_CLASS_FLAGS(idx);
}

static inline Py_ALWAYS_INLINE int
_PyObject_PushFixedClass(PyObject *op, size_t presize, size_t size)
{
    Py_ssize_t idx = _Py_SizeClassOf(size);
    return _PyObject_SizedPush(&_Py_freelists_GET()->sized[idx],
                               (char *)op - presize,
                               _Py_SizedFreeListLimit(idx));
}

static inline Py_ALWAYS_INLINE int
_PyObject_PushFixed(PyObject *op, size_t presize, size_t size)
{
    return (_PyObject_HasFixedClass(op, size)
            && _PyObject_PushFixedClass(op, presize, size));
}

static inline Py_ALWAYS_INLINE void
_PyObject_FreeFixed(PyObject *op, size_t size)
{
    if (!_PyObject_HasFixedClass(op, size)) {
        _PyObject_FreeObject(op);
    }
    else if (!_PyObject_PushFixedClass(op, 0, size)) {
        PyObject_Free(op);
    }
}

// For a type whose every block is at least its class size: blocks from
// _PyFreeList_NewObject() and, for int, larger ones that shrank to one digit.
static inline Py_ALWAYS_INLINE void
_PyObject_FreeFixedNoCheck(PyObject *op, size_t size)
{
    assert((op->ob_flags & _Py_SIZE_CLASS_MASK) == 0
           || (op->ob_flags & _Py_SIZE_CLASS_MASK)
              >= _Py_SIZE_CLASS_FLAGS(_Py_SizeClassOf(size)));
    if (!_PyObject_PushFixedClass(op, 0, size)) {
        PyObject_Free(op);
    }
}

// In the GC variants, size excludes the GC head.

// Leaves the GC head uninitialized: call _PyObject_GC_TrackNew() next
static inline Py_ALWAYS_INLINE PyObject *
_PyObject_GC_PopFixedRaw(PyTypeObject *tp, size_t size)
{
    assert(_PyType_PreHeaderSize(tp) == sizeof(PyGC_Head));
    return _PyObject_PopFixed(tp, sizeof(PyGC_Head),
                              sizeof(PyGC_Head) + size);
}

// _PyObject_GC_TRACK() for an object with an uninitialized GC head
static inline void
_PyObject_GC_TrackNew(PyObject *op)
{
    PyGC_Head *gc = _Py_AS_GC(op);
    struct _gc_runtime_state *gcstate = &_PyInterpreterState_GET()->gc;
    PyGC_Head *generation0 = gcstate->generation0;
    PyGC_Head *last = (PyGC_Head *)generation0->_gc_prev;
    _PyGCHead_SET_NEXT(last, gc);
    gc->_gc_prev = (uintptr_t)last;
    _PyGCHead_SET_NEXT(gc, generation0);
    generation0->_gc_prev = (uintptr_t)gc;
    gcstate->heap_size++;
}

// The caller sets ob_size of a variable-size object
static inline Py_ALWAYS_INLINE PyObject *
_PyObject_GC_PopFixed(PyTypeObject *tp, size_t size)
{
    PyObject *op = _PyObject_GC_PopFixedRaw(tp, size);
    if (op != NULL) {
        PyGC_Head *gc = _Py_AS_GC(op);
        gc->_gc_next = 0;
        gc->_gc_prev = 0;
    }
    return op;
}

// The result is not tracked
static inline Py_ALWAYS_INLINE PyObject *
_PyObject_GC_NewFixed(PyTypeObject *tp, size_t size)
{
    PyObject *op = _PyObject_GC_PopFixed(tp, size);
    if (op != NULL) {
        return op;
    }
    Py_ssize_t idx = _Py_SizeClassOf(sizeof(PyGC_Head) + size);
    return _PyObject_GC_NewSized(tp, size, _Py_SIZE_CLASS_FLAGS(idx));
}

static inline Py_ALWAYS_INLINE int
_PyObject_GC_PushFixed(PyObject *op, size_t size)
{
    assert(!_PyObject_GC_IS_TRACKED(op));
    return _PyObject_PushFixed(op, sizeof(PyGC_Head),
                               sizeof(PyGC_Head) + size);
}

static inline Py_ALWAYS_INLINE void
_PyObject_GC_FreeFixed(PyObject *op, size_t size)
{
    if (!_PyObject_GC_PushFixed(op, size)) {
        PyObject_GC_Del(op);
    }
}
#endif  // _Py_SIZED_FREELISTS

// The size class freelists replace fl if enabled
static inline Py_ALWAYS_INLINE PyObject *
_PyFreeList_NewObject(struct _Py_freelist *fl, PyTypeObject *tp, size_t size)
{
#ifdef _Py_SIZED_FREELISTS
    (void)fl;
    PyObject *op = _PyObject_PopFixed(tp, 0, size);
    if (op != NULL) {
        return op;
    }
    return _PyObject_NewSized(tp, size,
                              _Py_SIZE_CLASS_FLAGS(_Py_SizeClassOf(size)));
#else
    PyObject *op = _PyFreeList_Pop(fl);
    if (op != NULL) {
        return op;
    }
    op = PyObject_Malloc(size);
    if (op == NULL) {
        return PyErr_NoMemory();
    }
    _PyObject_Init(op, tp);
    return op;
#endif
}

// The result is not tracked
static inline Py_ALWAYS_INLINE PyObject *
_PyFreeList_GC_NewObject(struct _Py_freelist *fl, PyTypeObject *tp,
                         size_t size)
{
    assert(tp->tp_basicsize == (Py_ssize_t)size);
#ifdef _Py_SIZED_FREELISTS
    (void)fl;
    return _PyObject_GC_NewFixed(tp, size);
#else
    PyObject *op = _PyFreeList_Pop(fl);
    if (op != NULL) {
        return op;
    }
    return _PyObject_GC_New(tp);
#endif
}

// Default tp_free of non-GC objects
extern void _PyObject_FreeNonGC(void *op);

static inline int
_PyType_FreesSized(PyTypeObject *tp)
{
    return tp->tp_free == PyObject_GC_Del || tp->tp_free == _PyObject_FreeNonGC;
}

#ifdef __cplusplus
}
#endif
#endif  // !Py_INTERNAL_OBJECT_ALLOC_H
