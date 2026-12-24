"""Reads the text of one PDF. Started by pdf_reader.py as a separate process, never imported.

The PDF comes in on stdin and one line of JSON goes out: {"pages": [...]} or {"error": "..."}.
It imports nothing from this project, so it can run without access to our settings.
"""

import io
import json
import logging
import sys


def limit_memory(size: int) -> None:
    """Stop this process from using more than `size` bytes. A small PDF can unpack to gigabytes."""
    if sys.platform != "win32":
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (size, size))
        return

    # Windows has no such call for a process, only for a "job", so this process joins its own.
    import ctypes
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BasicLimits),
            ("IoInfo", ctypes.c_uint64 * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    limit_process_memory = 0x100  # JOB_OBJECT_LIMIT_PROCESS_MEMORY
    extended_limit_information = 9  # JobObjectExtendedLimitInformation

    # The types are declared because ctypes would otherwise cut a 64-bit handle to 32 bits.
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    ]
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]

    limits = ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = limit_process_memory
    limits.ProcessMemoryLimit = size
    job = kernel32.CreateJobObjectW(None, None)
    if not (
        job
        and kernel32.SetInformationJobObject(
            job, extended_limit_information, ctypes.byref(limits), ctypes.sizeof(limits)
        )
        and kernel32.AssignProcessToJobObject(job, kernel32.GetCurrentProcess())
    ):
        raise OSError("the memory limit could not be set")


def read(data: bytes, max_pages: int, max_characters: int) -> dict:
    from pypdf import PdfReader
    from pypdf.errors import LimitReachedError

    try:
        reader = PdfReader(io.BytesIO(data))
        # An empty password opens a file that only forbids printing or copying.
        if reader.is_encrypted and not reader.decrypt(""):
            return {"error": "password"}
        if len(reader.pages) > max_pages:
            return {"error": "pages"}

        pages = []
        characters = 0
        for page in reader.pages:
            # Half of a two-part character is not valid text, and SQLite refuses to store it.
            text = page.extract_text().encode("utf-8", "replace").decode("utf-8")
            characters += len(text)
            if characters > max_characters:
                return {"error": "characters"}
            pages.append(text)
    except LimitReachedError:
        # pypdf's own protection against files that unpack to far too much.
        return {"error": "complex"}
    except MemoryError:
        raise
    except Exception:
        # A damaged file can fail anywhere in pypdf. The message can quote the file, so it stays here.
        return {"error": "damaged"}
    return {"pages": pages}


def main() -> dict:
    memory, pages, characters = map(int, sys.argv[1:])
    try:
        # Before the PDF is touched. Without the limit nothing is read.
        limit_memory(memory)
        return read(sys.stdin.buffer.read(), pages, characters)
    except MemoryError:
        return {"error": "memory"}
    except (OSError, ValueError, ImportError):
        return {"error": "setup"}


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    print(json.dumps(main()))
