"""Cross-platform helper for starting child processes without a Windows console window.

The Hub runs under ``pythonw.exe`` (the desktop shell starts it that way), so it has no console
of its own. On Windows 11, where Windows Terminal is the default console host, any console child
started without ``CREATE_NO_WINDOW`` allocates a fresh visible terminal window and steals
foreground focus. That is what a background ``doubao --export`` poll looked like: a new terminal
window every few seconds while a Doubao session was active.

``CREATE_NO_WINDOW`` is the mechanism used here: Windows does not create a console for the child
at all. A ``STARTUPINFO`` with ``STARTF_USESHOWWINDOW`` / ``SW_HIDE`` is deliberately not used —
it still creates a console and only hides its window (and it also affects a GUI child's first
window). ``CREATE_NO_WINDOW`` combines with non-console flags such as ``CREATE_NEW_PROCESS_GROUP``;
Windows ignores it when ``CREATE_NEW_CONSOLE`` or ``DETACHED_PROCESS`` is also set, because those
flags mean the caller wants a console window, so ``hidden_window_flags`` rejects that combination
instead of silently dropping the guarantee.

Off Windows there is no console-window problem: ``hidden_window_flags`` returns the flags it was
given unchanged and ``hidden_window_kwargs`` omits ``creationflags`` when it is zero, so the
same call sites stay valid for ``subprocess.*`` and ``asyncio.create_subprocess_*`` on POSIX.
"""

from __future__ import annotations

import os
import subprocess
from typing import Dict

# Win32 process creation flags; `subprocess` only exposes them on Windows builds.
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
CREATE_NEW_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010)
DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)

# Windows ignores CREATE_NO_WINDOW when either of these asks for a console instead.
_CONSOLE_WINDOW_FLAGS = CREATE_NEW_CONSOLE | DETACHED_PROCESS


def hidden_window_flags(flags: int = 0) -> int:
    """Return ``flags`` with ``CREATE_NO_WINDOW`` added on Windows.

    Non-Windows returns ``flags`` unchanged. On Windows ``CREATE_NEW_PROCESS_GROUP`` combines
    normally; ``CREATE_NEW_CONSOLE`` and ``DETACHED_PROCESS`` conflict with ``CREATE_NO_WINDOW``
    and raise ``ValueError`` rather than producing a flag combination Windows ignores.
    """
    flags = int(flags or 0)
    if os.name != "nt":
        return flags
    if flags & _CONSOLE_WINDOW_FLAGS:
        raise ValueError(
            "CREATE_NO_WINDOW cannot be combined with CREATE_NEW_CONSOLE or DETACHED_PROCESS "
            f"(creationflags={flags:#x})"
        )
    return flags | CREATE_NO_WINDOW


def hidden_window_kwargs(flags: int = 0) -> Dict[str, int]:
    """Keyword arguments for ``subprocess`` / ``asyncio.create_subprocess_*`` that hide the console.

    On Windows this is ``{"creationflags": hidden_window_flags(flags)}``. Off Windows it is empty
    when ``flags`` is zero, so callers never pass ``creationflags`` where it is not supported.
    """
    resolved = hidden_window_flags(flags)
    return {"creationflags": resolved} if resolved else {}
