"""Event-driven subscription to new, complete lines written by md1d."""

import ctypes
import os


class Journal:
    def __init__(self, loop, callback, path="/var/log/md1/urc.log"):
        self.loop = loop
        self.callback = callback
        self.pending = b""
        self.log = open(path, "rb")
        self.log.seek(0, 2)
        libc = ctypes.CDLL(None, use_errno=True)
        self.fd = libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
        if (
            self.fd < 0
            or libc.inotify_add_watch(self.fd, os.fsencode(self.log.name), 2) < 0
        ):
            err = ctypes.get_errno()
            self.close()
            raise OSError(err, os.strerror(err))
        loop.add_reader(self.fd, self.read)

    def read(self):
        os.read(self.fd, 65536)
        *lines, self.pending = (self.pending + self.log.read()).split(b"\n")
        for line in lines:
            self.callback(line)

    def close(self):
        if self.fd >= 0:
            self.loop.remove_reader(self.fd)
            os.close(self.fd)
            self.fd = -1
        self.log.close()
