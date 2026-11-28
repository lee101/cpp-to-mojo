# cpprt: the cpp-to-mojo runtime (C++ object model + std library subset).
#
# Sits next to c2mojo's crt.mojo and builds on its pointer model (CPtr, CFn, the shadow
# stack). Containers keep their elements in heap memory owned through CPtr, like libc++.

from std.ffi import external_call, _Global
from std.memory import Pointer
from std.sys import size_of, align_of
from std.os import abort
from crt import *


# ----------------------------------------------------------------------------- object lifetime


@always_inline
def cpp_init_at[T: Movable](p: CPtr[T], var v: T):
    """Construct into uninitialised memory (placement new of an already-built value)."""
    p.ptr().unsafe_write(v^)


@always_inline
def cpp_destroy_at[T: Deinitable](p: CPtr[T]):
    """Run the destructor of the object at p (it stays allocated)."""
    p.ptr().unsafe_deinit_pointee()


@always_inline
def cpp_new[T: Movable](var v: T) -> CPtr[T]:
    """`new T(...)`: heap storage + the constructed value."""
    var sz = size_of[T]()
    if sz < 1:
        sz = 1
    var p = CPtr[T](addr=external_call["calloc", Int](1, sz))
    if not p:
        abort("cpp-to-mojo: out of memory")
    p.ptr().unsafe_write(v^)
    return p


@always_inline
def cpp_delete[T: Deinitable](p: CPtr[T]):
    """`delete p`: destructor, then free (null is a no-op)."""
    if p:
        p.ptr().unsafe_deinit_pointee()
        external_call["free", NoneType](p.addr())


def cpp_new_array[T: Copyable](n: Int, v: T) -> CPtr[T]:
    """`new T[n]`: every element is a copy of v (the default-constructed value). The element
    count lives in a 16-byte header before the elements, like the C++ array cookie."""
    var count = n if n > 0 else 0
    var bytes = 16 + count * size_of[T]()
    var base = external_call["calloc", Int](1, bytes)
    if base == 0:
        abort("cpp-to-mojo: out of memory")
    CPtr[Int](addr=base)[] = count
    var p = CPtr[T](addr=base + 16)
    for i in range(count):
        (p + i).ptr().unsafe_write(v.copy())
    return p


def _new_array_storage[T: AnyType](n: Int) -> CPtr[T]:
    var count = n if n > 0 else 0
    var base = external_call["calloc", Int](1, 16 + count * size_of[T]())
    if base == 0:
        abort("cpp-to-mojo: out of memory")
    CPtr[Int](addr=base)[] = count
    return CPtr[T](addr=base + 16)


def cpp_new_array_default[T: Defaultable & Movable & Deinitable](n: Int) -> CPtr[T]:
    """`new T[n]`: each element default-constructed (the constructor runs n times)."""
    var p = _new_array_storage[T](n)
    for i in range(n):
        (p + i).ptr().unsafe_write(T())
    return p


def cpp_new_array_list[T: Movable & Deinitable](n: Int, var items: List[T]) -> CPtr[T]:
    """`new T[n]{a, b, ...}` with all n elements given."""
    var p = _new_array_storage[T](n)
    var i = len(items) - 1
    while i >= 0:
        (p + i).ptr().unsafe_write(items.pop())
        i -= 1
    return p


def cpp_delete_array[T: Deinitable](p: CPtr[T]):
    """`delete[] p`: destroy every element (count from the header), then free."""
    if not p:
        return
    var base = p.addr() - 16
    var count = CPtr[Int](addr=base)[]
    var i = count - 1
    while i >= 0:  # C++ destroys array elements in reverse order
        (p + i).ptr().unsafe_deinit_pointee()
        i -= 1
    external_call["free", NoneType](base)


@always_inline
def cpp_assign[T: ImplicitlyCopyable & Deinitable](mut x: T, v: T) -> T:
    """Class assignment used as an expression: assigns, and yields (a copy of) the new value."""
    x = v
    return x


def todo_ptr[T: AnyType](msg: StaticString) -> CPtr[T]:
    abort(String("TODO(cpp-to-mojo): ", msg))


# ----------------------------------------------------------------------------- std::vector


