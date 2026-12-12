import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile


def update_env(path, values):
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    assignment = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z_0-9]*)\s*=")
    remaining = [line for line in lines if not ((match := assignment.match(line)) and match[1] in values)]
    for key, value in values.items():
        if "\r" in value or "\n" in value:
            raise ValueError("Настройка должна быть в одной строке.")
        escaped = value.replace("\\", "\\\\").replace("'", "\\'")
        remaining.append(f"{key}='{escaped}'")
    with NamedTemporaryFile(mode="w", encoding="utf-8", prefix=".env.", dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write("\n".join(remaining) + "\n")
            file.flush()
            os.fsync(file.fileno())
        except BaseException:
            file.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        if os.name == "nt" and path.exists():
            import ctypes
            from ctypes import wintypes

            replace = ctypes.WinDLL("kernel32", use_last_error=True).ReplaceFileW
            replace.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID)
            replace.restype = wintypes.BOOL
            if not replace(str(path), str(temporary), None, 0, None, None):
                raise ctypes.WinError(ctypes.get_last_error())
        else:
            temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
