"""Read a process creation stamp without launching a command."""

import os
import sys

_DARWIN_API = None


def ancestor_snapshot(pid, proc=None):
    """Read only the ancestors used by runtime detection, up to its depth cap."""
    proc_root = "/proc" if proc is None else str(proc)
    snapshot = dict(disabled=False, parents={}, comms={}, cmdlines={})
    for _ in range(40):
        if pid <= 1 or pid in snapshot["parents"]:
            break
        if sys.platform.startswith("linux"):
            folder = os.path.join(proc_root, str(pid))
            with open(os.path.join(folder, "stat"), "rb") as fh:
                stat = fh.read()
            comm, tail = stat.split(b"(", 1)[1].rsplit(b")", 1)
            parent = int(tail.split()[1])
            with open(os.path.join(folder, "cmdline"), "rb") as fh:
                args = fh.read().rstrip(b"\0").replace(b"\0", b" ")
        elif sys.platform == "darwin":
            parent = process_parent(pid)
            if parent is None:
                if snapshot["parents"]:
                    break  # Reached root/system boundary above the user's process tree.
                raise OSError("Cannot resolve ancestor")
            try:
                comm, args = _darwin_command(pid)
            except OSError:
                if snapshot["parents"]:
                    break
                raise
        else:
            raise OSError("Unsupported process API")
        snapshot["parents"][pid] = parent
        snapshot["comms"][pid] = comm.decode("utf-8", "replace")
        snapshot["cmdlines"][pid] = args.decode("utf-8", "replace")
        pid = parent
    return snapshot


def _darwin_command(pid):
    import ctypes

    # KERN_PROCARGS2 returns argc, executable, padding, argv, then environment.
    # Only retain argv. A truncated result must fall back to the system reader.
    mib = (ctypes.c_int * 3)(1, 49, pid)
    size = ctypes.c_size_t(1024 * 1024)
    data = ctypes.create_string_buffer(size.value)
    if ctypes.CDLL(None).sysctl(mib, 3, data, ctypes.byref(size), None, 0) or size.value < 5:
        raise OSError("Cannot read ancestor command")
    argc = ctypes.c_int.from_buffer(data).value
    if not 0 < argc <= size.value:
        raise ValueError("Invalid argument count")
    executable, tail = data[4:size.value].split(b"\0", 1)
    argv = tail.lstrip(b"\0").split(b"\0", argc)
    if len(argv) != argc + 1:
        raise ValueError("Truncated argument list")
    return executable, b" ".join(argv[:argc])


def process_start(pid):
    """Return a comparable stamp for this PID's current process, or None."""
    try:
        pid = int(pid)
        if not 0 < pid < 2**31:
            return None
        if sys.platform.startswith("linux"):
            with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as fh:
                stat = fh.read()
            # The executable name can itself contain spaces and parentheses.
            return stat.rsplit(")", 1)[1].split()[19]
        if sys.platform == "darwin":
            info = _darwin_info(pid)
            if info is not None:
                return f"{info.start_seconds}:{info.start_microseconds}"
        if sys.platform == "win32":
            return _windows_start(pid)
    except (OSError, ValueError, TypeError, IndexError):
        return None
    return None


def process_parent(pid):
    """Read the kernel's parent PID without starting ps in a Stop hook."""
    # A hook run by the warm worker stands in for the host's own child process.
    adopted = getattr(sys, "_token_optimizer_adopted_parent", None)
    if adopted is not None and adopted[0] == pid:
        return adopted[1]
    try:
        if sys.platform.startswith("linux"):
            with open(f"/proc/{int(pid)}/stat", "r", encoding="utf-8", errors="replace") as fh:
                stat = fh.read()
            return int(stat.rsplit(")", 1)[1].split()[1])
        if sys.platform == "darwin":
            info = _darwin_info(int(pid))
            return info.ppid if info is not None else None
    except (OSError, ValueError, TypeError, IndexError):
        pass
    return None


def _darwin_api():
    """Reuse the ABI definition across ancestors, never the PID's contents."""
    global _DARWIN_API
    if _DARWIN_API is not None:
        return _DARWIN_API
    import ctypes

    class ProcBSDInfo(ctypes.Structure):
        # sys/proc_info.h: the fixed-width fields preceding the start timeval.
        _fields_ = [("prefix", ctypes.c_byte * 16), ("ppid", ctypes.c_uint32),
                    ("remaining", ctypes.c_byte * 100),
                    ("start_seconds", ctypes.c_uint64), ("start_microseconds", ctypes.c_uint64)]

    proc_pidinfo = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidinfo
    proc_pidinfo.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int)
    _DARWIN_API = (ProcBSDInfo, proc_pidinfo)
    return _DARWIN_API


def _darwin_info(pid):
    import ctypes

    ProcBSDInfo, proc_pidinfo = _darwin_api()
    info = ProcBSDInfo()
    size = ctypes.sizeof(info)
    if proc_pidinfo(pid, 3, 0, ctypes.byref(info), size) == size:  # PROC_PIDTBSDINFO
        return info
    return None


def _windows_start(pid):
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32")
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
    # PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE
    handle = kernel.OpenProcess(0x1000 | 0x100000, False, pid)
    if not handle:
        return None
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if (kernel.GetProcessTimes(handle, *(ctypes.byref(stamp) for stamp in times))
                and kernel.WaitForSingleObject(handle, 0) == 258):  # WAIT_TIMEOUT: still running
            created = times[0]
            return str((created.dwHighDateTime << 32) | created.dwLowDateTime)
    finally:
        kernel.CloseHandle(handle)
    return None