struct CppVector[T: Copyable & Deinitable](ImplicitlyCopyable, Movable, Sized):
    """std::vector<T>: contiguous heap storage; iterators are CPtr[T] like libc++'s pointers."""

    var _data: CPtr[Self.T]
    var _size: Int
    var _cap: Int

    def __init__(out self):
        self._data = CPtr[Self.T]()
        self._size = 0
        self._cap = 0

    def __init__(out self, n: Int, v: Self.T):
        self._data = CPtr[Self.T]()
        self._size = 0
        self._cap = 0
        self.reserve(n)
        for i in range(n):
            (self._data + i).ptr().unsafe_write(v.copy())
        self._size = n

    @staticmethod
    def of(var items: List[Self.T]) -> Self:
        var v = Self()
        v.reserve(len(items))
        for i in range(len(items)):
            v.push_back(items[i])
        return v^

    def __init__(out self, *, copy: Self):
        self._data = CPtr[Self.T]()
        self._size = 0
        self._cap = 0
        self.reserve(copy._size)
        for i in range(copy._size):
            (self._data + i).ptr().unsafe_write(copy._data[i].copy())
        self._size = copy._size

    def __deinit__(deinit self):
        var i = self._size - 1
        while i >= 0:  # libc++ destroys from the back
            (self._data + i).ptr().unsafe_deinit_pointee()
            i -= 1
        if self._data:
            external_call["free", NoneType](self._data.addr())

    def __len__(self) -> Int:
        return self._size

    @always_inline
    def size(self) -> UInt64:
        return UInt64(self._size)

    @always_inline
    def capacity(self) -> UInt64:
        return UInt64(self._cap)

    @always_inline
    def empty(self) -> Bool:
        return self._size == 0

    def reserve(mut self, n: Int):
        if n <= self._cap:
            return
        var nd = CPtr[Self.T](addr=external_call["malloc", Int](n * size_of[Self.T]() + 1))
        for i in range(self._size):
            (nd + i).ptr().unsafe_write((self._data + i).ptr().unsafe_take_pointee())
        if self._data:
            external_call["free", NoneType](self._data.addr())
        self._data = nd
        self._cap = n

    def push_back(mut self, v: Self.T):
        if self._size == self._cap:
            var tmp = v.copy()  # v may alias an element
            self.reserve(8 if self._cap == 0 else self._cap * 2)
            (self._data + self._size).ptr().unsafe_write(tmp^)
        else:
            (self._data + self._size).ptr().unsafe_write(v.copy())
        self._size += 1

    def pop_back(mut self):
        self._size -= 1
        (self._data + self._size).ptr().unsafe_deinit_pointee()

    def clear(mut self):
        var i = self._size - 1
        while i >= 0:
            (self._data + i).ptr().unsafe_deinit_pointee()
            i -= 1
        self._size = 0

    def resize(mut self, n: Int, v: Self.T):
        if n < self._size:
            for i in range(n, self._size):
                (self._data + i).ptr().unsafe_deinit_pointee()
            self._size = n
            return
        self.reserve(n)
        for i in range(self._size, n):
            (self._data + i).ptr().unsafe_write(v.copy())
        self._size = n

    def assign(mut self, n: Int, v: Self.T):
        self.clear()
        self.resize(n, v)

    def shrink_to_fit(mut self):
        pass

    def swap(mut self, mut other: Self):
        var d = self._data
        var s = self._size
        var c = self._cap
        self._data = other._data
        self._size = other._size
        self._cap = other._cap
        other._data = d
        other._size = s
        other._cap = c

    @always_inline
    def __getitem__[I: Indexer](self, i: I) -> ref[MutUntrackedOrigin] Self.T:
        return self._data[i]

    @always_inline
    def front(self) -> ref[MutUntrackedOrigin] Self.T:
        return self._data[0]

    @always_inline
    def back(self) -> ref[MutUntrackedOrigin] Self.T:
        return self._data[self._size - 1]

    @always_inline
    def data(self) -> CPtr[Self.T]:
        return self._data

    @always_inline
    def begin(self) -> CPtr[Self.T]:
        return self._data

    @always_inline
    def end(self) -> CPtr[Self.T]:
        return self._data + self._size

    def insert(mut self, pos: CPtr[Self.T], v: Self.T) -> CPtr[Self.T]:
        var idx = pos - self._data
        var tmp = v.copy()
        if self._size == self._cap:
            self.reserve(8 if self._cap == 0 else self._cap * 2)
        var i = self._size
        while i > idx:
            (self._data + i).ptr().unsafe_write((self._data + i - 1).ptr().unsafe_take_pointee())
            i -= 1
        (self._data + idx).ptr().unsafe_write(tmp^)
        self._size += 1
        return self._data + idx

    def erase(mut self, pos: CPtr[Self.T]) -> CPtr[Self.T]:
        return self.erase_range(pos, pos + 1)

    def erase_range(mut self, first: CPtr[Self.T], last: CPtr[Self.T]) -> CPtr[Self.T]:
        var a = first - self._data
        var b = last - self._data
        var n = b - a
        if n <= 0:
            return first
        for i in range(a, b):
            (self._data + i).ptr().unsafe_deinit_pointee()
        for i in range(b, self._size):
            (self._data + i - n).ptr().unsafe_write((self._data + i).ptr().unsafe_take_pointee())
        self._size -= n
        return self._data + a


