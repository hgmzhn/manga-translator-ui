"""Short local commit locks shared by writers of the same destination directory."""

from __future__ import annotations

import logging
import os
import stat
from contextlib import ExitStack, contextmanager


@contextmanager
def _directory_lock(directory: str, identity: tuple[int, int]):
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        # A named mutex survives different TEMP paths and Windows sessions. The
        # kernel retires it when the last handle closes, including after a crash.
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
        api.CreateMutexW.restype = wintypes.HANDLE
        api.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        api.WaitForSingleObject.restype = wintypes.DWORD
        api.ReleaseMutex.argtypes = api.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = api.CreateMutexW(None, False, f"Global\\manga-translator-{identity[0]}-{identity[1]}")
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            result = api.WaitForSingleObject(handle, 30_000)
            if result == 0x102:
                raise TimeoutError(f"Timed out waiting to save in {directory}")
            if result not in (0, 0x80):  # WAIT_OBJECT_0 or WAIT_ABANDONED
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                yield
            finally:
                api.ReleaseMutex(handle)
        finally:
            api.CloseHandle(handle)
    else:
        with _posix_directory_lock(directory):
            yield


@contextmanager
def _posix_directory_lock(directory: str):
    """Use a known child name so writing requires search, not directory listing."""
    import fcntl

    path = os.path.join(directory, ".mt-publish.lock")
    flags = os.O_NOFOLLOW | os.O_NONBLOCK
    while True:
        try:
            fd = os.open(path, flags | os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o666)
            created = True
        except FileExistsError:
            try:
                fd = os.open(path, flags | os.O_RDONLY)
            except FileNotFoundError:
                continue
            created = False
        try:
            held = os.fstat(fd)
            if not stat.S_ISREG(held.st_mode):
                raise OSError(f"Unexpected publication lock: {path}")
            fcntl.flock(fd, fcntl.LOCK_EX)
            # A waiter may acquire an unlinked inode after the previous owner
            # has left. Retry on the current name before entering the commit.
            try:
                if not os.path.samestat(held, os.lstat(path)):
                    continue
            except FileNotFoundError:
                continue
            try:
                yield
            finally:
                if created:
                    try:
                        current = os.lstat(path)
                        if not current.st_size and os.path.samestat(current, held):
                            os.unlink(path)
                    except FileNotFoundError:
                        pass
                    except OSError as exc:
                        logging.getLogger(__name__).warning("Could not retire lock %s: %s", path, exc)
            return
        finally:
            os.close(fd)


@contextmanager
def publication_lock(path: str, *others: str):
    """Lock image, map and project directories in a consistent order, deduplicating aliases."""
    directories = {}
    for target in (path, *others):
        directory = os.path.dirname(os.path.realpath(target))
        info = os.stat(directory)
        directories[(info.st_dev, info.st_ino)] = directory
    with ExitStack() as locks:
        for identity, directory in sorted(directories.items()):
            locks.enter_context(_directory_lock(directory, identity))
        yield
