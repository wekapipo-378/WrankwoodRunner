"""抓屏总线：整张图用到时才转（2026-12-16），记帧用的小条直接从 BGRA 切，结果和以前一模一样。"""

from __future__ import annotations

import threading

import numpy as np

from wwr.domain.geometry import ViewportGeometry
from wwr.domain.state import FramePacket
from wwr.platform.capture_bus import CaptureBus, extract_roi_tick


def _bgra() -> np.ndarray:
    rng = np.random.default_rng(7)
    img = rng.integers(0, 256, size=(1080, 1920, 4), dtype=np.uint8)
    img[77:94, 1622:1691, :3] = 255  # 倍速键白字
    return img


def test_roi_tick_from_bgra_equals_from_bgr():
    bgra = _bgra()
    bgr = np.ascontiguousarray(bgra[:, :, :3])
    geom = ViewportGeometry.from_16_9(1920, 1080)
    a = extract_roi_tick(bgra, 1, 1.0, 1.0, geom)
    b = extract_roi_tick(bgr, 1, 1.0, 1.0, geom)
    for name in ("pause_roi", "speed_roi", "bar_strip", "sign_roi"):
        assert np.array_equal(getattr(a, name), getattr(b, name)), name
    assert (a.speed_white, a.speed_peak, a.cost_icon_white) == (
        b.speed_white,
        b.speed_peak,
        b.cost_icon_white,
    )


def test_lazy_packet_converts_once_on_first_read():
    bgra = _bgra()
    bus = CaptureBus()
    calls = 0
    import wwr.platform.capture_bus as cb

    real = cb.bgra_to_bgr

    def counting(img):
        nonlocal calls
        calls += 1
        return real(img)

    cb.bgra_to_bgr = counting
    try:
        geom = ViewportGeometry.from_16_9(1920, 1080)
        q = bus.subscribe_ticks()
        pkt = bus._publish_readonly_frame(bgra, 1.0, 1.0, geom, lazy_bgra=True)
        assert calls == 0 and q.qsize() == 1  # 记帧的小条已经发出去，整张图还没转
        out = [None] * 4
        threads = [
            threading.Thread(target=lambda i=i: out.__setitem__(i, pkt.bgr)) for i in range(4)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert calls == 1
        assert all(o is out[0] for o in out)
        assert out[0].shape == (1080, 1920, 3) and not out[0].flags.writeable
        assert np.array_equal(out[0], bgra[:, :, :3])
        moved = pkt.with_geom(geom)
        assert moved.bgr is out[0] and calls == 1
    finally:
        cb.bgra_to_bgr = real


def test_packet_is_read_only():
    pkt = FramePacket(seq=1, timespan_s=0.0, mono_s=0.0, bgr=object(), geom=None)
    try:
        pkt.seq = 2  # type: ignore[misc]
    except AttributeError:
        pass
    else:
        raise AssertionError("FramePacket 应该是只读的")
