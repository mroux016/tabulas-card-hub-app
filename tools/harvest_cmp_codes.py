from __future__ import annotations

"""
tools/harvest_cmp_codes.py — Offline 2-Pass Consensus Topps CMP Harvester CLI.

Scans local `_B` card back images across `Reference_Library`, `_My_Collection`, and
`Scanner_Prototypes` using 2-pass consensus OCR (Pass 1: raw image/strip; Pass 2: CLAHE +
unsharp contrast-enhanced top & bottom 22% strips) and populates
`<CARDS_BASE_DIR>/Cache/Checklists/cmp_code_index.json` with zero network/web calls.
"""

import argparse
import json
from pathlib import Path
import sys
from typing import Any, Callable, Optional

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from Core.cmp_indexer import (
    enhance_strip_clahe_unsharp,
    extract_cmp_code_from_text,
    get_cmp_index_path,
    harvest_cmp_codes_from_library,
    load_cmp_code_index,
    run_two_pass_consensus_back_ocr,
)


def harvest_cmp_codes(
    reference_dir: Optional[Path | str] = None,
    reviewed_dir: Optional[Path | str] = None,
    prototypes_dir: Optional[Path | str] = None,
    set_filter: Optional[str] = None,
    max_images: Optional[int] = None,
    max_per_subset: int = 3,
    require_consensus: bool = False,
    dry_run: bool = False,
    index_path: Optional[Path | str] = None,
    ocr_lines_fn: Optional[Callable] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    *,
    roots: Optional[list[Path | str]] = None,
    ocr_fn: Optional[Callable] = None,
) -> dict[str, Any]:
    """Programmatic entrypoint for offline 2-pass consensus CMP harvesting."""
    eff_ocr_fn = ocr_lines_fn or ocr_fn
    if roots:
        eff_ref = roots[0] if len(roots) >= 1 else reference_dir
        eff_rev = roots[1] if len(roots) >= 2 else (Path("__unused_rev__"))
        eff_proto = roots[2] if len(roots) >= 3 else (Path("__unused_proto__"))
    else:
        eff_ref = reference_dir
        eff_rev = reviewed_dir
        eff_proto = prototypes_dir
    out = harvest_cmp_codes_from_library(
        reference_dir=eff_ref,
        reviewed_dir=eff_rev,
        prototypes_dir=eff_proto,
        set_filter=set_filter,
        max_images=max_images,
        max_per_subset=max_per_subset,
        require_consensus=require_consensus,
        dry_run=dry_run,
        index_path=index_path,
        ocr_lines_fn=eff_ocr_fn,
        log_cb=log_cb,
    )
    out.setdefault("scanned_backs", int(out.get("images_scanned", 0)))
    out.setdefault("cmp_found", int(out.get("harvested_count", 0)))
    return out


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Offline 2-Pass Consensus Topps CMP Code Harvester (local images only, zero web calls)."
    )
    parser.add_argument("--reference-dir", type=str, default=None, help="Override Reference_Library root directory.")
    parser.add_argument("--reviewed-dir", type=str, default=None, help="Override _My_Collection root directory.")
    parser.add_argument("--prototypes-dir", type=str, default=None, help="Override Scanner_Prototypes directory.")
    parser.add_argument("--index-path", type=str, default=None, help="Override output cmp_code_index.json path.")
    parser.add_argument("--set", dest="set_filter", type=str, default=None, help="Restrict harvesting to a single set.")
    parser.add_argument("--max-images", type=int, default=None, help="Cap total back images scanned.")
    parser.add_argument("--max-per-subset", type=int, default=3, help="Max sample backs per (Set, Subset) before moving on.")
    parser.add_argument(
        "--require-consensus",
        action="store_true",
        help="Only persist CMP codes when Pass 1 and Pass 2 extract the exact same code.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Run OCR without writing cmp_code_index.json.")
    parser.add_argument("--json", action="store_true", help="Emit summary result as JSON to stdout.")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    res = harvest_cmp_codes(
        reference_dir=args.reference_dir,
        reviewed_dir=args.reviewed_dir,
        prototypes_dir=args.prototypes_dir,
        set_filter=args.set_filter,
        max_images=args.max_images,
        max_per_subset=args.max_per_subset,
        require_consensus=args.require_consensus,
        dry_run=args.dry_run,
        index_path=args.index_path,
        log_cb=None if args.json else print,
    )
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(
            f"Done: scanned={res['images_scanned']} harvested={res['harvested_count']} "
            f"consensus={res['consensus_count']} index={res['index_path']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
