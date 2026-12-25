#ifndef Py_INTERNAL_OBJECT_ALLOC_H
#define Py_INTERNAL_OBJECT_ALLOC_H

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

// Size class index, or -1 if none
static inline Py_ssize_t
_Py_SizeClass(size_t size)
{
    // Sizes below the smallest class wrap around and fail the check
    size_t off = size - (Py_SIZED_FREELIST_MINSIZE - Py_SIZED_FREELIST_ALIGN + 1);
    if (off < Py_SIZED_FREELIST_CLASSES * Py_SIZED_FREELIST_ALIGN) {
        return (Py_ssize_t)(off / Py_SIZED_FREELIST_ALIGN);
    }
    return -1;
}

// _Py_SizeClass() without the range check, for sizes known to have a class
static inline Py_ssize_t
_Py_SizeClassOf(size_t size)
{
    assert(_Py_SizeClass(size) >= 0);
    return (Py_ssize_t)((size - (Py_SIZED_FREELIST_MINSIZE
                                 - Py_SIZED_FREELIST_ALIGN + 1))
                        / Py_SIZED_FREELIST_ALIGN);
}

#define _Py_SIZE_CLASS_BYTES(idx) \
    (Py_SIZED_FREELIST_MINSIZE + (size_t)(idx) * Py_SIZED_FREELIST_ALIGN)

// Word of a freed object block that holds the freelist link. Debug builds keep
// the zero refcount in the first one, so that a stray Py_DECREF() still fails.
#ifdef Py_DEBUG
#  define _Py_SIZED_LINK_WORD 1
#else
#  define _Py_SIZED_LINK_WORD 0
#endif

static inline int
_PyObject_SizedPush(struct _Py_sized_freelist *sfl, void *mem)
{
    if (sfl->room > 0) {
        void **link = (void **)mem + _Py_SIZED_LINK_WORD;
        *link = sfl->freelist;
        sfl->freelist = link;
        sfl->room--;
        OBJECT_STAT_INC(to_freelist);
        return 1;
    }
    // Frees while disabled are not overflows
    if (sfl->room == 0) {
        sfl->overflows++;
    }
    return 0;
}

static inline void *
_PyObject_SizedPop(struct _Py_sized_freelist *sfl)
{
    void **link = (void **)sfl->freelist;
    if (link == NULL) {
        sfl->underflows++;
        return NULL;
    }
    sfl->freelist = *link;
    sfl->room++;
    OBJECT_STAT_INC(from_freelist);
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
    for (size_t i = 0; i < n; i += 8) {
        memcpy((char *)dst + i, (const char *)src + i, 8);
    }
}

#ifdef _Py_SIZED_FREELISTS
// Adds gc_pending to the generation 0 count
extern void _PyObject_SizedSyncGC(struct _Py_sized_freelist *sfl);

// For the miss paths of a class size. Not in _PyObject_SizedPop(), so that
// the inlined allocation paths stay small.
static inline void
_PyObject_SizedSyncGCForSize(size_t size)
{
    Py_ssize_t idx = _Py_SizeClassOf(size);
    struct _Py_sized_freelist *sfl = &_Py_freelists_GET()->sized[idx];
    if (sfl->gc_pending != 0) {
        _PyObject_SizedSyncGC(sfl);
    }
}
#endif

// Freelist miss paths, in obmalloc.c. Extension modules can't see them.
#if defined(_Py_SIZED_FREELISTS) && !defined(Py_BUILD_CORE_MODULE)
// Finds the size class of a block in its pymalloc pool, so that nothing in the
// object records it. Call only while the allocator is pymalloc.
extern void _PyObject_FreePooled(void *mem);
extern void *_PyObject_ReallocPooled(void *mem, size_t size);
#ifndef NDEBUG
extern int _PyObject_BlockHasRoom(void *mem, size_t size);
#endif
#endif
#if defined(_Py_SIZED_FREELISTS) \
    && !defined(Py_BUILD_CORE_MODULE) && !defined(Py_STATS)
extern void *_PyObject_MallocMiss(size_t size);
extern void _PyObject_FreeMiss(void *mem);
#elif defined(_Py_SIZED_FREELISTS) && !defined(Py_BUILD_CORE_MODULE)
static inline void *
_PyObject_MallocMiss(size_t size)
{
    _PyObject_SizedSyncGCForSize(size);
    return PyObject_Malloc(size);
}
#  define _PyObject_FreeMiss PyObject_Free
#else
#  define _PyObject_MallocMiss PyObject_Malloc
#  define _PyObject_FreeMiss PyObject_Free
#endif