# ----------------------------------------------------------------------------- std::string


struct CppString(ImplicitlyCopyable, Movable, Sized, Writable):
    """std::string: NUL-terminated heap bytes (char is Int8, as in the c2mojo pointer model)."""

    var _data: CPtr[Int8]
    var _size: Int
    var _cap: Int

    def __init__(out self):
        self._data = CPtr[Int8]()
        self._size = 0
        self._cap = 0
        self._grow(0)

    def __init__(out self, s: CPtr[Int8]):
        self._data = CPtr[Int8]()
        self._size = 0
        self._cap = 0
        var n = 0
        if s:
            n = Int(external_call["strlen", UInt64](s.addr()))
        self._grow(n)
        if n > 0:
            mem_copy(self._data, s, n)
        self._size = n
        self._data[n] = 0

    def __init__(out self, s: CPtr[Int8], n: Int):
        self._data = CPtr[Int8]()
        self._size = 0
        self._cap = 0
        self._grow(n)
        if n > 0:
            mem_copy(self._data, s, n)
        self._size = n
        self._data[n] = 0

    def __init__(out self, *, n: Int, c: Int8):
        self._data = CPtr[Int8]()
        self._size = 0
        self._cap = 0
        self._grow(n)
        for i in range(n):
            self._data[i] = c
        self._size = n
        self._data[n] = 0

    def __init__(out self, s: String):
        self._data = CPtr[Int8]()
        self._size = 0
        self._cap = 0
        var n = s.byte_length()
        self._grow(n)
        var src = s.unsafe_ptr()
        for i in range(n):
            self._data[i] = Int8(src[unsafe_offset=i])
        self._size = n
        self._data[n] = 0

    def __init__(out self, *, copy: Self):
        self._data = CPtr[Int8]()
        self._size = 0
        self._cap = 0
        self._grow(copy._size)
        if copy._size > 0:
            mem_copy(self._data, copy._data, copy._size)
        self._size = copy._size
        self._data[self._size] = 0

    def __deinit__(deinit self):
        if self._data:
            external_call["free", NoneType](self._data.addr())

    def _grow(mut self, n: Int):
        if self._data and n <= self._cap:
            return
        var cap = self._cap * 2
        if cap < n:
            cap = n
        if cap < 15:
            cap = 15
        var nd = CPtr[Int8](addr=external_call["calloc", Int](1, cap + 1))
        if self._data:
            mem_copy(nd, self._data, self._size + 1)
            external_call["free", NoneType](self._data.addr())
        self._data = nd
        self._cap = cap

    def __len__(self) -> Int:
        return self._size

    @always_inline
    def size(self) -> UInt64:
        return UInt64(self._size)

    @always_inline
    def empty(self) -> Bool:
        return self._size == 0

    @always_inline
    def c_str(self) -> CPtr[Int8]:
        return self._data

    @always_inline
    def data(self) -> CPtr[Int8]:
        return self._data

    @always_inline
    def begin(self) -> CPtr[Int8]:
        return self._data

    @always_inline
    def end(self) -> CPtr[Int8]:
        return self._data + self._size

    @always_inline
    def __getitem__[I: Indexer](self, i: I) -> ref[MutUntrackedOrigin] Int8:
        return self._data[i]

    @always_inline
    def front(self) -> ref[MutUntrackedOrigin] Int8:
        return self._data[0]

    @always_inline
    def back(self) -> ref[MutUntrackedOrigin] Int8:
        return self._data[self._size - 1]

    def clear(mut self):
        self._size = 0
        self._data[0] = 0

    def pop_back(mut self):
        self._size -= 1
        self._data[self._size] = 0

    def push_back(mut self, c: Int8):
        self._grow(self._size + 1)
        self._data[self._size] = c
        self._size += 1
        self._data[self._size] = 0

    def append(mut self, s: CppString) -> ref[self] Self:
        var n = s._size
        var tmp = s.copy()  # s may be self
        self._grow(self._size + n)
        if n > 0:
            mem_copy(self._data + self._size, tmp._data, n)
        deinit(tmp^)  # keep the copy alive until its bytes are copied (Mojo frees at last use)
        self._size += n
        self._data[self._size] = 0
        return self

    def resize(mut self, n: Int, c: Int8 = 0):
        self._grow(n)
        for i in range(self._size, n):
            self._data[i] = c
        self._size = n
        self._data[n] = 0

    def reserve(mut self, n: Int):
        self._grow(n)

    def substr(self, pos: Int, n: Int = -1) -> CppString:
        var p = pos if pos < self._size else self._size
        var m = self._size - p
        if n >= 0 and n < m:
            m = n
        return CppString(self._data + p, m)

    def find(self, s: CppString, pos: Int = 0) -> UInt64:
        var n = s._size
        var i = pos
        while i + n <= self._size:
            var ok = True
            for j in range(n):
                if self._data[i + j] != s._data[j]:
                    ok = False
                    break
            if ok:
                return UInt64(i)
            i += 1
        return UInt64.MAX

    def rfind(self, s: CppString, pos: Int = -1) -> UInt64:
        var n = s._size
        var i = self._size - n
        if pos >= 0 and pos < i:
            i = pos
        while i >= 0:
            var ok = True
            for j in range(n):
                if self._data[i + j] != s._data[j]:
                    ok = False
                    break
            if ok:
                return UInt64(i)
            i -= 1
        return UInt64.MAX

    def compare(self, s: CppString) -> Int32:
        return cpp_str_cmp(self, s)

    def insert(mut self, pos: Int, s: CppString) -> ref[self] Self:
        var tail = self.substr(pos)
        self._size = pos
        self._data[pos] = 0
        _ = self.append(s)
        _ = self.append(tail)
        return self

    def erase(mut self, pos: Int, n: Int = -1) -> ref[self] Self:
        var m = self._size - pos
        if n >= 0 and n < m:
            m = n
        for i in range(pos, self._size - m):
            self._data[i] = self._data[i + m]
        self._size -= m
        self._data[self._size] = 0
        return self

    def write_to(self, mut writer: Some[Writer]):
        writer.write(String(unsafe_from_utf8_ptr=self._data.cast[UInt8]().ptr()))


