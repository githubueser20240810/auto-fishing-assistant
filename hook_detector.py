# -*- coding: utf-8 -*-
"""黄色咬钩图标检测器（用于阶段 B 观察与阶段 C 点击确认；本身不涉及输入）。

算法（依据 2026-12-15 的真实 2560×1600 游戏帧校准）：
1. 把 RGB 帧降到 1/2，转 HSV，取黄色连通域；
2. 用“面积 / 外接框 / 填充率”筛出少量“黄色圆盘”候选；
3. 只在这些候选的局部 ROI 内，对灰度模板做多尺度 matchTemplate 确认；
4. 取最高分，与阈值比较。

这样避免了对整张 2560×1600 帧做全屏多尺度模板匹配（实测每轮 0.4–1.2 秒）。
在本机对 5 张真实帧的离线测试约 10–22 ms/帧；这仍须在用户真实运行中复核。

本模块不包含任何鼠标/键盘输入或点击代码。
"""
from __future__ import annotations

import math
import time
from dataclasses import asdict, dataclass
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

# 标定基准：2560×1600 时，模板（68×68）以 1.2 倍匹配到 82×82 的图标。
BASE_FRAME_HEIGHT = 1600.0
BASE_TEMPLATE_SCALE = 1.2
# 3 个尺度围绕 1.2× 展开：1.125 / 1.20 / 1.275（在 2560×1600 下约 76.5 / 81.6 / 86.7 px）。
# 5 个尺度会把单帧识别拉长到约 25–40 ms；当前正样本在 1.2× 稳定命中，先用 3 个。
SCALE_OFFSETS = (-0.075, 0.0, 0.075)

# 黄色圆盘候选的颜色门限（OpenCV HSV：H 0-179，S/V 0-255）。
YELLOW_HSV_LOW = (15, 100, 140)
YELLOW_HSV_HIGH = (35, 255, 255)

# 以下尺寸均为“1/2 分辨率、1600 高基准帧”下的经验范围，按帧高动态缩放。
CAND_AREA_MIN = 500.0
CAND_AREA_MAX = 3500.0
CAND_WIDTH_MIN = 24.0
CAND_WIDTH_MAX = 110.0
CAND_HEIGHT_MIN = 24.0
CAND_HEIGHT_MAX = 120.0
CAND_FILL_MIN = 0.45
CAND_FILL_MAX = 0.92
CAND_IDEAL_FILL = 0.67
CAND_IDEAL_AREA = 1560.0
CAND_ROI_PAD = 30.0

DEFAULT_HIT_THRESHOLD = 0.75
DEFAULT_MAX_CANDIDATES = 10
UPSCALE_HALF = 0.5


@dataclass
class DetectionResult:
    hit: bool
    score: float
    bbox: tuple[int, int, int, int] | None  # x, y, w, h（原帧坐标）
    scale: float | None
    scale_height_factor: float
    candidates: int
    used_candidates: int
    elapsed_ms: float
    frame_width: int
    frame_height: int
    threshold: float
    candidate_boxes: tuple[tuple[int, int, int, int], ...] = ()

    def to_dict(self) -> dict:
        return asdict(self)


def load_rgb_image(path: str | Path) -> np.ndarray:
    """用 Pillow 读取中文/日文路径图片，返回 RGB uint8。"""
    with Image.open(path) as im:
        return np.array(im.convert("RGB"), dtype=np.uint8)


