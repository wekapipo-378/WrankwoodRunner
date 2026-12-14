"""每张画面的整图复制：换成 OpenCV 分条转换后，图像必须和原来一模一样，而且只用 1 个核心。"""

from __future__ import annotations

import cv2
import numpy as np
import pytest

from waa.platform import capture_bus
from waa.platform.capture_bus import bgra_to_bgr


def _bgra(h: int, w: int) -> np.ndarray:
    return np.random.default_rng(h * w).integers(0, 256, (h, w, 4), np.uint8)


@pytest.mark.parametrize(
    ("size", "box"),
    [
        ((1080, 1920), (0, 0, 1080, 1920)),
        ((1119, 1936), (31, 8, 1080, 1920)),  # 窗口模式：带标题栏和边框
        ((760, 1296), (32, 8, 720, 1280)),
        ((2160, 3840), (0, 0, 2160, 3840)),
        ((37, 5), (1, 1, 35, 3)),
    ],
)
def test_same_pixels_as_numpy_copy(size, box):
    buf = _bgra(*size)
    buf.setflags(write=False)  # 截图库给的画面可能是只读的
    y, x, h, w = box
    view = buf[y : y + h, x : x + w]
    out = bgra_to_bgr(view)
    assert np.array_equal(out, view[:, :, :3])
    assert out.flags["C_CONTIGUOUS"]
    assert not np.shares_memory(out, buf)  # 回调结束后原画面会被收回，必须是自己的一份


def test_three_channel_input_is_copied():
    bgr = _bgra(40, 60)[:, :, :3]
    out = bgra_to_bgr(bgr)
    assert np.array_equal(out, bgr) and not np.shares_memory(out, bgr)


@pytest.mark.parametrize("width", [1280, 1920, 3840])
def test_each_strip_is_small_enough_for_one_core(monkeypatch, width: int):
    """OpenCV 超过 65536 个像素就会分给多个核心，实测每张多花约 25 毫秒 CPU，会和游戏抢。"""
    real, sizes = cv2.cvtColor, []

    def spy(src, *args, **kwargs):
        sizes.append(src.shape[0] * src.shape[1])
        return real(src, *args, **kwargs)

    monkeypatch.setattr(capture_bus.cv2, "cvtColor", spy)
    threads = cv2.getNumThreads()
    bgra_to_bgr(_bgra(width * 9 // 16, width))
    assert max(sizes) <= 65536
    assert cv2.getNumThreads() == threads  # 不动全局设置，认头像等其他地方不受影响
