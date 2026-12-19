#!/usr/bin/env python3
"""Build the pre-compiled Tabulas Card Hub frontend bundle via esbuild.

Usage:
    python tools/build_frontend.py                 # Build frontend/dist/app.bundle.js (+ .map)
    python tools/build_frontend.py --check-fresh   # Exit 0 if bundle mtime >= newest source
    python tools/build_frontend.py --no-download   # Fail instead of downloading esbuild.exe
    python tools/build_frontend.py --minify        # Build minified bundle
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FRONTEND_DIR = ROOT / "frontend"
SRC_DIR = FRONTEND_DIR / "src"
ENTRY_FILE = SRC_DIR / "entry.jsx"
DIST_DIR = FRONTEND_DIR / "dist"
BUNDLE_FILE = DIST_DIR / "app.bundle.js"
MAP_FILE = DIST_DIR / "app.bundle.js.map"
LOCAL_BIN_DIR = FRONTEND_DIR / "bin"
LOCAL_ESBUILD_EXE = LOCAL_BIN_DIR / ("esbuild.exe" if os.name == "nt" else "esbuild")

ESBUILD_VERSION = "0.28.2"
ESBUILD_WIN_X64_URL = (
    f"https://registry.npmjs.org/@esbuild/win32-x64/-/win32-x64-{ESBUILD_VERSION}.tgz"
)


def _iter_source_files() -> list[Path]:
    files: list[Path] = []
    app_jsx = ROOT / "App.jsx"
    if app_jsx.exists():
        files.append(app_jsx)
    if SRC_DIR.exists():
        for ext in ("*.js", "*.jsx"):
            files.extend(p for p in SRC_DIR.rglob(ext) if p.is_file())
    return files


def check_fresh() -> int:
    if not BUNDLE_FILE.exists():
        print(f"[build_frontend] STALE: missing {BUNDLE_FILE}")
        return 1
    bundle_mtime = BUNDLE_FILE.stat().st_mtime
    sources = _iter_source_files()
    if not sources:
        print("[build_frontend] WARNING: no frontend source files found")
        return 1
    newest = max(sources, key=lambda p: p.stat().st_mtime)
    newest_mtime = newest.stat().st_mtime
    if bundle_mtime < newest_mtime:
        delta = newest_mtime - bundle_mtime
        print(
            f"[build_frontend] STALE: {newest.relative_to(ROOT)} is {delta:.1f}s newer "
            f"than {BUNDLE_FILE.relative_to(ROOT)}"
        )
        return 1
    print(f"[build_frontend] FRESH: {BUNDLE_FILE.relative_to(ROOT)} is up to date.")
    return 0


def _download_esbuild_win_x64() -> Path:
    LOCAL_BIN_DIR.mkdir(parents=True, exist_ok=True)
    print(f"[build_frontend] Downloading esbuild {ESBUILD_VERSION} from {ESBUILD_WIN_X64_URL} ...")
    with tempfile.TemporaryDirectory(prefix="tabulas_esbuild_") as tmp:
        tgz_path = Path(tmp) / "esbuild.tgz"
        urllib.request.urlretrieve(ESBUILD_WIN_X64_URL, tgz_path)
        with tarfile.open(tgz_path, "r:gz") as tf:
            member = None
            for m in tf.getmembers():
                if m.name.endswith("package/esbuild.exe") or m.name == "package/esbuild.exe":
                    member = m
                    break
            if member is None:
                raise RuntimeError("Could not locate package/esbuild.exe inside downloaded tarball.")
            extracted = tf.extractfile(member)
            if extracted is None:
                raise RuntimeError("Failed to extract package/esbuild.exe from tarball.")
            data = extracted.read()
        tmp_exe = LOCAL_ESBUILD_EXE.with_suffix(".tmp")
        tmp_exe.write_bytes(data)
        tmp_exe.replace(LOCAL_ESBUILD_EXE)
    print(f"[build_frontend] Installed {LOCAL_ESBUILD_EXE}")
    return LOCAL_ESBUILD_EXE


def find_esbuild(no_download: bool = False) -> Path:
    candidates = [
        FRONTEND_DIR / "node_modules" / ".bin" / "esbuild.cmd",
        FRONTEND_DIR / "node_modules" / ".bin" / "esbuild",
    ]
    for cand in candidates:
        if cand.exists():
            return cand

    on_path = shutil.which("esbuild")
    if on_path:
        return Path(on_path)

    if LOCAL_ESBUILD_EXE.exists():
        return LOCAL_ESBUILD_EXE

    if os.name == "nt" and not no_download:
        return _download_esbuild_win_x64()

    raise FileNotFoundError(
        "esbuild binary not found in frontend/node_modules/.bin/, PATH, or frontend/bin/. "
        "Run without --no-download on Windows x64 or install esbuild."
    )


def build_bundle(no_download: bool = False, minify: bool = False) -> int:
    if not ENTRY_FILE.exists():
        print(f"[build_frontend] ERROR: entry file not found: {ENTRY_FILE}", file=sys.stderr)
        return 1

    esbuild = find_esbuild(no_download=no_download)
    DIST_DIR.mkdir(parents=True, exist_ok=True)

    cmd = [
        str(esbuild),
        str(ENTRY_FILE),
        "--bundle",
        "--format=iife",
        "--jsx=transform",
        "--jsx-factory=React.createElement",
        "--jsx-fragment=React.Fragment",
        "--sourcemap",
        "--target=es2020",
        f"--outfile={BUNDLE_FILE}",
    ]
    if minify:
        cmd.append("--minify")

    t0 = time.perf_counter()
    proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    if proc.stdout.strip():
        print(proc.stdout.strip())
    if proc.stderr.strip():
        print(proc.stderr.strip(), file=sys.stderr if proc.returncode != 0 else sys.stdout)

    if proc.returncode != 0:
        print(f"[build_frontend] BUILD FAILED in {elapsed_ms:.1f} ms (exit {proc.returncode})", file=sys.stderr)
        return proc.returncode

    bundle_kb = BUNDLE_FILE.stat().st_size / 1024.0 if BUNDLE_FILE.exists() else 0.0
    map_kb = MAP_FILE.stat().st_size / 1024.0 if MAP_FILE.exists() else 0.0
    print(
        f"[build_frontend] Built {BUNDLE_FILE.relative_to(ROOT)} ({bundle_kb:.1f} KB) "
        f"+ .map ({map_kb:.1f} KB) in {elapsed_ms:.1f} ms"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build Tabulas Card Hub frontend bundle via esbuild.")
    parser.add_argument(
        "--check-fresh",
        action="store_true",
        help="Verify frontend/dist/app.bundle.js is newer than all source files and exit.",
    )
    parser.add_argument(
        "--no-download",
        action="store_true",
        help="Do not auto-download esbuild.exe if missing.",
    )
    parser.add_argument(
        "--minify",
        action="store_true",
        help="Enable esbuild minification.",
    )
    args = parser.parse_args(argv)

    if args.check_fresh:
        return check_fresh()
    return build_bundle(no_download=args.no_download, minify=args.minify)


if __name__ == "__main__":
    raise SystemExit(main())
