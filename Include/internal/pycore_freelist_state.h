#ifndef Py_INTERNAL_FREELIST_STATE_H
#define Py_INTERNAL_FREELIST_STATE_H
#ifdef __cplusplus
extern "C" {
#endif

#ifndef Py_BUILD_CORE
#  error "this header requires Py_BUILD_CORE define"
#endif

#  define PyTuple_MAXSAVESIZE 20     // Largest tuple to save on freelist
#  define Py_tuple_MAXFREELIST 2000  // Maximum number of tuples of each size to save
#  define Py_lists_MAXFREELIST 80
#  define Py_list_iters_MAXFREELIST 10
#  define Py_tuple_iters_MAXFREELIST 10
#  define Py_dicts_MAXFREELIST 80
#  define Py_dictkeys_MAXFREELIST 80
#  define Py_floats_MAXFREELIST 100
#  define Py_complexes_MAXFREELIST 100
#  define Py_ints_MAXFREELIST 100
#  define Py_slices_MAXFREELIST 1
#  define Py_ranges_MAXFREELIST 6
#  define Py_range_iters_MAXFREELIST 6
#  define Py_contexts_MAXFREELIST 255
#  define Py_async_gens_MAXFREELIST 80
#  define Py_async_gen_asends_MAXFREELIST 80
#  define Py_futureiters_MAXFREELIST 255
#  define Py_object_stack_chunks_MAXFREELIST 4
#  define Py_unicode_writers_MAXFREELIST 1
#  define Py_bytes_writers_MAXFREELIST 1
#  define Py_pycfunctionobject_MAXFREELIST 16
#  define Py_pycmethodobject_MAXFREELIST 16
#  define Py_pymethodobjects_MAXFREELIST 20
#  define Py_tracebacks_MAXFREELIST 8

// Size class freelists: not in the free-threaded build (per-kind mimalloc
// heaps), on 32-bit (blocks are 8 bytes apart) nor without pymalloc.
#if !defined(Py_GIL_DISABLED) && SIZEOF_VOID_P > 4 && defined(WITH_PYMALLOC)
#  define _Py_SIZED_FREELISTS 1
#endif
// The classes match pymalloc's
#  define Py_SIZED_FREELIST_ALIGN 16
#  define Py_SIZED_FREELIST_MINSIZE 16
#  define Py_SIZED_FREELIST_MAXSIZE 512
#  define Py_SIZED_FREELIST_CLASSES \
    ((Py_SIZED_FREELIST_MAXSIZE - Py_SIZED_FREELIST_MINSIZE) \
     / Py_SIZED_FREELIST_ALIGN + 1)
// Bytes kept per size class at startup. Collections then move them between
// classes, keeping the total.
#  ifndef Py_sized_MAXFREELIST_BYTES
#    define Py_sized_MAXFREELIST_BYTES (32 * 1024)
#  endif

#  define Py_SIZED_FREELIST_GC_PENDING 256

// A generic freelist of either PyObjects or other data structures.
struct _Py_freelist {
    // Entries are linked together using the first word of the object.
    // For PyObjects, this overlaps with the `ob_refcnt` field or the `ob_tid`
    // field.
    void *freelist;

    // The number of items in the free list or -1 if the free list is disabled
    Py_ssize_t size;
};

// A size class freelist with a limit that collections adapt to its use. It
// counts the free room rather than the entries, so that a push compares with
// zero instead of loading the limit.
struct _Py_sized_freelist {
    void *freelist;
    Py_ssize_t room;      // blocks it may still take, or -1 if disabled
    uint32_t limit;
    uint32_t overflows;   // frees that found the list full
    uint32_t underflows;  // allocations that found it empty
    uint32_t quiet;       // collections in a row without an underflow
    // GC objects taken by the fixed paths minus those they returned, not yet
    // in the generation 0 count. Synced when it reaches
    // Py_SIZED_FREELIST_GC_PENDING or the list runs empty, so that cycles of
    // reused blocks still trigger collections.
    int32_t gc_pending;
};

struct _Py_freelists {
    // Larger than any size class, and not from the object allocator
    struct _Py_freelist object_stack_chunks;
#ifdef _Py_SIZED_FREELISTS
    // For objects of any type and internal structs, by the size of their block
    struct _Py_sized_freelist sized[Py_SIZED_FREELIST_CLASSES];
#else
    struct _Py_freelist floats;
    struct _Py_freelist complexes;
    struct _Py_freelist ints;
    struct _Py_freelist tuples[PyTuple_MAXSAVESIZE];
    struct _Py_freelist lists;
    struct _Py_freelist list_iters;
    struct _Py_freelist tuple_iters;
    struct _Py_freelist dicts;
    struct _Py_freelist dictkeys;
    struct _Py_freelist slices;
    struct _Py_freelist ranges;
    struct _Py_freelist range_iters;
    struct _Py_freelist contexts;
    struct _Py_freelist async_gens;
    struct _Py_freelist async_gen_asends;
    struct _Py_freelist futureiters;
    struct _Py_freelist unicode_writers;
    struct _Py_freelist bytes_writers;
    struct _Py_freelist pycfunctionobject;
    struct _Py_freelist pycmethodobject;
    struct _Py_freelist pymethodobjects;
    struct _Py_freelist tracebacks;
#endif
};

#ifdef __cplusplus
}
#endif
#endif /* !Py_INTERNAL_FREELIST_STATE_H */