def cpp_str_cmp(a: CppString, b: CppString) -> Int32:
    var n = a._size if a._size < b._size else b._size
    for i in range(n):
        var x = UInt8(a._data[i])
        var y = UInt8(b._data[i])
        if x != y:
            return -1 if x < y else 1
    if a._size == b._size:
        return 0
    return -1 if a._size < b._size else 1


def cpp_str_concat(a: CppString, b: CppString) -> CppString:
    var r = a.copy()
    _ = r.append(b)
    return r^


def cpp_to_string_i(v: Int64) -> CppString:
    var buf = heap_zeroed[Int8](32)
    _ = external_call["snprintf", Int32, num_fixed_args=3](buf.addr(), 32, c_str("%lld").addr(), v)
    var s = CppString(buf)
    external_call["free", NoneType](buf.addr())
    return s^


def cpp_to_string_u(v: UInt64) -> CppString:
    var buf = heap_zeroed[Int8](32)
    _ = external_call["snprintf", Int32, num_fixed_args=3](buf.addr(), 32, c_str("%llu").addr(), v)
    var s = CppString(buf)
    external_call["free", NoneType](buf.addr())
    return s^


def cpp_to_string_f(v: Float64) -> CppString:
    var buf = heap_zeroed[Int8](512)
    _ = external_call["snprintf", Int32, num_fixed_args=3](buf.addr(), 512, c_str("%f").addr(), v)
    var s = CppString(buf)
    external_call["free", NoneType](buf.addr())
    return s^


def cpp_stoi(s: CppString) -> Int32:
    return Int32(external_call["strtol", Int64](s._data.addr(), 0, Int32(10)))


