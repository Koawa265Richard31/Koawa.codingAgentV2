"""跨平台文件描述符独占锁的单点实现：stdlib-only。

交付锁（``workspace.integration``）与工作树操作锁（``workspace.worktree``）
必须使用同一套非阻塞独占语义；此前两处各自维护私有副本。本模块原样下沉
``integration`` 的实现，调用方只负责把 ``OSError`` 翻译成各自的稳定错误码。

不访问文件内容、不持有路径；仅对调用方已打开的 descriptor 加锁/解锁。
"""

from __future__ import annotations

import os


def lock_descriptor(descriptor: int) -> None:
    """对已打开的 descriptor 取非阻塞独占锁；冲突时抛 ``OSError``。"""
    if os.name == "nt":
        import msvcrt

        if os.fstat(descriptor).st_size == 0:
            os.write(descriptor, b"\0")
        os.lseek(descriptor, 0, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        return
    import fcntl

    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)


def unlock_descriptor(descriptor: int) -> None:
    """释放 :func:`lock_descriptor` 取得的锁。"""
    if os.name == "nt":
        import msvcrt

        os.lseek(descriptor, 0, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    fcntl.flock(descriptor, fcntl.LOCK_UN)


__all__ = ["lock_descriptor", "unlock_descriptor"]