// Size to request for an object of type tp. The fixed paths below may free one
// of a static type to a size class freelist, so its block must be a whole size
// class. pymalloc sees to that itself. Other types keep the exact size, which
// tracemalloc reports.
static inline size_t
_PyObject_AllocSize(PyTypeObject *tp, size_t size)
{
#ifdef _Py_SIZED_FREELISTS
    if (_PyRuntime.allocators.obj_not_pymalloc
        && size <= Py_SIZED_FREELIST_MAXSIZE
        && !_PyType_HasFeature(tp, Py_TPFLAGS_HEAPTYPE))
    {
        return _Py_SIZE_ROUND_UP(size, Py_SIZED_FREELIST_ALIGN);
    }
#endif
    return size;
}

static inline void *
_PyObject_MallocSized(PyTypeObject *tp, size_t size)
{
#ifdef _Py_SIZED_FREELISTS
    Py_ssize_t idx = _Py_SizeClass(size);
    if (idx >= 0 && !_PyRuntime.allocators.obj_not_pymalloc) {
        void *mem = _PyObject_SizedPop(&_Py_freelists_GET()->sized[idx]);
        if (mem != NULL) {
            return mem;
        }
        return _PyObject_MallocMiss(size);
    }
#endif
    return _PyObject_MallocWithType(tp, size);
}

// mem is the whole block, with the pre-header of a GC object
static inline void
_PyObject_FreeSized(void *mem)
{
#if defined(_Py_SIZED_FREELISTS) && !defined(Py_BUILD_CORE_MODULE)
    if (!_PyRuntime.allocators.obj_not_pymalloc) {
        _PyObject_FreePooled(mem);
        return;
    }
#endif
    PyObject_Free(mem);
}

// Like _PyObject_FreeSized(), for a block known to have room for size bytes.
// Saves finding its pool. A block of a larger class may join a smaller one.
static inline void
_PyObject_FreeKnown(void *mem, size_t size)
{
#if defined(_Py_SIZED_FREELISTS) && !defined(Py_BUILD_CORE_MODULE)
    Py_ssize_t idx = _Py_SizeClass(size);
    if (idx >= 0 && !_PyRuntime.allocators.obj_not_pymalloc) {
        assert(_PyObject_BlockHasRoom(mem, size));
        if (!_PyObject_SizedPush(&_Py_freelists_GET()->sized[idx], mem)) {
            _PyObject_FreeMiss(mem);
        }
        return;
    }
#endif
    PyObject_Free(mem);
}

static inline void *
_PyObject_ReallocSized(void *mem, size_t size)
{
#if defined(_Py_SIZED_FREELISTS) && !defined(Py_BUILD_CORE_MODULE)
    if (_Py_SizeClass(size) >= 0 && !_PyRuntime.allocators.obj_not_pymalloc) {
        return _PyObject_ReallocPooled(mem, size);
    }
#endif
    return PyObject_Realloc(mem, size);
}

#ifdef _Py_SIZED_FREELISTS
// Zeroed memory for an internal struct
static inline void *
_PyMem_CallocSized(size_t size)
{
    // calloc() may get large blocks that are zeroed already
    if (_Py_SizeClass(size) < 0) {
        return PyObject_Calloc(1, size);
    }
    void *mem = _PyObject_MallocSized(NULL, size);
    if (mem != NULL) {
        memset(mem, 0, size);
    }
    return mem;
}

// Resizes a block allocated with old_size bytes, or NULL if that is 0. Unlike
// PyObject_Realloc(), it takes and returns the blocks of the freelists. Sizes
// must be multiples of 8.
static inline void *
_PyMem_ReallocSized(void *mem, size_t old_size, size_t size)
{
    if (_PyRuntime.allocators.obj_not_pymalloc || size == 0
        || (old_size > Py_SIZED_FREELIST_MAXSIZE
            && size > Py_SIZED_FREELIST_MAXSIZE))
    {
        return PyObject_Realloc(mem, size);
    }
    void *new_mem = _PyObject_MallocSized(NULL, size);
    if (new_mem != NULL && mem != NULL) {
        _Py_SizedCopy(new_mem, mem, Py_MIN(old_size, size));
        _PyObject_FreeKnown(mem, old_size);
    }
    return new_mem;
}
#endif

// For internal structs that are not objects. They share the size class freelists
// with objects, so they must come from the object allocator too.
#ifdef _Py_SIZED_FREELISTS
#  define _PyMem_MallocSized(size) _PyObject_MallocSized(NULL, (size))
#  define _PyMem_FreeSized(ptr, size) _PyObject_FreeKnown((ptr), (size))
#else
#  define _PyMem_MallocSized(size) PyMem_Malloc(size)
#  define _PyMem_CallocSized(size) PyMem_Calloc(1, (size))
#  define _PyMem_ReallocSized(ptr, old_size, size) \
    ((void)(old_size), PyMem_Realloc((ptr), (size)))
