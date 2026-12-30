"""Run a command in a pseudo-terminal, for scripts that ask `[ -t 0 ]`."""

from __future__ import annotations

import os


def run_in_pty(args, env, cwd) -> tuple[int, str]:
    """``(exit code, output)`` of *args* run in a real terminal (POSIX only)."""
    import pty

    chunks: list[bytes] = []

    def read(fd):
        data = os.read(fd, 4096)
        chunks.append(data)
        return data

    pid, fd = pty.fork()
    if pid == 0:  # pragma: no cover - the child
        os.chdir(cwd)
        os.execvpe(args[0], args, env)
    while True:
        try:
            if not read(fd):
                break
        except OSError:  # Linux: the child closed the terminal
            break
    _, status = os.waitpid(pid, 0)
    os.close(fd)
    return os.waitstatus_to_exitcode(status), b"".join(chunks).decode("utf-8", "replace")
