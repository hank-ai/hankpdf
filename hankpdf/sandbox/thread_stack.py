"""Query the size of the native stack of the thread running PDF preparation."""

from __future__ import annotations

import ctypes
import os
import sys
import threading
from functools import cache

from hankpdf.exceptions import HostResourceError


@cache
def _pthread() -> ctypes.CDLL:
    """Bind the host pthread functions once, before passing any native pointers."""
    libc = ctypes.CDLL(None)
    libc.pthread_self.argtypes = []
    libc.pthread_self.restype = ctypes.c_void_p
    if sys.platform == "darwin":
        libc.pthread_get_stacksize_np.argtypes = [ctypes.c_void_p]
        libc.pthread_get_stacksize_np.restype = ctypes.c_size_t
    else:
        libc.pthread_getattr_np.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        libc.pthread_attr_getstacksize.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t)]
        libc.pthread_attr_destroy.argtypes = [ctypes.c_void_p]
    return libc


def require_caller_stack(minimum: int) -> None:
    """Refuse an undersized Linux or macOS thread before a native document read."""
    if sys.platform not in ("darwin", "linux"):
        return
    if sys.platform == "linux" and threading.get_native_id() == os.getpid():
        # The initial Linux stack grows on demand up to RLIMIT_STACK.
        # musl reports only the initial mapping via pthread_getattr_np.
        import resource  # noqa: PLC0415 - Linux only

        size, _ = resource.getrlimit(resource.RLIMIT_STACK)
        if size == resource.RLIM_INFINITY:
            return
    else:
        size = _pthread_stack_size()
    if size < minimum:
        msg = (
            f"the calling thread has {size} bytes of stack and needs at least {minimum}. "
            "Create a thread with a larger stack before calling HankPDF."
        )
        raise HostResourceError(msg)


def _pthread_stack_size() -> int:
    libc = _pthread()
    thread = libc.pthread_self()
    if sys.platform == "darwin":
        size = libc.pthread_get_stacksize_np(thread)
    else:
        # Opaque pthread_attr_t on Linux. This word-aligned buffer accommodates
        # the types of both supported libcs (glibc and musl) on 32/64-bit.
        attr = (ctypes.c_size_t * 256)()
        if libc.pthread_getattr_np(thread, attr):
            msg = "could not read the calling thread's stack attributes"
            raise HostResourceError(msg)
        try:
            value = ctypes.c_size_t()
            if libc.pthread_attr_getstacksize(attr, ctypes.byref(value)):
                msg = "could not read the calling thread's stack size"
                raise HostResourceError(msg)
            size = value.value
        finally:
            libc.pthread_attr_destroy(attr)
    return int(size)
