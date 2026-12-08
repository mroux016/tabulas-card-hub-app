from __future__ import annotations
# ==============================================================================
# Core/safe_image_io.py - LONG-PATH / UNICODE-SAFE IMAGE READ & ATOMIC WRITE
# v0.29.0-beta.9 (contract C9)
# ==============================================================================
# `cv2.imread` / `cv2.imwrite` silently fail on Windows for non-ASCII paths and paths
# longer than MAX_PATH (260). These helpers decode/encode through numpy buffers and
# write atomically (unique `.tmp` sibling + `os.replace`) so pollers never see torn files.
# ==============================================================================

import os
import threading
from pathlib import Path
from typing import Any, Optional, Sequence

__version__ = "0.29.0-beta.9"

LONG_PATH_THRESHOLD = 240
_WIN_LONG_PREFIX = "\\\\?\\"
_WIN_UNC_LONG_PREFIX = "\\\\?\\UNC\\"


def long_path(p: Any) -> str:
    """Returns an absolute path string, adding the `\\\\?\\` prefix on Windows when len > 240."""
    s = os.fspath(p) if not isinstance(p, str) else p
    if os.name != "nt":
        return str(s)
    if s.startswith(_WIN_LONG_PREFIX):
        return s
    abs_s = os.path.abspath(s)
    if len(abs_s) <= LONG_PATH_THRESHOLD:
        return abs_s
    if abs_s.startswith("\\\\"):
        return _WIN_UNC_LONG_PREFIX + abs_s.lstrip("\\")
    return _WIN_LONG_PREFIX + abs_s


def _cv2():
    import cv2  # local import keeps module importable without OpenCV for path helpers

    return cv2


def imread_safe(path: Any, flags: Optional[int] = None):
    """`cv2.imdecode(np.fromfile(...))` reader. Returns `np.ndarray` or None (never raises)."""
    try:
        import numpy as np

        cv2 = _cv2()
        eff_flags = cv2.IMREAD_COLOR if flags is None else int(flags)
        lp = long_path(path)
        if not os.path.isfile(lp):
            return None
        with open(lp, "rb") as fh:
            buf = np.frombuffer(fh.read(), dtype=np.uint8)
        if buf.size == 0:
            return None
        img = cv2.imdecode(buf, eff_flags)
        return img if img is not None and getattr(img, "size", 0) > 0 else None
    except Exception:
        return None


def imwrite_safe(path: Any, img: Any, params: Optional[Sequence[int]] = None) -> bool:
    """`cv2.imencode` + atomic write (tmp + `os.replace`, retried). Returns True on success (never raises)."""
    tmp_p: Optional[str] = None
    try:
        cv2 = _cv2()
        if img is None or getattr(img, "size", 0) == 0:
            return False
        target = Path(os.fspath(path))
        ext = target.suffix.lower() or ".png"
        ok, enc = cv2.imencode(ext, img, list(params) if params else [])
        if not ok or enc is None:
            return False
        lp_target = long_path(target)
        parent = os.path.dirname(lp_target)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp_p = f"{lp_target}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp_p, "wb") as fh:
            fh.write(enc.tobytes())
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except Exception:
                pass
        last_err: Optional[BaseException] = None
        import time as _t

        for delay in (0.0, 0.01, 0.03, 0.06, 0.12, 0.2):
            if delay:
                _t.sleep(delay)
            try:
                os.replace(tmp_p, lp_target)
                tmp_p = None
                return True
            except (PermissionError, OSError) as exc:
                last_err = exc
        return False if last_err is not None else True
    except Exception:
        return False
    finally:
        if tmp_p is not None:
            try:
                if os.path.exists(tmp_p):
                    os.remove(tmp_p)
            except Exception:
                pass


def pil_open_safe(path: Any):
    """Opens an image with PIL via a long-path-safe file handle (fully loaded; returns None on failure)."""
    try:
        from PIL import Image

        with open(long_path(path), "rb") as fh:
            im = Image.open(fh)
            im.load()
            return im
    except Exception:
        return None


__all__ = ["LONG_PATH_THRESHOLD", "imread_safe", "imwrite_safe", "long_path", "pil_open_safe"]