class HookDetector:
    """两级黄色鱼钩检测器；线程内独占使用，不在多线程间共享检测调用。"""

    def __init__(
        self,
        template_path: str | Path,
        hit_threshold: float = DEFAULT_HIT_THRESHOLD,
        max_candidates: int = DEFAULT_MAX_CANDIDATES,
    ):
        self.template_path = str(template_path)
        self.template_rgb = load_rgb_image(template_path)
        if self.template_rgb.ndim != 3 or self.template_rgb.shape[2] != 3:
            raise ValueError("模板必须是 3 通道彩色图")
        h, w = self.template_rgb.shape[:2]
        if h < 16 or w < 16:
            raise ValueError("模板尺寸过小")
        self.template_size = (w, h)
        self.template_gray = cv2.cvtColor(self.template_rgb, cv2.COLOR_RGB2GRAY)
        self.hit_threshold = float(hit_threshold)
        self.max_candidates = max(1, int(max_candidates))
        # 预热 OpenCV 代码路径，避免首帧出现额外抖动。
        self._warm_up()

    def _warm_up(self) -> None:
        try:
            dummy = np.zeros((160, 160, 3), dtype=np.uint8)
            self._stage1_candidates(dummy, self.template_gray, 160)
            self._match_roi(dummy, self.template_gray, (0, 0, 160, 160), 1.0)
        except Exception:
            pass

    def set_threshold(self, value: float) -> None:
        self.hit_threshold = float(max(0.0, min(1.0, value)))

    # ------------------------------------------------------------------
    def _stage1_candidates(self, rgb: np.ndarray, gray: np.ndarray | None = None, height: int | None = None):
        """返回 (候选列表[(排名, (x,y,w,h), (cx,cy,cw,ch))], 候选总数)。"""
        h, w = rgb.shape[:2]
        base_h = float(height or h)
        k = base_h / BASE_FRAME_HEIGHT
        half_w = max(1, w // 2)
        half_h = max(1, h // 2)
        half = cv2.resize(rgb, (half_w, half_h), interpolation=cv2.INTER_AREA)
        hsv = cv2.cvtColor(half, cv2.COLOR_RGB2HSV)
        mask = cv2.inRange(hsv, YELLOW_HSV_LOW, YELLOW_HSV_HIGH)
        n, _labels, stats, _cent = cv2.connectedComponentsWithStats(mask, 8)
        sx = w / half_w
        sy = h / half_h
        raw = []
        area_min = CAND_AREA_MIN * k * k
        area_max = CAND_AREA_MAX * k * k
        w_min = CAND_WIDTH_MIN * k
        w_max = CAND_WIDTH_MAX * k
        h_min = CAND_HEIGHT_MIN * k
        h_max = CAND_HEIGHT_MAX * k
        ideal_area = CAND_IDEAL_AREA * k * k
        for i in range(1, n):
            x, y, cw, ch, area = [int(v) for v in stats[i]]
            if area < area_min or area > area_max:
                continue
            if not (w_min <= cw <= w_max and h_min <= ch <= h_max):
                continue
            fill = area / float(cw * ch)
            if not (CAND_FILL_MIN <= fill <= CAND_FILL_MAX):
                continue
            # 越接近“圆盘”的填充率和面积，排名越靠前；仅用于超量时截断。
            rank = abs(fill - CAND_IDEAL_FILL) + min(1.0, abs(area - ideal_area) / max(1.0, ideal_area))
            full_box = (int(round(x * sx)), int(round(y * sy)), int(round(cw * sx)), int(round(ch * sy)))
            raw.append((rank, full_box, (x, y, cw, ch)))
        raw.sort(key=lambda item: (item[0], item[1][1], item[1][0]))
        return raw, len(raw), k

    def _match_roi(self, rgb: np.ndarray, gray: np.ndarray, box: tuple[int, int, int, int], scale: float):
        """在候选框附近做一次模板匹配，返回 (score, (x,y,w,h), scale)。"""
        h, w = rgb.shape[:2]
        x, y, bw, bh = box
        k = h / BASE_FRAME_HEIGHT
        pad = int(round(CAND_ROI_PAD * k))
        x0 = max(0, x - pad)
        y0 = max(0, y - pad)
        x1 = min(w, x + bw + pad)
        y1 = min(h, y + bh + pad)
        th, tw = self.template_gray.shape[:2]
        tw2 = max(4, int(round(tw * scale)))
        th2 = max(4, int(round(th * scale)))
        if x1 - x0 < tw2 or y1 - y0 < th2:
            return 0.0, None, None
        tpl = cv2.resize(self.template_gray, (tw2, th2), interpolation=cv2.INTER_AREA)
        roi = gray[y0:y1, x0:x1]
        res = cv2.matchTemplate(roi, tpl, cv2.TM_CCOEFF_NORMED)
        _min_v, max_v, _min_l, max_l = cv2.minMaxLoc(res)
        if not math.isfinite(max_v):
            return 0.0, None, None
        return float(max_v), (x0 + int(max_l[0]), y0 + int(max_l[1]), tw2, th2), float(scale)

    def detect(self, rgb: np.ndarray) -> DetectionResult:
        t0 = time.perf_counter()
        if not isinstance(rgb, np.ndarray) or rgb.ndim != 3 or rgb.shape[2] != 3:
            raise ValueError(f"需要 RGB (h,w,3) 帧，得到 {getattr(rgb, 'shape', None)}")
        h, w = rgb.shape[:2]
        candidates, total, k = self._stage1_candidates(rgb, None, h)
        used = candidates[: self.max_candidates]
        best_score = 0.0
        best_bbox = None
        best_scale = None
        candidate_boxes = tuple(c[1] for c in used)
        if used:
            gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
            scales = [(BASE_TEMPLATE_SCALE + off) * k for off in SCALE_OFFSETS]
            for _rank, box, _half_box in used:
                for scale in scales:
                    score, bbox, used_scale = self._match_roi(rgb, gray, box, scale)
                    if bbox is not None and score > best_score:
                        best_score = score
                        best_bbox = bbox
                        best_scale = used_scale
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return DetectionResult(
            hit=bool(best_score >= self.hit_threshold and best_bbox is not None),
            score=float(best_score),
            bbox=best_bbox,
            scale=best_scale,
            scale_height_factor=float(k),
            candidates=int(total),
            used_candidates=len(used),
            elapsed_ms=float(elapsed_ms),
            frame_width=int(w),
            frame_height=int(h),
            threshold=float(self.hit_threshold),
            candidate_boxes=candidate_boxes,
        )