def cpp_stol(s: CppString) -> Int64:
    return external_call["strtol", Int64](s._data.addr(), 0, Int32(10))


def cpp_stod(s: CppString) -> Float64:
    return external_call["strtod", Float64](s._data.addr(), 0)


def cpp_stof(s: CppString) -> Float32:
    return Float32(external_call["strtod", Float64](s._data.addr(), 0))


# ----------------------------------------------------------------------------- std::array / pair / unique_ptr


struct CppStdArray[T: Copyable & Deinitable, n: Int](ImplicitlyCopyable, Movable):
    """std::array<T, n>."""

    var _a: Array[Self.T, Self.n]

    def __init__(out self, fill: Self.T):
        self._a = Array[Self.T, Self.n](fill=fill)

    def __init__(out self, *, copy: Self):
        self._a = copy._a.copy()

    @staticmethod
    def of(var items: List[Self.T]) -> Self:
        var r = Self(fill=items[0].copy())
        for i in range(Self.n):
            r._a[i] = items[i].copy()
        return r^

    @always_inline
    def __getitem__[I: Indexer](ref self, i: I) -> ref[MutUntrackedOrigin] Self.T:
        return decay(self._a)[i]

    @always_inline
    def size(self) -> UInt64:
        return UInt64(Self.n)

    @always_inline
    def empty(self) -> Bool:
        return Self.n == 0

    @always_inline
    def data(ref self) -> CPtr[Self.T]:
        return decay(self._a)

    @always_inline
    def begin(ref self) -> CPtr[Self.T]:
        return decay(self._a)

    @always_inline
    def end(ref self) -> CPtr[Self.T]:
        return decay(self._a) + Self.n

    def fill(mut self, v: Self.T):
        for i in range(Self.n):
            self._a[i] = v.copy()


struct CppPair[A: Copyable & Deinitable, B: Copyable & Deinitable](ImplicitlyCopyable, Movable):
    """std::pair<A, B>."""

    var first: Self.A
    var second: Self.B

    def __init__(out self, first: Self.A, second: Self.B):
        self.first = first.copy()
        self.second = second.copy()

    def __init__(out self, *, copy: Self):
        self.first = copy.first.copy()
        self.second = copy.second.copy()


struct CppUniquePtr[T: Deinitable](Movable):
    """std::unique_ptr<T>: owns a `cpp_new` allocation; moves are explicit (`take`)."""

    var _p: CPtr[Self.T]

    def __init__(out self):
        self._p = CPtr[Self.T]()

    def __init__(out self, p: CPtr[Self.T]):
        self._p = p

    def __deinit__(deinit self):
        cpp_delete(self._p)

    @always_inline
    def get(self) -> CPtr[Self.T]:
        return self._p

    def release(mut self) -> CPtr[Self.T]:
        var p = self._p
        self._p = CPtr[Self.T]()
        return p

    def reset(mut self, p: CPtr[Self.T] = CPtr[Self.T]()):
        var old = self._p
        self._p = p
        cpp_delete(old)

    def take(mut self) -> Self:
        """`std::move(u)`: the new owner; u becomes null."""
        return Self(self.release())


def cpp_delete_addr[T: Deinitable](a: Int):
    cpp_delete(CPtr[T](addr=a))


struct CppSharedPtr[T: Deinitable](ImplicitlyCopyable, Movable):
    """std::shared_ptr<T>: a pointer plus a heap reference count and a deleter that destroys
    the object as the type it was created with (so shared_ptr<Base> deletes a Derived)."""

    var _p: CPtr[Self.T]
    var _rc: CPtr[Int]
    var _del: CFn[def(Int) thin]

    def __init__(out self):
        self._p = CPtr[Self.T]()
        self._rc = CPtr[Int]()
        self._del = CFn[def(Int) thin]()

    def __init__(out self, p: CPtr[Self.T]):
        self._p = p
        self._rc = heap_zeroed[Int](1)
        self._rc[] = 1
        self._del = CFn[def(Int) thin](cpp_delete_addr[Self.T])

    def __init__(out self, *, raw: CPtr[Self.T], rc: CPtr[Int], deleter: CFn[def(Int) thin]):
        """Share an existing control block (the caller has already counted this owner)."""
        self._p = raw
        self._rc = rc
        self._del = deleter

    def __init__(out self, *, copy: Self):
        self._p = copy._p
        self._rc = copy._rc
        self._del = copy._del
        if self._rc:
            self._rc[] += 1

    def __deinit__(deinit self):
        if self._rc:
            self._rc[] -= 1
            if self._rc[] == 0:
                if self._p:
                    self._del.get()(self._p.addr())
                external_call["free", NoneType](self._rc.addr())

    @always_inline
    def get(self) -> CPtr[Self.T]:
        return self._p

    def use_count(self) -> Int64:
        return Int64(self._rc[]) if self._rc else 0

    def upcast[U: Deinitable](self) -> CppSharedPtr[U]:
        """shared_ptr<Derived> -> shared_ptr<Base> (single inheritance: same address)."""
        if self._rc:
            self._rc[] += 1
        return CppSharedPtr[U](raw=self._p.cast[U](), rc=self._rc, deleter=self._del)

    def reset(mut self):
        self = Self()


