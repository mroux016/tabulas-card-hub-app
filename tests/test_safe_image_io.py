from __future__ import annotations

import os
from pathlib import Path

import numpy as np


def test_long_path_threshold_and_idempotency(tmp_path: Path) -> None:
    from Core.safe_image_io import LONG_PATH_THRESHOLD, long_path

    short_p = tmp_path / "short.png"
    res_short = long_path(short_p)
    assert res_short.endswith("short.png")
    if os.name == "nt":
        assert not res_short.startswith("\\\\?\\")

    deep_parts = ["sub_" + ("a" * 35) for _ in range(8)]
    deep_p = tmp_path.joinpath(*deep_parts, "card.png")
    assert len(os.path.abspath(str(deep_p))) > LONG_PATH_THRESHOLD
    res_deep = long_path(deep_p)
    if os.name == "nt":
        assert res_deep.startswith("\\\\?\\")
        assert long_path(res_deep) == res_deep


def test_imread_imwrite_safe_roundtrip_unicode_and_deep_path(tmp_path: Path) -> None:
    from Core.safe_image_io import imread_safe, imwrite_safe

    img = np.zeros((48, 64, 3), dtype=np.uint8)
    img[:, :, 1] = 180  # green channel

    # Unicode filename
    uni_path = tmp_path / "日本語_選手_カード.png"
    assert imwrite_safe(uni_path, img) is True
    loaded_uni = imread_safe(uni_path)
    assert loaded_uni is not None
    assert loaded_uni.shape == img.shape
    assert np.array_equal(loaded_uni, img)

    # Deep path > 250 chars
    deep_dir = tmp_path.joinpath(*["nested_" + ("x" * 32) for _ in range(8)])
    deep_file = deep_dir / "deep_card_img.png"
    assert len(os.path.abspath(str(deep_file))) > 250
    assert imwrite_safe(deep_file, img) is True
    loaded_deep = imread_safe(deep_file)
    assert loaded_deep is not None
    assert np.array_equal(loaded_deep, img)

    # Zero leftover tmp files
    assert list(deep_dir.glob("*.tmp")) == []

    # Fail-soft on missing/empty/bad inputs
    assert imread_safe(tmp_path / "missing.png") is None
    empty_f = tmp_path / "empty.png"
    empty_f.write_bytes(b"")
    assert imread_safe(empty_f) is None
    assert imwrite_safe(tmp_path / "none.png", None) is False