#  define _PyMem_FreeSized(ptr, size) ((void)(size), PyMem_Free(ptr))
#endif

// For static types with a per-type freelist NAME. GC types must have no
// pre-header but the GC head. The result of the GC variants is not tracked.
#ifdef _Py_SIZED_FREELISTS
// The size class freelists replace NAME, which doesn't exist
#define _Py_FREELIST_NEW(TYPE, NAME, tp) \
    _Py_CAST(TYPE *, _PyObject_NewFixed((tp), sizeof(TYPE)))
#define _Py_FREELIST_GC_NEW(TYPE, NAME, tp) \
    _Py_CAST(TYPE *, _PyObject_GC_NewFixed((tp), sizeof(TYPE)))
// Like _Py_FREELIST_GC_NEW(), but the GC head may be uninitialized: call
// _PyObject_GC_TrackNew() before anything that can run the GC
#define _Py_FREELIST_GC_NEW_RAW(TYPE, NAME, tp) \
    _Py_CAST(TYPE *, _PyObject_GC_NewFixedRaw((tp), sizeof(TYPE)))
#define _Py_FREELIST_DEL(TYPE, NAME, op) \
    _PyObject_FreeFixed(_PyObject_CAST(op), sizeof(TYPE))
#define _Py_FREELIST_GC_DEL(TYPE, NAME, op) \
    _PyObject_GC_FreeFixed(_PyObject_CAST(op), sizeof(TYPE))
// For an internal struct, not an object. Its size must always be the same.
#define _Py_FREELIST_MALLOC(NAME, size) _PyMem_MallocSized(size)
#define _Py_FREELIST_FREE_MEM(NAME, ptr, size) _PyMem_FreeSized((ptr), (size))
#else
#define _Py_FREELIST_NEW(TYPE, NAME, tp) \
    _Py_CAST(TYPE *, _PyFreeList_NewObject(&_Py_freelists_GET()->NAME, \
                                           (tp), sizeof(TYPE)))
#define _Py_FREELIST_GC_NEW(TYPE, NAME, tp) \
    _Py_CAST(TYPE *, _PyFreeList_GC_NewObject(&_Py_freelists_GET()->NAME, \
                                              (tp), sizeof(TYPE)))
#define _Py_FREELIST_GC_NEW_RAW _Py_FREELIST_GC_NEW
#define _PyObject_GC_TrackNew _PyObject_GC_TRACK
#define _Py_FREELIST_DEL(TYPE, NAME, op) \
    _Py_FREELIST_FREE(NAME, op, PyObject_Free)
#define _Py_FREELIST_GC_DEL(TYPE, NAME, op) \
    _Py_FREELIST_FREE(NAME, op, PyObject_GC_Del)
#define _Py_FREELIST_MALLOC(NAME, size) \
    _PyFreeList_Malloc(&_Py_freelists_GET()->NAME, (size))
#define _Py_FREELIST_FREE_MEM(NAME, ptr, size) \
    ((void)(size), _Py_FREELIST_FREE(NAME, ptr, PyMem_Free))
#endif

#ifdef _Py_SIZED_FREELISTS
// Fast path for a compile-time constant size, which includes the pre-header.
// Like the per-type freelists, it keeps blocks of any allocator. All of them are
// whole size classes, so frees don't check the size.

// Miss paths, called with the freelist known to be empty. In the GC variant,
// size excludes the GC head and the result is not tracked.
extern PyObject *_PyObject_NewSized(PyTypeObject *tp, size_t size);
extern PyObject *_PyObject_GC_NewSized(PyTypeObject *tp, size_t size);