# ----------------------------------------------------------------------------- algorithms


@always_inline
def cpp_min[T: Comparable & ImplicitlyCopyable & Deinitable](a: T, b: T) -> T:
    return b if b < a else a


@always_inline
def cpp_max[T: Comparable & ImplicitlyCopyable & Deinitable](a: T, b: T) -> T:
    return b if a < b else a


@always_inline
def cpp_abs[dt: DType](a: Scalar[dt]) -> Scalar[dt]:
    return -a if a < 0 else a


@always_inline
def cpp_swap[T: Movable](mut a: T, mut b: T):
    swap(a, b)


def cpp_sort[T: Comparable & ImplicitlyCopyable & Deinitable](first: CPtr[T], last: CPtr[T]):
    """std::sort (stable merge sort; equal elements keep their order)."""
    var n = last - first
    if n < 2:
        return
    if n <= 16:
        for i in range(1, n):
            var v = first[i]
            var j = i - 1
            while j >= 0 and v < first[j]:
                first[j + 1] = first[j]
                j -= 1
            first[j + 1] = v
        return
    var mid = n // 2
    cpp_sort(first, first + mid)
    cpp_sort(first + mid, last)
    var tmp = CppVector[T]()
    tmp.reserve(n)
    var i = 0
    var j = mid
    while i < mid and j < n:
        if first[j] < first[i]:
            tmp.push_back(first[j])
            j += 1
        else:
            tmp.push_back(first[i])
            i += 1
    while i < mid:
        tmp.push_back(first[i])
        i += 1
    while j < n:
        tmp.push_back(first[j])
        j += 1
    for k in range(n):
        first[k] = tmp[k]


def cpp_reverse[T: Movable](first: CPtr[T], last: CPtr[T]):
    var a = first
    var b = last - 1
    while a < b:
        swap(a[], b[])
        a += 1
        b -= 1


def cpp_fill[T: ImplicitlyCopyable & Deinitable](first: CPtr[T], last: CPtr[T], v: T):
    var p = first
    while p < last:
        p[] = v
        p += 1


def cpp_accumulate[dt: DType](first: CPtr[Scalar[dt]], last: CPtr[Scalar[dt]], init: Scalar[dt]) -> Scalar[dt]:
    var acc = init
    var p = first
    while p < last:
        acc += p[]
        p += 1
    return acc


# ----------------------------------------------------------------------------- iostream


struct CppStreamState(Movable):
    var precision: Int32
    var fixed: Bool
    var scientific: Bool
    var width: Int32
    var fill: Int8
    var boolalpha: Bool
    var hex: Bool
    var left: Bool

    def __init__(out self):
        self.precision = 6
        self.fixed = False
        self.scientific = False
        self.width = 0
        self.fill = 32
        self.boolalpha = False
        self.hex = False
        self.left = False


struct CppStreams(Movable):
    var out: CppStreamState
    var err: CppStreamState

    def __init__(out self):
        self.out = CppStreamState()
        self.err = CppStreamState()


def _make_streams() -> CppStreams:
    return CppStreams()


comptime _STREAMS = _Global["cpp2mojo_streams", _make_streams]


@always_inline
def _streams() -> Pointer[CppStreams, MutUntrackedOrigin]:
    try:
        return _STREAMS.get_or_create_ptr()
    except:
        abort("cpp-to-mojo: stream state unavailable")


struct CppOStream(TrivialRegisterPassable, ImplicitlyCopyable):
    """std::ostream&: a token naming the stream (1 = cout, 2 = cerr)."""

    var fd: Int32

    def __init__(out self, fd: Int32):
        self.fd = fd