// Allocates a block for the miss paths
static inline void *
_PyObject_MallocFixedMiss(PyTypeObject *tp, size_t size)
{
    if (_PyRuntime.allocators.obj_not_pymalloc) {
        _PyObject_SizedSyncGCForSize(size);
        return PyObject_Malloc(_PyObject_AllocSize(tp, size));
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
    _Py_NewReference(op);
    return op;
}

static inline Py_ALWAYS_INLINE int
_PyObject_PushFixed(PyObject *op, size_t presize, size_t size)
{
    Py_ssize_t idx = _Py_SizeClassOf(size);
    return _PyObject_SizedPush(&_Py_freelists_GET()->sized[idx],
                               (char *)op - presize);
}

static inline Py_ALWAYS_INLINE PyObject *
_PyObject_NewFixed(PyTypeObject *tp, size_t size)
{
    PyObject *op = _PyObject_PopFixed(tp, 0, size);
    if (op != NULL) {
        return op;
    }
    return _PyObject_NewSized(tp, size);
}

static inline Py_ALWAYS_INLINE void
_PyObject_FreeFixed(PyObject *op, size_t size)
{
    if (!_PyObject_PushFixed(op, 0, size)) {
        PyObject_Free(op);
    }
}

// In the GC variants, size excludes the GC head.

// Leaves the GC head uninitialized: call _PyObject_GC_TrackNew() next
static inline Py_ALWAYS_INLINE PyObject *
_PyObject_GC_PopFixedRaw(PyTypeObject *tp, size_t size)
{
    assert(_PyType_PreHeaderSize(tp) == sizeof(PyGC_Head));
    PyObject *op = _PyObject_PopFixed(tp, sizeof(PyGC_Head),
                                      sizeof(PyGC_Head) + size);
    if (op != NULL) {
        Py_ssize_t idx = _Py_SizeClassOf(sizeof(PyGC_Head) + size);
        struct _Py_sized_freelist *sfl = &_Py_freelists_GET()->sized[idx];
        if (++sfl->gc_pending >= Py_SIZED_FREELIST_GC_PENDING) {
            // May schedule a collection, but doesn't run it
            _PyObject_SizedSyncGC(sfl);
        }
    }
    return op;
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
    assert(tp->tp_itemsize != 0 || tp->tp_basicsize == (Py_ssize_t)size);
    PyObject *op = _PyObject_GC_PopFixed(tp, size);
    if (op != NULL) {
        return op;
    }
    return _PyObject_GC_NewSized(tp, size);
}

// Leaves the GC head uninitialized on a hit: call _PyObject_GC_TrackNew() next
static inline Py_ALWAYS_INLINE PyObject *
_PyObject_GC_NewFixedRaw(PyTypeObject *tp, size_t size)
{
    assert(tp->tp_basicsize == (Py_ssize_t)size);
    PyObject *op = _PyObject_GC_PopFixedRaw(tp, size);
    if (op != NULL) {
        return op;
    }
    return _PyObject_GC_NewSized(tp, size);
}

// PyObject_GC_Del() for a block whose size class was found full, so that the
// overflow is counted once
extern void _PyObject_GC_DelOverflow(void *op);

static inline Py_ALWAYS_INLINE void
_PyObject_GC_FreeFixed(PyObject *op, size_t size)
{
    assert(!_PyObject_GC_IS_TRACKED(op));
    if (!_PyObject_PushFixed(op, sizeof(PyGC_Head),
                             sizeof(PyGC_Head) + size))
    {
        _PyObject_GC_DelOverflow(op);
    }
    else {
        Py_ssize_t idx = _Py_SizeClassOf(sizeof(PyGC_Head) + size);
        _Py_freelists_GET()->sized[idx].gc_pending--;
    }
}
#else
static inline void *
_PyFreeList_Malloc(struct _Py_freelist *fl, size_t size)
{
    void *mem = _PyFreeList_PopMem(fl);
    return mem != NULL ? mem : PyMem_Malloc(size);
}

static inline Py_ALWAYS_INLINE PyObject *
_PyFreeList_NewObject(struct _Py_freelist *fl, PyTypeObject *tp, size_t size)
{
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
}

// The result is not tracked
static inline Py_ALWAYS_INLINE PyObject *
_PyFreeList_GC_NewObject(struct _Py_freelist *fl, PyTypeObject *tp,
                         size_t size)
{
    assert(tp->tp_basicsize == (Py_ssize_t)size);
    PyObject *op = _PyFreeList_Pop(fl);
    if (op != NULL) {
        return op;
    }
    return _PyObject_GC_New(tp);
}
#endif  // _Py_SIZED_FREELISTS

// PyObject_GC_Del() for an object known to have size bytes, without the
// pre-header
#ifdef _Py_SIZED_FREELISTS
extern void _PyObject_GC_DelKnown(void *op, size_t size);
#else
#  define _PyObject_GC_DelKnown(op, size) ((void)(size), PyObject_GC_Del(op))
#endif

// Default tp_free of non-GC objects
extern void _PyObject_FreeNonGC(void *op);

static inline int
_PyType_FreesSized(PyTypeObject *tp)
{
    return (tp->tp_free == PyObject_GC_Del
            || tp->tp_free == _PyObject_FreeNonGC);
}

#ifdef __cplusplus
}
#endif
#endif  // !Py_INTERNAL_OBJECT_ALLOC_H