@always_inline
def cpp_cout() -> CppOStream:
    return CppOStream(1)


@always_inline
def cpp_cerr() -> CppOStream:
    return CppOStream(2)


def _state(os: CppOStream) -> Pointer[CppStreamState, MutUntrackedOrigin]:
    var s = _streams()
    if os.fd == 2:
        return Pointer(to=s[].err).unsafe_origin_cast[MutUntrackedOrigin]()
    return Pointer(to=s[].out).unsafe_origin_cast[MutUntrackedOrigin]()


def _file(os: CppOStream) -> Int:
    if os.fd == 2:
        return extern_global[Int]("__stderrp")[] if _is_macos() else extern_global[Int]("stderr")[]
    return extern_global[Int]("__stdoutp")[] if _is_macos() else extern_global[Int]("stdout")[]


@always_inline
def _is_macos() -> Bool:
    from std.sys import CompilationTarget

    return CompilationTarget.is_macos()


def _emit(os: CppOStream, s: CPtr[Int8], n: Int):
    """Write with the stream's width / fill / alignment (width resets after each item)."""
    var st = _state(os)
    var w = Int(st[].width)
    st[].width = 0
    var f = _file(os)
    if w > n and not st[].left:
        for _ in range(w - n):
            _ = external_call["fputc", Int32](Int32(st[].fill), f)
    _ = external_call["fwrite", UInt64](s.addr(), 1, n, f)
    if w > n and st[].left:
        for _ in range(w - n):
            _ = external_call["fputc", Int32](Int32(st[].fill), f)


def cpp_put_cstr(os: CppOStream, s: CPtr[Int8]) -> CppOStream:
    if not s:
        return os
    _emit(os, s, Int(external_call["strlen", UInt64](s.addr())))
    return os


def cpp_put_str(os: CppOStream, s: CppString) -> CppOStream:
    _emit(os, s._data, s._size)
    return os


def cpp_put_char(os: CppOStream, c: Int8) -> CppOStream:
    var buf = heap_zeroed[Int8](2)
    buf[0] = c
    _emit(os, buf, 1)
    external_call["free", NoneType](buf.addr())
    return os


def cpp_put_int(os: CppOStream, v: Int64) -> CppOStream:
    var st = _state(os)
    var buf = heap_zeroed[Int8](64)
    var fmt = c_str("%llx") if st[].hex else c_str("%lld")
    var n = external_call["snprintf", Int32, num_fixed_args=3](buf.addr(), 64, fmt.addr(), v)
    _emit(os, buf, Int(n))
    external_call["free", NoneType](buf.addr())
    return os


def cpp_put_uint(os: CppOStream, v: UInt64) -> CppOStream:
    var st = _state(os)
    var buf = heap_zeroed[Int8](64)
    var fmt = c_str("%llx") if st[].hex else c_str("%llu")
    var n = external_call["snprintf", Int32, num_fixed_args=3](buf.addr(), 64, fmt.addr(), v)
    _emit(os, buf, Int(n))
    external_call["free", NoneType](buf.addr())
    return os


def cpp_put_bool(os: CppOStream, v: Bool) -> CppOStream:
    if _state(os)[].boolalpha:
        return cpp_put_cstr(os, c_str("true") if v else c_str("false"))
    return cpp_put_int(os, Int64(1) if v else Int64(0))


def cpp_put_double(os: CppOStream, v: Float64) -> CppOStream:
    var st = _state(os)
    var buf = heap_zeroed[Int8](512)
    var fmt = c_str("%.*f") if st[].fixed else (c_str("%.*e") if st[].scientific else c_str("%.*g"))
    var n = external_call["snprintf", Int32, num_fixed_args=3](buf.addr(), 512, fmt.addr(), st[].precision, v)
    _emit(os, buf, Int(n))
    external_call["free", NoneType](buf.addr())
    return os


def cpp_put_float(os: CppOStream, v: Float64) -> CppOStream:
    return cpp_put_double(os, v)


def cpp_put_ptr(os: CppOStream, a: Int) -> CppOStream:
    var buf = heap_zeroed[Int8](64)
    var n = external_call["snprintf", Int32, num_fixed_args=3](buf.addr(), 64, c_str("%p").addr(), a)
    _emit(os, buf, Int(n))
    external_call["free", NoneType](buf.addr())
    return os


def cpp_endl(os: CppOStream) -> CppOStream:
    _ = cpp_put_char(os, 10)
    _ = external_call["fflush", Int32](_file(os))
    return os


def cpp_flush(os: CppOStream) -> CppOStream:
    _ = external_call["fflush", Int32](_file(os))
    return os


def cpp_fixed(os: CppOStream) -> CppOStream:
    _state(os)[].fixed = True
    _state(os)[].scientific = False
    return os


def cpp_scientific(os: CppOStream) -> CppOStream:
    _state(os)[].scientific = True
    _state(os)[].fixed = False
    return os


def cpp_defaultfloat(os: CppOStream) -> CppOStream:
    _state(os)[].scientific = False
    _state(os)[].fixed = False
    return os


def cpp_boolalpha(os: CppOStream) -> CppOStream:
    _state(os)[].boolalpha = True
    return os


def cpp_noboolalpha(os: CppOStream) -> CppOStream:
    _state(os)[].boolalpha = False
    return os


def cpp_hex(os: CppOStream) -> CppOStream:
    _state(os)[].hex = True
    return os


def cpp_dec(os: CppOStream) -> CppOStream:
    _state(os)[].hex = False
    return os


def cpp_left(os: CppOStream) -> CppOStream:
    _state(os)[].left = True
    return os


def cpp_right(os: CppOStream) -> CppOStream:
    _state(os)[].left = False
    return os


def cpp_setprecision(os: CppOStream, n: Int32) -> CppOStream:
    _state(os)[].precision = n
    return os


def cpp_setw(os: CppOStream, n: Int32) -> CppOStream:
    _state(os)[].width = n
    return os


def cpp_setfill(os: CppOStream, c: Int32) -> CppOStream:
    _state(os)[].fill = Int8(c)
    return os


# ----------------------------------------------------------------------------- exceptions
#
# A C++ exception travels as a Mojo `Error` whose message is "\x01<type tag>\x01<payload>":
# std exceptions carry their what() text, scalars their value, class objects the address of
# a heap copy of the thrown object.


def cpp_exception(tag: StaticString, msg: CPtr[Int8]) -> Error:
    var s = String("\x01", tag, "\x01")
    if msg:
        s += String(unsafe_from_utf8_ptr=msg.cast[UInt8]().ptr())
    return Error(s^)


def cpp_exception_value(tag: StaticString, v: Float64) -> Error:
    return Error(String("\x01", tag, "\x01", v))


def cpp_exception_object(tag: StaticString, addr: Int) -> Error:
    return Error(String("\x01", tag, "\x01", addr))


def cpp_exception_tag(e: Error) -> String:
    var s = String(e)
    if not s.startswith("\x01"):
        return String("mojo")
    var parts = s.split("\x01")
    return String(parts[1])


def _payload(e: Error) -> String:
    var s = String(e)
    var parts = s.split("\x01")
    if len(parts) < 3:
        return s
    var out = String(parts[2])
    for i in range(3, len(parts)):
        out += "\x01"
        out += parts[i]
    return out


def cpp_exception_message(e: Error) -> CppString:
    return CppString(_payload(e))


def cpp_exception_cstr(e: Error) -> CPtr[Int8]:
    """what() of a caught std exception: a C string that stays valid (never freed)."""
    var s = _payload(e)
    var n = s.byte_length()
    var p = heap_zeroed[Int8](n + 1)
    var src = s.unsafe_ptr()
    for i in range(n):
        p[i] = Int8(src[unsafe_offset=i])
    return p


def cpp_exception_number(e: Error) -> Float64:
    try:
        return Float64(_payload(e))
    except:
        return 0.0


def cpp_exception_address(e: Error) -> Int:
    try:
        return Int(_payload(e))
    except:
        return 0


def cpp_terminate(e: Error):
    """An uncaught C++ exception: libc++ prints this and aborts."""
    var tag = cpp_exception_tag(e)
    _ = external_call["fflush", Int32](Int(0))
    var msg = String("libc++abi: terminating due to uncaught exception of type ", tag)
    if tag.startswith("std::"):
        msg += ": "
        msg += _payload(e)
    msg += "\n"
    _ = external_call["write", Int](Int32(2), msg.unsafe_ptr(), msg.byte_length())
    external_call["abort", NoneType]()
