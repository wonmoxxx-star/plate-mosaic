# -*- coding: utf-8 -*-
# 풀모자 FullMoza - 번호판 자동 모자이크 (plate-mosaic) v1.0
# Copyright (C) 2026 wonmoxxx-star
# AGPL-3.0으로 배포됩니다. / Distributed under AGPL-3.0.
"""
plate-mosaic-pro engine: automatic license-plate mosaic for video.

Standalone product build. Everything it needs (runtime/, packages/,
ffmpeg.exe, models/, wheels/) lives in this folder; no sibling folder
is read. Detection logic is the tuned ensemble from plate-mosaic-v2:
sumems YOLO model on GPU (DirectML) + tinylens D-FINE model on CPU
(tinylens stays on CPU: it native-crashed under DirectML).
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def find_assets(explicit=None):
    """Folder holding packages/ and ffmpeg (this folder; standalone)."""
    candidates = []
    if explicit:
        candidates.append(Path(explicit))
    env = os.environ.get("PLATE_MOSAIC_ASSETS")
    if env:
        candidates.append(Path(env))
    candidates += [ROOT]
    for c in candidates:
        if (c / "packages").is_dir():
            return c
    return ROOT


ASSETS = find_assets()


def _writable_dir(preferred: Path, fallback_sub: str) -> Path:
    try:
        preferred.mkdir(parents=True, exist_ok=True)
        probe = preferred / f".write_test_{os.getpid()}"
        probe.write_text("", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return preferred
    except OSError:
        base = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir())
        fallback = base / "PlateMosaicPro" / fallback_sub
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def _gpu_dir_valid(gpu_dir: Path) -> bool:
    capi = gpu_dir / "onnxruntime" / "capi"
    return ((capi / "DirectML.dll").is_file()
            and (capi / "onnxruntime_pybind11_state.pyd").is_file()
            and (capi / "onnxruntime.dll").is_file())


def _copy_vcpp_dlls(target_dir: Path):
    """Ensure bundled VC++ runtime DLLs sit beside onnxruntime.dll."""
    for dll in ("msvcp140.dll", "msvcp140_1.dll"):
        src = ROOT / "runtime" / dll
        dst = target_dir / dll
        if src.is_file() and not dst.is_file():
            try:
                shutil.copy2(src, dst)
            except OSError:
                pass


def _extract_gpu_wheel():
    """First run: atomically unpack the bundled DirectML wheel."""
    gpu_dir = ROOT / "gpu-packages"
    if _gpu_dir_valid(gpu_dir):
        _copy_vcpp_dlls(gpu_dir / "onnxruntime" / "capi")
        return gpu_dir
    base = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir())
    fallback_gpu = base / "PlateMosaicPro" / "gpu-packages"
    if _gpu_dir_valid(fallback_gpu):
        _copy_vcpp_dlls(fallback_gpu / "onnxruntime" / "capi")
        return fallback_gpu
    wheels = sorted((ROOT / "wheels").glob("onnxruntime_directml-*.whl")) \
        if (ROOT / "wheels").is_dir() else []
    if not wheels:
        return None
    # Pick ROOT\gpu-packages if writable, otherwise %LOCALAPPDATA%
    try:
        ROOT.joinpath(f".write_test_{os.getpid()}").write_text("", encoding="utf-8")
        ROOT.joinpath(f".write_test_{os.getpid()}").unlink(missing_ok=True)
        target = gpu_dir
    except OSError:
        fallback_gpu.parent.mkdir(parents=True, exist_ok=True)
        target = fallback_gpu
    tmp_dir = target.with_name(target.name + f".tmp-{os.getpid()}")
    try:
        import zipfile
        print("처음 실행이라 GPU 실행 패키지를 푸는 중입니다 (한 번만 합니다)...", flush=True)
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
        tmp_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(wheels[0]) as z:
            z.extractall(tmp_dir)
        if not _gpu_dir_valid(tmp_dir):
            raise RuntimeError("압축 해제된 GPU 패키지 파일이 불완전합니다.")
        _copy_vcpp_dlls(tmp_dir / "onnxruntime" / "capi")
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
        os.replace(tmp_dir, target)
        print("GPU 패키지 준비 완료.", flush=True)
        return target
    except Exception as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        print(f"GPU 패키지를 풀지 못했습니다. CPU로 실행합니다. ({exc})", flush=True)
        return None


_GPU_DIR = _extract_gpu_wheel()
# GPU onnxruntime (extracted above) must win over the CPU package, so it
# goes in front.  (Inserting both at position 0 in one loop would reverse
# the order and silently load the CPU package instead.)
for _p in (ASSETS / "packages", _GPU_DIR):
    if _p is not None and _p.is_dir():
        sys.path.insert(0, str(_p))

import cv2  # noqa: E402
import numpy as np  # noqa: E402

_ORT_IMPORT_ERROR = None
try:
    import onnxruntime as ort
except Exception as _exc:  # GPU package broken -> retry with the CPU package
    _ORT_IMPORT_ERROR = _exc
    for _k in [k for k in sys.modules if k == "onnxruntime" or k.startswith("onnxruntime.")]:
        del sys.modules[_k]
    _gpu = str(_GPU_DIR) if _GPU_DIR is not None else ""
    sys.path = [p for p in sys.path if p != _gpu]
    import onnxruntime as ort  # noqa: E402

cv2.setNumThreads(max(2, min(8, os.cpu_count() or 4)))


# --------------------------------------------------------------------------
# Modes
# --------------------------------------------------------------------------
@dataclass
class Config:
    mode: str = "balanced"
    detect_fps: float = 8.0        # sampled frames per second of video
    scan_conf: float = 0.08        # candidate threshold on the wide scan
    confirm_conf: float = 0.26     # single hit at/above this confirms a track
    scan_max_width: int = 2560     # wide scan is done at most at this width
    fallback_mask: bool = False    # mask repeated taillight estimates (opt-in)
    rotations: bool = False        # rotated ROI retries
    tile_every: int = 1            # run bottom tiles every Nth sample
    roi_cap: int = 4               # max track-guided ROI re-checks per sample
    roi_enhanced: bool = True      # enhanced-crop retry when ROI finds nothing
    crop_tiny: bool = True         # tinylens fallback inside ROI crops


MODES = {
    # Very fast: for older PCs. Fewer samples, tiles on alternate samples,
    # at most 2 ROI re-checks, no enhanced retry, no tinylens in crops.
    # Track linking / interpolation / hold are unchanged, so a plate that
    # is found stays covered; brief or hard plates are missed more often.
    "veryfast": Config("veryfast", detect_fps=4.0,  scan_conf=0.30,
                       confirm_conf=0.35, scan_max_width=1920,
                       tile_every=2, roi_cap=2, roi_enhanced=False,
                       crop_tiny=False),
    "fast":     Config("fast",     detect_fps=5.0,  scan_conf=0.30,
                       confirm_conf=0.35, scan_max_width=1920),
    "balanced": Config("balanced", detect_fps=8.0,  scan_conf=0.25,
                       confirm_conf=0.30, scan_max_width=2560, fallback_mask=True),
    "precise":  Config("precise",  detect_fps=12.0, scan_conf=0.22,
                       confirm_conf=0.28, scan_max_width=3840, rotations=True,
                       fallback_mask=True),
}


@dataclass
class Detection:
    box: np.ndarray          # x1, y1, x2, y2 in full-frame pixels
    conf: float
    source: str = "scan"


@dataclass
class Track:
    points: list = field(default_factory=list)   # (frame, box, conf, source)
    scene: int = 0

    @property
    def last_frame(self):
        return self.points[-1][0]

    @property
    def last_box(self):
        return self.points[-1][1]

    @property
    def max_conf(self):
        return max(p[2] for p in self.points)

    def velocity(self):
        """Box-corner velocity per frame, damped and capped."""
        if len(self.points) < 2:
            return np.zeros(4)
        return self._pair_velocity(self.points[-2], self.points[-1])

    def head_velocity(self):
        """Velocity at the track's first points, for backward extrapolation.

        Using the tail velocity here placed the pre-track mask where the
        plate was heading at the END of the video, not where it came from.
        """
        if len(self.points) < 2:
            return np.zeros(4)
        return self._pair_velocity(self.points[0], self.points[1])

    @staticmethod
    def _pair_velocity(p1, p2):
        (n1, b1, _, _), (n2, b2, _, _) = p1, p2
        v = (b2 - b1) / max(1, n2 - n1)
        # Damp size change: a growing/shrinking box extrapolated over a
        # long gap is what produced giant mosaic blocks.
        cv = np.array([(v[0] + v[2]) / 2, (v[1] + v[3]) / 2])
        sv = np.array([(v[2] - v[0]) / 2, (v[3] - v[1]) / 2]) * 0.25
        v = np.array([cv[0] - sv[0], cv[1] - sv[1], cv[0] + sv[0], cv[1] + sv[1]])
        speed = np.linalg.norm(center(b2) - center(b1)) / max(1, n2 - n1)
        cap = max(4.0, (b2[2] - b2[0]) * 0.35)
        if speed > cap:
            v *= cap / speed
        return v


def center(b):
    return (b[:2] + b[2:]) / 2.0


def iou(a, b):
    wh = np.maximum(0.0, np.minimum(a[2:], b[2:]) - np.maximum(a[:2], b[:2]))
    inter = float(np.prod(wh))
    union = float(np.prod(a[2:] - a[:2]) + np.prod(b[2:] - b[:2]) - inter)
    return inter / union if union > 0 else 0.0


def valid_plate(b, w, h):
    bw, bh = b[2] - b[0], b[3] - b[1]
    if not np.isfinite(b).all() or bw < 5 or bh < 2.5:
        return False
    if bw > w * 0.20 or bh > h * 0.11 or bw * bh > w * h * 0.016:
        return False                      # giant false positives / estimates
    if not 1.5 <= bw / bh <= 7.5:
        return False
    cx, cy = center(b)
    if cy < h * 0.20 or b[3] < h * 0.12:
        return False                      # signs and sky, not plates
    if b[0] > w * 0.74 and b[1] > h * 0.92 and bh < h * 0.045:
        return False                      # dashcam watermark strip
    return True


def nms(dets, iou_thresh=0.45):
    kept = []
    for d in sorted(dets, key=lambda x: -x.conf):
        if all(iou(d.box, k.box) <= iou_thresh for k in kept):
            kept.append(d)
    return kept


# --------------------------------------------------------------------------
# ONNX detector (own wrapper: v1's loader forced single-thread CPU)
# --------------------------------------------------------------------------
class Detector:
    def __init__(self, model_path, provider="auto"):
        self.model_path = str(model_path)
        available = ort.get_available_providers()
        want_gpu = provider in ("auto", "gpu") and "DmlExecutionProvider" in available
        self.session = None
        self.provider = "CPUExecutionProvider"
        if want_gpu:
            try:
                so = ort.SessionOptions()
                so.enable_mem_pattern = False
                so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
                so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
                self.session = ort.InferenceSession(
                    self.model_path, sess_options=so,
                    providers=["DmlExecutionProvider", "CPUExecutionProvider"])
                self.provider = self.session.get_providers()[0]
            except Exception as exc:
                print(f"GPU 실행 실패, CPU로 전환합니다: {exc}", flush=True)
                self.session = None
        if self.session is None:
            so = ort.SessionOptions()
            so.intra_op_num_threads = max(1, min(8, os.cpu_count() or 4))
            so.inter_op_num_threads = 1
            so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            self.session = ort.InferenceSession(
                self.model_path, sess_options=so, providers=["CPUExecutionProvider"])
            self.provider = "CPUExecutionProvider"
        inp = self.session.get_inputs()[0]
        self.input_name = inp.name
        shape = inp.shape
        self.input_size = shape[2] if len(shape) == 4 and isinstance(shape[2], int) else 416
        self.calls = 0
        self.infer_seconds = 0.0
        self._warmup()

    def _warmup(self):
        dummy = np.zeros((self.input_size, self.input_size, 3), np.uint8)
        times = []
        for _ in range(5):
            t = time.perf_counter()
            self._run(dummy)
            times.append(time.perf_counter() - t)
        self.bench_ms = sorted(times)[len(times) // 2] * 1000.0
        self.calls = 0
        self.infer_seconds = 0.0

    def _run(self, image):
        """Letterbox `image` into the model; return (tensor, scale, pad_x, pad_y)."""
        size = self.input_size
        h, w = image.shape[:2]
        scale = min(size / h, size / w)
        nw, nh = max(1, round(w * scale)), max(1, round(h * scale))
        interp = cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR
        resized = cv2.resize(image, (nw, nh), interpolation=interp)
        pad_x, pad_y = (size - nw) // 2, (size - nh) // 2
        canvas = np.full((size, size, 3), 114, np.uint8)
        canvas[pad_y:pad_y + nh, pad_x:pad_x + nw] = resized
        tensor = np.ascontiguousarray(
            canvas[:, :, ::-1].transpose(2, 0, 1)[None], dtype=np.float32) / 255.0
        t = time.perf_counter()
        out = self.session.run(None, {self.input_name: tensor})[0]
        self.calls += 1
        self.infer_seconds += time.perf_counter() - t
        return out, scale, pad_x, pad_y

    def infer(self, image, conf_thresh):
        """Detect in `image`; boxes are in that image's pixel coordinates."""
        h, w = image.shape[:2]
        out, scale, pad_x, pad_y = self._run(image)
        pred = out[0]
        if pred.ndim == 2 and pred.shape[0] < pred.shape[1]:
            pred = pred.T                      # [5, N] -> [N, 5]
        if pred.ndim != 2 or pred.shape[1] < 5:
            return []
        conf = pred[:, 4:].max(axis=1)
        keep = conf >= conf_thresh
        if not keep.any():
            return []
        pred, conf = pred[keep], conf[keep]
        cx, cy, bw, bh = pred[:, 0], pred[:, 1], pred[:, 2], pred[:, 3]
        boxes = np.stack([(cx - bw / 2 - pad_x) / scale,
                          (cy - bh / 2 - pad_y) / scale,
                          (cx + bw / 2 - pad_x) / scale,
                          (cy + bh / 2 - pad_y) / scale], axis=1)
        boxes[:, [0, 2]] = np.clip(boxes[:, [0, 2]], 0, w)
        boxes[:, [1, 3]] = np.clip(boxes[:, [1, 3]], 0, h)
        return [Detection(boxes[i].astype(float), float(conf[i]))
                for i in range(len(boxes)) if valid_plate(boxes[i], w, h)]


class EnsembleDetector:
    """Two modern plate models; far stronger than the original v1 model
    on blue/green/dark/silver plates (verified on Yang's failure frames).

    - tinylens/license-plate-detector-base (Apache-2.0): plate only,
      640x640 squash input, scores+boxes output.
    - sumems/rusdi-yolo26n-vehicle-plate-id: vehicle+plate, letterbox
      640 input, end-to-end [x1,y1,x2,y2,score,class] output.
    """

    def __init__(self, provider="auto"):
        self.calls = 0
        self.sample_index = 0
        self.infer_seconds = 0.0
        self.sessions = {}
        self.input_names = {}
        available = ort.get_available_providers()
        want_gpu = provider in ("auto", "gpu") and "DmlExecutionProvider" in available
        for name, fname in (("tiny", "tinylens-base.onnx"),
                            ("sume", "sumems.onnx")):
            path = ROOT / "models" / fname
            if not path.exists():
                continue
            session = None
            if want_gpu and name != "tiny":
                try:
                    so = ort.SessionOptions()
                    so.enable_mem_pattern = False
                    so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
                    so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
                    session = ort.InferenceSession(
                        str(path), sess_options=so,
                        providers=["DmlExecutionProvider", "CPUExecutionProvider"])
                except Exception as exc:
                    print(f"{fname} GPU 실행 실패, CPU로 전환합니다: {exc}", flush=True)
            if session is None:
                so = ort.SessionOptions()
                so.intra_op_num_threads = max(1, min(8, os.cpu_count() or 4))
                so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
                session = ort.InferenceSession(
                    str(path), sess_options=so, providers=["CPUExecutionProvider"])
            self.sessions[name] = session
            self.input_names[name] = session.get_inputs()[0].name
        if not self.sessions:
            raise SystemExit("새 탐지 모델(models 폴더)을 찾을 수 없습니다")
        providers = {sess.get_providers()[0] for sess in self.sessions.values()}
        self.provider = ("GPU+CPU" if len(providers) > 1
                         else next(iter(providers)))
        # Lightweight single-pass warmup instead of 3 full tiled scans
        dummy = np.zeros((640, 640, 3), np.uint8)
        t0 = time.perf_counter()
        if "sume" in self.sessions:
            self.sume_detect(dummy, 0.5)
        if "tiny" in self.sessions:
            self.tiny_detect(dummy, 0.5)
        self.bench_ms = (time.perf_counter() - t0) * 1000.0
        self.calls = 0
        self.infer_seconds = 0.0

    def _run(self, name, tensor):
        session = self.sessions[name]
        t = time.perf_counter()
        try:
            out = session.run(None, {self.input_names[name]: tensor})
        except Exception as exc:
            print(f"{name} 모델 실행 실패, 이 모델을 끄고 계속합니다: {exc}",
                  flush=True)
            del self.sessions[name]
            self.input_names.pop(name, None)
            return None
        self.calls += 1
        self.infer_seconds += time.perf_counter() - t
        return out

    def tiny_detect(self, image, conf):
        if "tiny" not in self.sessions:
            return []
        h, w = image.shape[:2]
        blob = cv2.cvtColor(cv2.resize(image, (640, 640)),
                            cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
        result = self._run("tiny", np.ascontiguousarray(
            blob.transpose(2, 0, 1)[None]))
        if result is None:
            return []
        scores, boxes = result
        out = []
        for sc, b in zip(scores[0, :, 0], boxes[0]):
            if sc > conf:
                cx, cy, bw, bh = b
                out.append(Detection(np.array([(cx - bw / 2) * w, (cy - bh / 2) * h,
                                               (cx + bw / 2) * w, (cy + bh / 2) * h]),
                                     float(sc), "tiny"))
        return out

    def sume_detect(self, image, conf):
        """Return (plates, vehicles) in image coordinates."""
        if "sume" not in self.sessions:
            return [], []
        h, w = image.shape[:2]
        size = 640
        scale = min(size / w, size / h)
        nw, nh = round(w * scale), round(h * scale)
        canvas = np.full((size, size, 3), 114, np.uint8)
        x0, y0 = (size - nw) // 2, (size - nh) // 2
        canvas[y0:y0 + nh, x0:x0 + nw] = cv2.resize(image, (nw, nh))
        blob = cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
        result = self._run("sume", np.ascontiguousarray(blob.transpose(2, 0, 1)[None]))
        if result is None:
            return [], []
        out = result[0]
        plates, vehicles = [], []
        for x1, y1, x2, y2, sc, cls in out[0]:
            if sc <= conf:
                continue
            box = np.array([(x1 - x0) / scale, (y1 - y0) / scale,
                            (x2 - x0) / scale, (y2 - y0) / scale])
            if int(cls) == 4:
                plates.append(Detection(box, float(sc), "sume"))
            elif int(cls) in (0, 1, 2, 3):
                vehicles.append((float(sc), box))
        return plates, vehicles

    def infer_crop(self, crop, conf, use_tiny=True):
        plates, _ = self.sume_detect(crop, conf)
        if not use_tiny:
            return nms(plates, 0.45)
        if plates and max(d.conf for d in plates) >= 0.35:
            return nms(plates, 0.45)
        return nms(plates + self.tiny_detect(crop, conf), 0.45)

    def scan(self, frame, cfg):
        oh, ow = frame.shape[:2]
        if ow > 1280:
            scale = 1280 / ow
            small = cv2.resize(frame, (1280, round(oh * scale)),
                               interpolation=cv2.INTER_AREA)
            dets = self._scan(small, cfg)
            return [Detection(d.box / scale, d.conf, d.source) for d in dets]
        return self._scan(frame, cfg)

    def _scan(self, frame, cfg):
        h, w = frame.shape[:2]
        dets = []
        vehicles = []
        self.sample_index += 1
        plates, vehicles = self.sume_detect(frame, cfg.scan_conf)
        dets += plates
        if cfg.mode not in ("fast", "veryfast") and \
                (self.sample_index % 3 == 0 or not plates):
            dets += self.tiny_detect(frame, cfg.scan_conf)
        # Tiles magnify small/distant plates; plates live in the lower
        # part of the frame, so one bottom row is enough. Very fast runs
        # them only on alternate samples (first sample included).
        if (self.sample_index - 1) % cfg.tile_every == 0:
            tw, th = int(w * 0.46), int(h * 0.66)
            for y in (h - th,):
                for x in np.linspace(0, w - tw, 3).astype(int):
                    tile = frame[y:y + th, x:x + tw]
                    p, _ = self.sume_detect(tile, cfg.scan_conf + 0.05)
                    for d in p:
                        dets.append(Detection(d.box + [x, y, x, y], d.conf,
                                              "sume-tile"))
        dets = [d for d in dets if valid_plate(d.box, w, h)]
        dets = nms(dets, 0.45)
        # Vehicle-guided estimate: a large rear-facing vehicle (red
        # taillights inside) with no plate found gets its plate area
        # masked, but only if the same estimate repeats (track confirm).
        if cfg.fallback_mask:
            hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
            red = cv2.bitwise_or(cv2.inRange(hsv, (0, 85, 75), (12, 255, 255)),
                                 cv2.inRange(hsv, (165, 85, 75), (179, 255, 255)))
            for _, vb in vehicles:
                vw, vh = vb[2] - vb[0], vb[3] - vb[1]
                if vw < 240 or vh < 120 or vw > w * 0.75:
                    continue
                if any(vb[0] - vw * 0.1 <= center(d.box)[0] <= vb[2] + vw * 0.1
                       and vb[1] <= center(d.box)[1] <= vb[3] for d in dets):
                    continue
                x1, x2 = int(max(0, vb[0])), int(min(w, vb[2]))
                y1, y2 = int(max(0, vb[1] + vh * 0.35)), int(min(h, vb[3]))
                if x2 - x1 < 40 or y2 - y1 < 30:
                    continue
                if float((red[y1:y2, x1:x2] > 0).mean()) < 0.004:
                    continue              # probably not a vehicle rear
                est = np.array([vb[0] + vw * 0.30, vb[1] + vh * 0.64,
                                vb[0] + vw * 0.70, vb[1] + vh * 0.86])
                if plausible_estimate(frame, est):
                    dets.append(Detection(est, 0.14, "vehicle-estimate"))
        return nms(dets, 0.45)[:14]


# --------------------------------------------------------------------------
# Image enhancement for dark / flat / glare frames
# --------------------------------------------------------------------------
def frame_stats(frame):
    small = cv2.resize(frame, (160, 90), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    p5, p95 = np.percentile(gray, [5, 95])
    return {
        "mean": float(gray.mean()),
        "contrast": float(p95 - p5),
        "bright_frac": float((gray > 245).mean()),
        "small_gray": gray,
    }


def is_hard_light(stats):
    return (stats["mean"] < 75 or stats["contrast"] < 95
            or stats["bright_frac"] > 0.06)


def enhance(image, stats=None):
    """CLAHE on lightness; darken highlights first when glare dominates."""
    img = image
    if stats and stats["bright_frac"] > 0.06:
        lut = np.array([min(255, int(255 * (i / 255.0) ** 1.7)) for i in range(256)],
                       np.uint8)
        img = cv2.LUT(img, lut)
    lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)
    lab[:, :, 0] = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8)).apply(lab[:, :, 0])
    out = cv2.cvtColor(lab, cv2.COLOR_LAB2BGR)
    blur = cv2.GaussianBlur(out, (0, 0), 1.2)
    return cv2.addWeighted(out, 1.6, blur, -0.6, 0)   # mild unsharp mask


# --------------------------------------------------------------------------
# Wide scan: full frame + overlapping tiles (fewer than v1, no duplicates)
# --------------------------------------------------------------------------
def tile_views(w, h, cfg):
    if cfg.mode == "precise":
        cols, rows, fx, fy = 6, 4, 0.28, 0.44
    elif cfg.mode == "balanced":
        cols, rows, fx, fy = 5, 3, 0.32, 0.50
    elif w > 2200:
        cols, rows, fx, fy = 3, 2, 0.46, 0.66
    else:
        cols, rows, fx, fy = 3, 2, 0.46, 0.68
    tw, th = max(32, int(w * fx)), max(32, int(h * fy))
    xs = [0, w - tw] if cols == 2 else [int(v) for v in np.linspace(0, w - tw, cols)]
    ys = [0, h - th] if rows == 2 else [int(v) for v in np.linspace(0, h - th, rows)]
    views = [(0, 0, w, h)]
    for y in sorted(set(ys)):
        for x in sorted(set(xs)):
            if (x, y, x + tw, y + th) != (0, 0, w, h):
                views.append((x, y, x + tw, y + th))
    return views


def scan_views(detector, image, cfg, enhanced=False, stats=None):
    """Run the model on full frame + tiles of `image` (scan coordinates)."""
    h, w = image.shape[:2]
    dets = []
    for (x1, y1, x2, y2) in tile_views(w, h, cfg):
        if enhanced and (x1, y1, x2, y2) == (0, 0, w, h):
            continue                      # enhancement pass: tiles only
        if enhanced and cfg.mode != "precise" and y1 < h * 0.40:
            continue                      # plates live in the lower tiles
        if enhanced and cfg.mode == "precise" and y1 < h * 0.20:
            continue
        view = image[y1:y2, x1:x2]
        if enhanced:
            view = enhance(view, stats)
        vw, vh = x2 - x1, y2 - y1
        for d in detector.infer(view, cfg.scan_conf):
            b = d.box
            # A box clipped by an internal tile edge is seen whole in the
            # neighbouring overlapping tile; keep only the whole one.
            if ((x1 > 0 and b[0] < 3) or (y1 > 0 and b[1] < 3)
                    or (x2 < w and b[2] > vw - 3) or (y2 < h and b[3] > vh - 3)):
                continue
            dets.append(Detection(b + [x1, y1, x1, y1], d.conf,
                                  "scan-enh" if enhanced else "scan"))
    return nms(dets, 0.45)


# --------------------------------------------------------------------------
# Taillight proposals (v1's rear_plate_regions / edge_regions, now used)
# --------------------------------------------------------------------------
def _red_mask(image, top_frac, s_min, v_min):
    h, w = image.shape[:2]
    offset = int(h * top_frac)
    hsv = cv2.cvtColor(image[offset:], cv2.COLOR_BGR2HSV)
    red = cv2.bitwise_or(cv2.inRange(hsv, (0, s_min, v_min), (12, 255, 255)),
                         cv2.inRange(hsv, (165, s_min, v_min), (179, 255, 255)))
    red = cv2.morphologyEx(red, cv2.MORPH_CLOSE, np.ones((3, 7), np.uint8))
    contours, _ = cv2.findContours(red, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    return contours, offset


def taillight_regions(image):
    """Return [{'box':..., 'kind':'paired'|'edge'}] in image coordinates."""
    h, w = image.shape[:2]
    regions = []

    def add_paired(cx, bottom, span):
        if span < 32 or span > w * 0.30:
            return
        # Plate sits roughly at taillight height, not far below it, and is
        # about a fifth as tall as the light-to-light span.
        regions.append({"kind": "paired", "box": np.array(
            [cx - span * 0.28, bottom - span * 0.10,
             cx + span * 0.28, bottom + span * 0.12], float)})

    contours, offset = _red_mask(image, 0.45, 85, 75)
    lights = []
    for c in contours:
        x, y, bw, bh = cv2.boundingRect(c)
        y += offset
        if bw < 6 or bh < 2 or bh > h * 0.17 or bw / bh < 1.1:
            continue
        if bw >= 32 and bw / bh >= 5:            # full-width light bar
            add_paired(x + bw / 2, y + bh, bw)
        if bw < w * 0.25:
            lights.append((x + bw / 2, y + bh / 2, y + bh, bw, bh))
    for i, a in enumerate(lights):
        cands = []
        for j, b in enumerate(lights):
            gap = b[0] - a[0]
            if j == i or gap < 32 or gap > w * 0.48:
                continue
            if abs(a[1] - b[1]) > max(5, gap * 0.17):
                continue
            if max(a[3], b[3]) > gap * 0.65 or min(a[3], b[3]) / max(a[3], b[3]) < 0.25:
                continue
            cands.append((gap, b))
        if cands:
            gap, b = min(cands, key=lambda t: t[0])
            add_paired((a[0] + b[0]) / 2, max(a[2], b[2]), gap)

    contours, offset = _red_mask(image, 0.60, 65, 55)
    for c in contours:
        x, y, bw, bh = cv2.boundingRect(c)
        y += offset
        cx = x + bw / 2
        if not (cx > w * 0.75 or cx < w * 0.25):
            continue
        if bw < 8 or bw > w * 0.18 or bh < 2 or bh > h * 0.12 or bw / bh < 1.15:
            continue
        # One lamp near the edge: the plate may be on either side of it.
        left, right = (max(0, cx - 3.1 * bw), w) if cx > w * 0.75 else (0, min(w, cx + 3.1 * bw))
        regions.append({"kind": "edge", "box": np.array(
            [left, max(0, y - bw * 0.35), right, min(h, y + bh + bw * 1.8)], float)})

    # Dedupe, paired regions first, largest (closest car) first.
    regions.sort(key=lambda r: (0 if r["kind"] == "paired" else 1,
                                -(r["box"][2] - r["box"][0])))
    kept = []
    for r in regions:
        r["box"][[0, 2]] = np.clip(r["box"][[0, 2]], 0, w)
        r["box"][[1, 3]] = np.clip(r["box"][[1, 3]], 0, h)
        if r["box"][2] - r["box"][0] < 16 or r["box"][3] - r["box"][1] < 8:
            continue
        if all(iou(r["box"], k["box"]) <= 0.5 for k in kept):
            kept.append(r)
    return kept[:3]


# --------------------------------------------------------------------------
# ROI re-check of a candidate / proposal on the full-resolution frame
# --------------------------------------------------------------------------
def _best_in_crop(detector, crop, offset, target_box, conf_thresh=0.12,
                  size_guard=False, use_tiny=True):
    """Best detection in `crop` whose centre lies near `target_box`.

    With size_guard (track ROI re-checks), reject boxes whose size is far
    from the predicted box: an ROI hit several times larger than the plate
    (e.g. the whole car rear) otherwise becomes a giant mosaic block that
    track-hold then drags to the end of the video.
    """
    best = None
    tc = center(target_box)
    tw, th = target_box[2] - target_box[0], target_box[3] - target_box[1]
    for d in detector.infer_crop(crop, conf_thresh, use_tiny=use_tiny):
        box = d.box + [offset[0], offset[1], offset[0], offset[1]]
        c = center(box)
        if abs(c[0] - tc[0]) > tw * 0.9 + 12 or abs(c[1] - tc[1]) > th * 1.6 + 12:
            continue
        if size_guard:
            bw, bh = box[2] - box[0], box[3] - box[1]
            if not (0.5 <= bw / max(1.0, tw) <= 1.6
                    and 0.5 <= bh / max(1.0, th) <= 1.6
                    and bw * bh <= tw * th * 2.2):
                continue
        if best is None or d.conf > best.conf:
            best = Detection(box, d.conf, "roi")
    return best


def refine_candidate(detector, frame, det, cfg, stats):
    """Re-check a weak/small candidate enlarged; return the detection to keep."""
    h, w = frame.shape[:2]
    b = det.box
    bw, bh = b[2] - b[0], b[3] - b[1]
    if det.conf >= 0.50 and bw >= 70:
        return det
    crop_w = max(bw * 3.0, bh * 6.0, 96)
    crop_h = max(bh * 4.0, bw * 0.85, 64)
    cx, cy = center(b)
    x1 = int(max(0, cx - crop_w / 2)); x2 = int(min(w, cx + crop_w / 2))
    y1 = int(max(0, cy - crop_h / 2)); y2 = int(min(h, cy + crop_h / 2))
    if x2 - x1 < 24 or y2 - y1 < 16:
        return det
    crop = frame[y1:y2, x1:x2]
    best = _best_in_crop(detector, crop, (x1, y1), b)
    if best is None or best.conf < 0.42:
        alt = _best_in_crop(detector, enhance(crop, stats), (x1, y1), b)
        if alt and (best is None or alt.conf > best.conf):
            best = alt
    # Rotated retries confirm an angled plate, but their axis-aligned
    # bounding box would balloon (width leaks into height), so they only
    # raise confidence; geometry stays with the unrotated detection.
    rot_conf = 0.0
    rot_thresh = 0.50 if cfg.rotations else 0.30
    if (best is None or best.conf < rot_thresh) and (cfg.rotations or det.conf < 0.25):
        ch, cw = crop.shape[:2]
        for angle in (18, -18):
            m = cv2.getRotationMatrix2D((cw / 2, ch / 2), angle, 1.0)
            warped = cv2.warpAffine(crop, m, (cw, ch), borderValue=(114, 114, 114))
            inv = cv2.invertAffineTransform(m)
            for d in detector.infer(warped, 0.12):
                corners = np.array([[d.box[0], d.box[1]], [d.box[2], d.box[1]],
                                    [d.box[2], d.box[3]], [d.box[0], d.box[3]]],
                                   np.float32).reshape(-1, 1, 2)
                back = cv2.transform(corners, inv).reshape(-1, 2)
                c = np.array([(back[:, 0].min() + back[:, 0].max()) / 2 + x1,
                              (back[:, 1].min() + back[:, 1].max()) / 2 + y1])
                if abs(c[0] - cx) <= bw * 0.9 + 12 and abs(c[1] - cy) <= bh * 1.6 + 12:
                    rot_conf = max(rot_conf, d.conf)
            if rot_conf >= 0.55:
                break
    if rot_conf >= 0.15 and (best is None or rot_conf > best.conf):
        geometry = best.box if best is not None else b
        return Detection(geometry, max(det.conf, rot_conf * 0.95), "roi-rot")
    if best is not None and best.conf >= 0.15:
        # Blend toward the refined box but never shrink coverage much:
        # for privacy, covering slightly too much beats clipping a digit.
        box = 0.35 * b + 0.65 * best.box
        box[0] = min(box[0], b[0] + bw * 0.15)
        box[1] = min(box[1], b[1] + bh * 0.20)
        box[2] = max(box[2], b[2] - bw * 0.15)
        box[3] = max(box[3], b[3] - bh * 0.20)
        return Detection(box, max(det.conf, best.conf * 0.95), best.source)
    return Detection(b, det.conf, "weak")


def scan_frame(detector, frame, cfg):
    """Full detection for one sampled frame. Returns (detections, stats)."""
    if isinstance(detector, EnsembleDetector):
        return detector.scan(frame, cfg), None
    raise RuntimeError("ensemble detector required")


def plausible_estimate(frame, box):
    """Strict shape/texture gate for estimate-only masking."""
    h, w = frame.shape[:2]
    bw, bh = box[2] - box[0], box[3] - box[1]
    s = w / 1920.0
    if not (55 * s <= bw <= 270 * s and 16 * s <= bh <= 80 * s):
        return False
    if not 2.4 <= bw / bh <= 5.2:
        return False
    x1, y1 = int(max(0, box[0])), int(max(0, box[1]))
    x2, y2 = int(min(w, box[2])), int(min(h, box[3]))
    if x2 - x1 < 20 or y2 - y1 < 10:
        return False
    gray = cv2.cvtColor(frame[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
    if float(gray.std()) < 26:
        return False
    dark = float((gray < 95).mean())
    light = float((gray > 165).mean())
    return 0.06 <= dark <= 0.85 and (dark >= 0.10 or light >= 0.10)


def colour_plate_regions(frame):
    """Plate-coloured rectangles (white/yellow/green/blue/dark), lower half."""
    h, w = frame.shape[:2]
    s = w / 1920.0
    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    masks = {
        "white": cv2.inRange(hsv, (0, 0, 165), (180, 75, 255)),
        "yellow": cv2.inRange(hsv, (14, 80, 90), (36, 255, 255)),
        "green": cv2.inRange(hsv, (34, 55, 45), (86, 255, 255)),
        "blue": cv2.bitwise_or(cv2.inRange(hsv, (85, 45, 60), (110, 255, 255)),
                               cv2.inRange(hsv, (78, 30, 80), (98, 255, 255))),
        "dark": cv2.inRange(hsv, (0, 0, 0), (180, 255, 72)),
    }
    boxes = []
    for name, mask in masks.items():
        top = 0.48 if name != "blue" else 0.45
        mask[:int(h * top), :] = 0
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 11), np.uint8))
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL,
                                       cv2.CHAIN_APPROX_SIMPLE)
        for c in contours:
            x, y, bw, bh = cv2.boundingRect(c)
            if not (42 * s <= bw <= 270 * s and 12 * s <= bh <= 80 * s):
                continue
            if not 2.2 <= bw / bh <= 5.8:
                continue
            if cv2.contourArea(c) / (bw * bh) < 0.55:
                continue
            if y + bh > h * 0.97:
                continue
            if name == "green" and y + bh / 2 < h * 0.55:
                continue                  # green road signs live higher
            crop = gray[y:y + bh, x:x + bw]
            if float(crop.std()) < 30:
                continue
            dark = float((crop < 95).mean())
            light = float((crop > 165).mean())
            if name == "dark":
                if not 0.04 <= light <= 0.55:
                    continue
            elif not 0.06 <= dark <= 0.70:
                continue
            if name == "blue" and float(hsv[y:y + bh, x:x + bw, 1].mean()) < 60:
                continue
            boxes.append(np.array([x, y, x + bw, y + bh], float))
    boxes.sort(key=lambda b: -(b[2] - b[0]))
    kept = []
    for b in boxes:
        if all(iou(b, k) <= 0.4 for k in kept):
            kept.append(b)
    return kept[:4]


# --------------------------------------------------------------------------
# Pass 1: sample, detect, link into tracks
# --------------------------------------------------------------------------
def analyze(path, detector, cfg, stride_override=None, progress_cb=None):
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        raise RuntimeError("영상을 열 수 없습니다")
    fps = cap.get(cv2.CAP_PROP_FPS)
    if not fps or fps <= 0 or fps > 240:
        fps = 30.0
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    stride = stride_override or max(1, round(fps / cfg.detect_fps))
    gap_limit = max(stride * 8, int(fps * 4.0))
    tracks, scene, n = [], 0, 0
    prev_gray, prev_had_boxes = None, True
    started, last_report = time.time(), time.time()
    try:
        while True:
            if n % stride == 0:
                ok, frame = cap.read()
                if not ok:
                    break
                small = cv2.cvtColor(cv2.resize(frame, (160, 90),
                                                interpolation=cv2.INTER_AREA),
                                     cv2.COLOR_BGR2GRAY)
                if prev_gray is not None:
                    diff = float(cv2.absdiff(small, prev_gray).mean())
                    if diff > 38:
                        scene += 1
                    # Static, empty scene: nothing new can be hiding in it.
                    if (cfg.mode != "precise" and not prev_had_boxes
                            and diff < 0.35 and n > 0):
                        prev_gray = small
                        n += 1
                        continue
                prev_gray = small
                dets, _ = scan_frame(detector, frame, cfg)
                prev_had_boxes = bool(dets)
                active = [t for t in tracks
                          if t.scene == scene and 0 < n - t.last_frame <= gap_limit]
                pairs = []
                for ti, t in enumerate(active):
                    dt = n - t.last_frame
                    predicted = t.last_box + t.velocity() * dt * 0.85
                    bw = max(20.0, t.last_box[2] - t.last_box[0])
                    for di, d in enumerate(dets):
                        dist = float(np.linalg.norm(center(d.box) - center(predicted)))
                        if dist > bw * 5.0 + 90:
                            continue
                        area_ratio = abs(np.log(max(1.0, np.prod(d.box[2:] - d.box[:2]))
                                                / max(1.0, np.prod(t.last_box[2:] - t.last_box[:2]))))
                        cost = dist / (bw + 20) + 0.7 * (1 - iou(predicted, d.box)) \
                            + 0.3 * area_ratio
                        pairs.append((cost, ti, di))
                used_t, used_d, matched = set(), set(), {}
                for _, ti, di in sorted(pairs):
                    if ti not in used_t and di not in used_d:
                        used_t.add(ti); used_d.add(di)
                        matched[di] = active[ti]
                for di, d in enumerate(dets):
                    track = matched.get(di)
                    if track is None:
                        track = Track(scene=scene)
                        tracks.append(track)
                    track.points.append((n, d.box, d.conf, d.source))
                fh, fw = frame.shape[:2]
                unmatched = [t for ti, t in enumerate(active) if ti not in used_t
                             and n - t.last_frame <= fps * 3
                             and (t.max_conf >= 0.12 or len(t.points) >= 2)]
                unmatched.sort(key=lambda t: -t.max_conf)
                for t in unmatched[:cfg.roi_cap]:
                    dt = n - t.last_frame
                    predicted = t.last_box + t.velocity() * dt * 0.85
                    bw = predicted[2] - predicted[0]
                    bh = predicted[3] - predicted[1]
                    if bw < 12 or bh < 6 or predicted[2] < 0 or predicted[3] < 0 \
                            or predicted[0] >= fw or predicted[1] >= fh:
                        continue
                    cx, cy = center(predicted)
                    x1 = int(max(0, cx - bw * 1.8)); x2 = int(min(fw, cx + bw * 1.8))
                    y1 = int(max(0, cy - bh * 2.6)); y2 = int(min(fh, cy + bh * 2.6))
                    if x2 - x1 < 24 or y2 - y1 < 16:
                        continue
                    crop = frame[y1:y2, x1:x2]
                    best = _best_in_crop(detector, crop, (x1, y1), predicted,
                                         conf_thresh=0.15, size_guard=True,
                                         use_tiny=cfg.crop_tiny)
                    if best is None and cfg.roi_enhanced:
                        alt = _best_in_crop(detector, enhance(crop), (x1, y1),
                                            predicted, conf_thresh=0.15,
                                            size_guard=True,
                                            use_tiny=cfg.crop_tiny)
                        if alt and (best is None or alt.conf > best.conf):
                            best = alt
                    if best is not None and best.conf >= 0.18:
                        box = best.box if iou(best.box, predicted) > 0.05 else predicted
                        t.points.append((n, box, max(0.10, best.conf), "track-roi"))
                    elif t.max_conf >= 0.35 and len(t.points) >= 3:
                        # Strong track, momentarily invisible: hold the mask
                        # at the predicted spot rather than letting it drop.
                        # Cap the TOTAL hold from the last real detection:
                        # hold points must not reset the clock, or a wrong
                        # box is dragged to the end of the video.
                        last_real = max((p[0] for p in t.points
                                         if p[3] != "track-hold"), default=None)
                        if last_real is not None and n - last_real <= fps * 1.5:
                            t.points.append((n, predicted, 0.10, "track-hold"))
                if time.time() - last_report > 1.5:
                    last_report = time.time()
                    pct_num = int(round(100.0 * n / total)) if total else 0
                    pct = f"{pct_num}%" if total else f"{n}프레임"
                    if progress_cb and total:
                        progress_cb("detect", pct_num)
                    print(f"  탐지 {pct} ({n}프레임, 추론 {detector.calls}회)", flush=True)
            else:
                if not cap.grab():       # decode-skip frames we do not sample
                    break
            n += 1
    finally:
        cap.release()

    kept = []
    for t in tracks:
        estimate_only = all(src.endswith("estimate") for _, _, _, src in t.points)
        if estimate_only:
            if len(t.points) >= 3:
                kept.append(smooth_track(t))
        elif (t.max_conf >= cfg.confirm_conf
                or (len(t.points) >= 2 and t.max_conf >= 0.07)
                or (len(t.points) >= 3 and t.max_conf >= 0.04)):
            kept.append(smooth_track(t))
    info = {"fps": fps, "frames": n, "stride": stride,
            "raw_tracks": len(tracks), "analyze_seconds": time.time() - started}
    return kept, info


def smooth_track(track):
    """Symmetric 3-point smoothing: less jitter, no time lag."""
    pts = track.points
    if len(pts) >= 3:
        boxes = [p[1] for p in pts]
        smoothed = [boxes[0]]
        for i in range(1, len(boxes) - 1):
            smoothed.append(0.15 * boxes[i - 1] + 0.7 * boxes[i] + 0.15 * boxes[i + 1])
        smoothed.append(boxes[-1])
        # Partial-box repair: a detection that grabs only half the plate
        # (width collapses for a sample or two while the plate itself
        # stays wide) leaves digits exposed even with margins. Compare
        # against the widest nearby samples (original, pre-smoothing
        # boxes) and restore width, centred where those wide samples are.
        widths = [b[2] - b[0] for b in boxes]
        for i in range(len(smoothed)):
            near = [j for j in range(max(0, i - 2), min(len(boxes), i + 3))
                    if j != i]
            if not near:
                continue
            wide = sorted(near, key=lambda j: -widths[j])[:2]
            ref_w = float(np.mean([widths[j] for j in wide]))
            bw = widths[i]
            if ref_w > 0 and bw < 0.72 * ref_w:
                cx = float(np.mean([(boxes[j][0] + boxes[j][2]) / 2
                                    for j in wide]))
                smoothed[i] = smoothed[i].copy()
                smoothed[i][0] = cx - ref_w / 2
                smoothed[i][2] = cx + ref_w / 2
        track.points = [(p[0], smoothed[i], p[2], p[3]) for i, p in enumerate(pts)]
    return track


# --------------------------------------------------------------------------
# Pass 2: render with interpolation + optical-flow tail following
# --------------------------------------------------------------------------
def tracking_gray(frame):
    h, w = frame.shape[:2]
    scale = min(1.0, 960 / w)
    small = (cv2.resize(frame, None, fx=scale, fy=scale,
                        interpolation=cv2.INTER_AREA) if scale < 1 else frame)
    return cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), scale


def advance_box(previous, current, box, scale):
    """Optical-flow step for a box (same approach as v1/manual patch)."""
    b = box * scale
    x1, y1, x2, y2 = b
    bw, bh = max(8.0, x2 - x1), max(5.0, y2 - y1)
    left = max(0, int(x1 - bw * 0.65)); top = max(0, int(y1 - bh * 2.5))
    right = min(previous.shape[1], int(x2 + bw * 0.65))
    bottom = min(previous.shape[0], int(y2 + bh * 1.5))
    if right - left < 8 or bottom - top < 6:
        return None
    prev_roi = previous[top:bottom, left:right]
    curr_roi = current[top:bottom, left:right]
    points = cv2.goodFeaturesToTrack(prev_roi, maxCorners=60, qualityLevel=0.015,
                                     minDistance=3, blockSize=3)
    if points is None or len(points) < 5:
        return None
    criteria = (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 25, 0.02)
    nxt, status, _ = cv2.calcOpticalFlowPyrLK(prev_roi, curr_roi, points, None,
                                              winSize=(21, 21), maxLevel=3,
                                              criteria=criteria)
    if nxt is None:
        return None
    back, back_status, _ = cv2.calcOpticalFlowPyrLK(curr_roi, prev_roi, nxt, None,
                                                    winSize=(21, 21), maxLevel=3,
                                                    criteria=criteria)
    if back is None:
        return None
    good = ((status.ravel() > 0) & (back_status.ravel() > 0)
            & (np.linalg.norm(points - back, axis=2).ravel() < 1.8))
    if int(good.sum()) < 5:
        return None
    offset = np.array([left, top], dtype=np.float32)
    src = points[good].reshape(-1, 2) + offset
    dst = nxt[good].reshape(-1, 2) + offset
    matrix, inliers = cv2.estimateAffinePartial2D(src, dst, method=cv2.RANSAC,
                                                  ransacReprojThreshold=2.0)
    if matrix is None or inliers is None or int(inliers.sum()) < 4 \
            or float(inliers.mean()) < 0.40:
        return None
    zoom = float(np.linalg.norm(matrix[:, 0]))
    if not 0.94 <= zoom <= 1.06:
        return None
    corners = np.array([[[x1, y1], [x2, y1], [x2, y2], [x1, y2]]], np.float32)
    moved = cv2.transform(corners, matrix)[0]
    result = np.array([moved[:, 0].min(), moved[:, 1].min(),
                       moved[:, 0].max(), moved[:, 1].max()]) / scale
    if np.linalg.norm(center(result) - center(box)) > max(15, (box[2] - box[0]) * 0.8):
        return None
    if result[2] < 0 or result[3] < 0 \
            or result[0] >= current.shape[1] / scale \
            or result[1] >= current.shape[0] / scale:
        return None
    # Never let the followed box outgrow plate-like limits.
    return clamp_box(result, current.shape[1] / scale, current.shape[0] / scale)


def clamp_box(box, w, h, max_w=0.16, max_h=0.08):
    """Shrink an overgrown box around its centre to plate-like limits."""
    box = np.asarray(box, float).copy()
    cx, cy = center(box)
    bw = min(box[2] - box[0], w * max_w)
    bh = min(box[3] - box[1], h * max_h)
    return np.array([cx - bw / 2, cy - bh / 2, cx + bw / 2, cy + bh / 2])


def pixelate(frame, box, extra=0.0):
    h, w = frame.shape[:2]
    box = clamp_box(box, w, h)
    x1, y1, x2, y2 = box
    bw, bh = x2 - x1, y2 - y1
    if bw <= 0 or bh <= 0:
        return
    # A plate-shaped box is wide; a near-square box usually means only
    # part of the plate was grabbed. Widen it toward plate aspect before
    # margins (clamp_box above already caps the total size).
    if bw < bh * 2.8:
        cx = (x1 + x2) / 2
        bw = min(bh * 2.8, w * 0.16)
        x1, x2 = cx - bw / 2, cx + bw / 2
    mx, my = bw * 0.22 + extra, bh * 0.38 + extra * 0.6
    x1 = max(0, int(x1 - mx)); y1 = max(0, int(y1 - my))
    x2 = min(w, int(x2 + mx)); y2 = min(h, int(y2 + my))
    if x2 <= x1 or y2 <= y1:
        return
    crop = frame[y1:y2, x1:x2]
    # ~10 cells across the plate regardless of size: digits never survive.
    small_w = max(1, min(10, (x2 - x1) // 6))
    small_h = max(1, min(4, (y2 - y1) // 6))
    small = cv2.resize(crop, (small_w, small_h), interpolation=cv2.INTER_AREA)
    frame[y1:y2, x1:x2] = cv2.resize(small, (x2 - x1, y2 - y1),
                                     interpolation=cv2.INTER_NEAREST)


def build_masks(tracks, count, stride, fps, frame_w=None, frame_h=None):
    """frame -> [(box, extra_margin_px)], plus optical-flow start points."""
    masks, endings = {}, {}
    pre = min(int(fps * 1.20), stride * 6)
    for t in tracks:
        times = [p[0] for p in t.points]
        if len(t.points) >= 2:
            v = t.velocity()
            # A track that starts near the video's beginning was almost
            # certainly on screen from frame 0 (detection just lagged):
            # extrapolate back to the start so the opening frames are not
            # exposed. Later starts keep the short pre-roll, since the
            # vehicle may genuinely not have been there earlier.
            back_to = 0 if times[0] <= fps * 2.5 else max(0, times[0] - pre)
            hv = t.head_velocity()
            bw0 = t.points[0][1][2] - t.points[0][1][0]
            for n in range(back_to, times[0]):
                back = times[0] - n
                box = t.points[0][1] - hv * back
                if frame_w and frame_h:
                    cx, cy = center(box)
                    if not (0 <= cx < frame_w and 0 <= cy < frame_h):
                        continue      # extrapolated off screen: not there yet
                masks.setdefault(n, []).append(
                    (box, min(42.0, back * 2.0, bw0 * 0.6)))
            end_n = times[-1] + stride
            if end_n < count:
                endings.setdefault(end_n, []).append(
                    (t.last_box + v * stride, v))
        for n in range(max(0, times[0] - stride), min(count, times[-1] + stride + 1)):
            j = int(np.searchsorted(times, n))
            if j == 0:
                box, extra = t.points[0][1], 6.0
            elif j == len(t.points):
                box, extra = t.last_box, 6.0
            else:
                (na, ba, _, _), (nb, bb, _, _) = t.points[j - 1], t.points[j]
                if (nb - na > stride * 3
                        and np.linalg.norm(center(bb) - center(ba))
                        > (ba[2] - ba[0]) * 5
                        and min(n - na, nb - n) > stride * 2):
                    continue              # likely identity switch; skip middle
                f = (n - na) / max(1, nb - na)
                box = ba * (1 - f) + bb * f
                # Wider margin mid-gap, where interpolation is least certain.
                travel = float(np.linalg.norm(center(bb) - center(ba)))
                extra = min(28.0, travel * 0.22 * np.sin(np.pi * f))
            masks.setdefault(n, []).append((box, extra))
    return masks, endings


def find_ffmpeg():
    for c in (ROOT / "ffmpeg.exe", ASSETS / "ffmpeg.exe", ROOT / "ffmpeg"):
        if c.exists():
            return str(c)
    return "ffmpeg"


_ENCODER_CACHE = {}


def pick_encoder(ffmpeg):
    """Probe hardware H.264 encoders once; fall back to libx264."""
    if ffmpeg in _ENCODER_CACHE:
        return _ENCODER_CACHE[ffmpeg]
    candidates = [
        ("h264_nvenc", ["-preset", "p1", "-cq", "23", "-b:v", "0"]),
        ("h264_qsv", ["-global_quality", "23"]),
        ("h264_amf", ["-quality", "speed", "-rc", "cqp", "-qp_i", "23", "-qp_p", "23"]),
    ]
    chosen = ("libx264", ["-preset", "superfast", "-crf", "23"])
    for name, opts in candidates:
        try:
            r = subprocess.run(
                [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                 "-i", "color=c=black:s=320x240:r=10:d=0.3", "-frames:v", "2",
                 "-c:v", name, *opts, "-pix_fmt", "yuv420p", "-f", "null", "-"],
                capture_output=True, timeout=20)
            if r.returncode == 0:
                chosen = (name, opts)
                break
        except Exception:
            continue
    _ENCODER_CACHE[ffmpeg] = chosen
    return chosen


def _drain_stderr(stream, buf):
    try:
        for line in iter(stream.readline, b""):
            buf.append(line.decode("utf-8", "replace"))
    except Exception:
        pass
    finally:
        try:
            stream.close()
        except Exception:
            pass


def _render_once(path, out, tracks, info, keep_resolution=False, max_width=1280,
                 no_audio=False, progress_cb=None, audio_copy=True):
    cap = cv2.VideoCapture(str(path))
    fps = info["fps"]
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    if w <= 0 or h <= 0:
        cap.release()
        raise RuntimeError("영상 크기 확인 실패")
    count, stride = info["frames"], info["stride"]
    ow = w if keep_resolution else min(max_width, w)
    ow = max(2, ow // 2 * 2)
    oh = max(2, round(h * ow / w / 2) * 2)
    masks, endings = build_masks(tracks, count, stride, fps, w, h)
    ffmpeg = find_ffmpeg()
    encoder, enc_opts = pick_encoder(ffmpeg)
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "rawvideo",
           "-pix_fmt", "bgr24", "-s", f"{ow}x{oh}", "-r", str(fps), "-i", "pipe:0",
           "-i", str(path), "-map", "0:v:0"]
    if not no_audio:
        cmd += ["-map", "1:a?"]
    cmd += ["-c:v", encoder, *enc_opts, "-pix_fmt", "yuv420p"]
    if not no_audio:
        cmd += ["-c:a", "copy"] if audio_copy else ["-c:a", "aac", "-b:a", "160k"]
    cmd += ["-movflags", "+faststart", "-y", str(out)]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    err_buf = deque(maxlen=60)
    err_thread = threading.Thread(target=_drain_stderr, args=(proc.stderr, err_buf), daemon=True)
    err_thread.start()
    n, previous, followers = 0, None, []   # followers: [box, velocity, misses, age]
    max_follow = max(6, int(fps * 20))   # once seen, follow to the end
    started, last_report = time.time(), time.time()
    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            need_gray = bool(followers) or n in endings or (n + 1) in endings
            gray = scale = None
            if need_gray:
                gray, scale = tracking_gray(frame)
                if previous is not None and followers:
                    cut = float(cv2.absdiff(cv2.resize(previous, (96, 54)),
                                            cv2.resize(gray, (96, 54))).mean()) > 38
                    if cut:
                        followers = []
                    else:
                        updated = []
                        for box, velocity, misses, age in followers:
                            if age >= max_follow:
                                continue
                            moved = advance_box(previous, gray, box, scale)
                            if moved is None:
                                if misses >= 45:
                                    continue
                                moved = box + velocity
                                velocity = velocity * 0.95
                                misses += 1
                                if moved[2] < 0 or moved[0] >= w \
                                        or moved[3] < 0 or moved[1] >= h:
                                    continue
                            else:
                                velocity = velocity * 0.5 + (moved - box) * 0.5
                                misses = 0
                            if (moved[2] - moved[0] > w * 0.30
                                    or moved[3] - moved[1] > h * 0.18):
                                continue
                            updated.append([moved, velocity, misses, age + 1])
                        followers = updated
                previous = gray
            else:
                previous = None
            for box, velocity in endings.get(n, []):
                followers.append([box.copy(), velocity.copy(), 0, 0])
            followers = followers[-12:]   # bound render cost
            for box, extra in masks.get(n, []):
                pixelate(frame, box, extra)
            for box, _, _, _ in followers:
                pixelate(frame, box, 3.0)
            if (ow, oh) != (w, h):
                frame = cv2.resize(frame, (ow, oh), interpolation=cv2.INTER_AREA)
            if not frame.flags["C_CONTIGUOUS"]:
                frame = np.ascontiguousarray(frame)
            try:
                proc.stdin.write(memoryview(frame))
            except (BrokenPipeError, OSError):
                err_thread.join(timeout=2)
                err = "".join(err_buf)[-800:]
                raise RuntimeError(f"영상 인코딩 실패 ({encoder}): {err}")
            n += 1
            if time.time() - last_report > 1.5:
                last_report = time.time()
                pct_num = int(round(100.0 * n / count)) if count else 0
                pct = f"{pct_num}%" if count else f"{n}프레임"
                if progress_cb and count:
                    progress_cb("render", pct_num)
                print(f"  저장 {pct} ({n}프레임)", flush=True)
        proc.stdin.close()
        code = proc.wait()
        err_thread.join(timeout=2)
        if code != 0:
            err = "".join(err_buf)[-800:]
            raise RuntimeError(f"영상 인코딩 실패 ({encoder}): {err}")
    finally:
        cap.release()
        if proc.poll() is None:
            proc.kill()
    return {"encoder": encoder, "render_seconds": time.time() - started,
            "out_size": (ow, oh)}


def _audio_copy_failure(exc):
    msg = str(exc).lower()
    return any(k in msg for k in (
        "codec", "audio", "could not find tag", "not currently supported in container",
        "invalid argument", "error initializing output stream"))


def render(path, out, tracks, info, keep_resolution=False, max_width=1280,
           no_audio=False, progress_cb=None):
    """Render with audio stream-copy; fall back to AAC re-encode when the
    source audio codec cannot live in an MP4 container (AVI/WMV etc.)."""
    try:
        return _render_once(path, out, tracks, info, keep_resolution,
                            max_width, no_audio, progress_cb, audio_copy=True)
    except RuntimeError as exc:
        if no_audio or not _audio_copy_failure(exc):
            raise
        print("  오디오 복사 실패, AAC로 다시 인코딩합니다.", flush=True)
        try:
            Path(out).unlink(missing_ok=True)
        except OSError:
            pass
        return _render_once(path, out, tracks, info, keep_resolution,
                            max_width, no_audio, progress_cb, audio_copy=False)


# --------------------------------------------------------------------------
def find_model():
    for c in (ROOT / "models" / "plate_detect_v1.onnx",
              ASSETS / "models" / "plate_detect_v1.onnx"):
        if c.exists():
            return c
    raise SystemExit("plate_detect_v1.onnx 모델을 찾을 수 없습니다")


def _emit_event(tag, payload):
    print(f"@@{tag} {json.dumps(payload, ensure_ascii=False)}", flush=True)


def _unique_output_path(outdir, stem, source=None, tail=""):
    """결과 파일 경로를 만든다. 기존 파일·원본과 겹치면 _2, _3 번호를 붙인다.

    덮어쓰기는 하지 않는다. 원본과 같은 폴더에 저장해도 원본은 그대로 남는다.
    """
    outdir = Path(outdir)
    src = None
    if source is not None:
        try:
            src = Path(source).resolve()
        except OSError:
            src = None
    n = 1
    while True:
        name = stem + tail + ".mp4" if n == 1 else f"{stem}_{n}{tail}.mp4"
        cand = outdir / name
        if not cand.exists():
            if src is None:
                return cand
            try:
                if cand.resolve() != src:
                    return cand
            except OSError:
                return cand
        n += 1


def main():
    parser = argparse.ArgumentParser(description="자동차 번호판 자동 모자이크 (plate-mosaic-pro)")
    parser.add_argument("input", type=Path, nargs="?")
    parser.add_argument("output", type=Path, nargs="?")
    parser.add_argument("--batch-manifest", type=Path, default=None,
                        help="GUI 일괄 처리 매니페스트 JSON 경로 (모델 1회 로딩)")
    parser.add_argument("--mode", choices=list(MODES), default=None,
                        help="veryfast=매우 빠름(오래된 PC용), fast=빠름, "
                             "balanced=보통(기본), precise=정밀 "
                             "(생략 시 mode.txt, 없으면 balanced)")
    parser.add_argument("--no-manual-prompt", action="store_true",
                        help="끝난 뒤 수동 보정을 열지 묻지 않음")
    parser.add_argument("--stride", type=int, default=None,
                        help="탐지 프레임 간격 직접 지정 (기본: 모드별 자동)")
    parser.add_argument("--provider", choices=["auto", "gpu", "cpu"], default="auto")
    parser.add_argument("--assets", default=None,
                        help="기존 plate-mosaic 폴더 경로 (기본: 옆 폴더 자동 탐색)")
    parser.add_argument("--fallback-mask", action="store_true",
                        help="후미등 추정 영역도 가림 (balanced/precise 모드에서는 기본 활성)")
    parser.add_argument("--no-audio", action="store_true", help="오디오 제거")
    parser.add_argument("--keep-resolution", action="store_true",
                        help="원본 해상도 유지 (기본: 너비 1280으로 축소)")
    parser.add_argument("--max-width", type=int, default=1280)
    parser.add_argument("--overwrite", action="store_true",
                        help=argparse.SUPPRESS)  # 구버전 호환용, 무시됨 (덮어쓰기 없음)
    parser.add_argument("--record-log", action="store_true",
                        help="처리 기록 텍스트(.txt) 파일을 결과 폴더에 만듦 (기본: 만들지 않음)")
    args = parser.parse_args()

    global ASSETS
    if args.assets:
        ASSETS = find_assets(args.assets)

    batch_mode = args.batch_manifest is not None
    if batch_mode:
        manifest = json.loads(args.batch_manifest.read_text(encoding="utf-8"))
        outdir = Path(manifest["outdir"])
        args.mode = manifest.get("mode", "balanced")
        args.keep_resolution = bool(manifest.get("keep_res", False))
        args.record_log = bool(manifest.get("record_log", False))
        args.no_manual_prompt = True
        jobs = [(Path(it["input"]), it.get("output_stem") or Path(it["input"]).stem)
                for it in manifest.get("items", []) if Path(it["input"]).is_file()]
        if not jobs:
            raise SystemExit("처리할 영상 파일이 없습니다")
        args.output = outdir
    else:
        if args.input is None or args.output is None:
            raise SystemExit("입력 경로와 출력 경로를 지정하세요")
        if not args.input.exists():
            raise SystemExit("입력 경로를 확인하세요")
        if args.input.is_dir() and args.output.resolve().is_relative_to(args.input.resolve()):
            raise SystemExit("결과 폴더는 입력 폴더 밖에 지정하세요")
        if args.mode is None:
            mode_file = ROOT / "mode.txt"
            text = mode_file.read_text(encoding="utf-8").strip().lower() \
                if mode_file.exists() else ""
            args.mode = text if text in MODES else "balanced"
        exts = (".mp4", ".mov", ".mkv", ".avi", ".m4v", ".wmv")
        files = ([args.input] if args.input.is_file()
                 else sorted(p for p in args.input.rglob("*") if p.suffix.lower() in exts))
        if not files:
            raise SystemExit("처리할 영상 파일이 없습니다")
        jobs = [(p, f"{i:04d}_{p.stem}" if len(files) > 1 else p.stem)
                for i, p in enumerate(files, 1)]

    options_file = ROOT / "options.txt"
    if options_file.exists():
        opts = "\n".join(line for line in
                         options_file.read_text(encoding="utf-8").lower().splitlines()
                         if not line.strip().startswith("#"))
        args.no_audio = args.no_audio or "no-audio" in opts
        args.keep_resolution = args.keep_resolution or "keep-resolution" in opts
    cfg = MODES[args.mode if args.mode in MODES else "balanced"]
    if args.fallback_mask:
        cfg.fallback_mask = True
    args.output.mkdir(parents=True, exist_ok=True)

    detector = EnsembleDetector(provider=args.provider)
    gpu = {"DmlExecutionProvider": "GPU", "GPU+CPU": "GPU+CPU"}.get(
        detector.provider, "CPU")
    print(f"모드 {cfg.mode} / 탐지 장치 {gpu} ({detector.provider}) / "
          f"초기화 워밍업 {detector.bench_ms:.0f}ms", flush=True)
    if gpu == "CPU" and args.provider != "cpu":
        if _ORT_IMPORT_ERROR is not None:
            reason = f"GPU 패키지 로딩 실패: {_ORT_IMPORT_ERROR}"
        else:
            reason = f"사용 가능한 실행 장치: {ort.get_available_providers()}"
        print(f"  (CPU로 실행합니다. {reason})", flush=True)

    log = None
    log_f = None
    if args.record_log:
        log = args.output / ("처리기록_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ".txt")
        log_f = log.open("w", encoding="utf-8")
        log_f.write("번호판 모자이크 처리 기록\n")
        log_f.write(f"시작: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} / 모드: {cfg.mode}\n")
        log_f.write("-" * 60 + "\n")

    def record(src, out, status, confirmed="", raw="", calls=0, secs=0):
        if log_f is None:
            return
        log_f.write(f"원본: {src}\n")
        log_f.write(f"결과: {out or '(없음)'}\n")
        log_f.write(f"상태: {status}\n")
        if confirmed != "":
            log_f.write(f"확정 추적 수: {confirmed} / 원본 추적 수: {raw} / 추론 횟수: {calls}\n")
        log_f.write(f"처리 시간: {secs}초\n")
        log_f.write("-" * 60 + "\n")
        log_f.flush()

    total_video, total_time = 0.0, 0.0
    try:
        for i, (path, base_name) in enumerate(jobs, 1):
            idx0 = i - 1
            print(f"[{i}/{len(jobs)}] {path.name} 번호판 탐지 중", flush=True)
            if batch_mode:
                _emit_event("PROGRESS", {"index": idx0, "stage": "detect", "pct": 0})
            calls_before, t0 = detector.calls, time.time()
            temp = None
            try:
                pcb = (lambda stg, pct, idx0=idx0: _emit_event("PROGRESS", {"index": idx0, "stage": stg, "pct": pct})) if batch_mode else None
                tracks, info = analyze(path, detector, cfg, args.stride, progress_cb=pcb)
                suffix = "" if tracks else "_검토필요"
                # 결과 파일명: 원본이름_mosaic.mp4 (겹치면 _mosaic_2, _mosaic_3 ...)
                # 원본과 같은 폴더에 저장해도 원본을 덮어쓰지 않는다.
                out = _unique_output_path(
                    args.output, base_name + "_mosaic", source=path, tail=suffix)
                temp = out.with_name(out.stem + f".partial-{os.getpid()}.mp4")
                print(f"  확정 추적 {len(tracks)}개, 모자이크 영상 저장 중", flush=True)
                if batch_mode:
                    _emit_event("PROGRESS", {"index": idx0, "stage": "render", "pct": 0})
                rinfo = render(path, temp, tracks, info,
                               keep_resolution=args.keep_resolution,
                               max_width=args.max_width, no_audio=args.no_audio,
                               progress_cb=pcb)
                os.replace(temp, out)
                temp = None
                elapsed = time.time() - t0
                duration = info["frames"] / info["fps"] if info["fps"] else 0
                total_video += duration
                total_time += elapsed
                speed = f", 영상 길이의 {elapsed / duration:.2f}배 시간" if duration else ""
                print(f"  완료 {elapsed:.1f}초 (인코더 {rinfo['encoder']}{speed})",
                      flush=True)
                record(path, out,
                       "검토 권장" if tracks else "미탐지, 검토 필요",
                       len(tracks), info["raw_tracks"],
                       detector.calls - calls_before, round(elapsed, 1))
                if batch_mode:
                    _emit_event("ITEM", {"index": idx0, "status": "done", "output": str(out)})
            except Exception as exc:
                import traceback
                traceback.print_exc()
                record(path, "", f"오류: {exc}", 0, 0,
                       detector.calls - calls_before,
                       round(time.time() - t0, 1))
                if batch_mode:
                    _emit_event("ITEM", {"index": idx0, "status": "error", "message": str(exc)})
            finally:
                if temp is not None and temp.exists():
                    temp.unlink()          # never leave a partial to block reruns
    finally:
        if log_f is not None:
            log_f.close()
    if total_video and total_time:
        print(f"전체: 영상 {total_video:.0f}초를 {total_time:.0f}초에 처리 "
              f"(실시간 대비 {total_time / total_video:.2f}배)", flush=True)
    print(f"완료. 기록 {log}" if log else "완료.", flush=True)


if __name__ == "__main__":
    _err_log = _writable_dir(ROOT, "logs") / "error-log.txt"
    try:
        if _err_log.exists() and _err_log.stat().st_size > 2 * 1024 * 1024:
            _err_log.write_text("", encoding="utf-8")
        import faulthandler
        _fh = open(_err_log, "a", encoding="utf-8")
        faulthandler.enable(file=_fh)
    except Exception:
        pass
    try:
        main()
    except Exception:
        import traceback
        traceback.print_exc()
        try:
            with open(_err_log, "a", encoding="utf-8") as fh:
                fh.write("\n" + datetime.now().isoformat() + "\n")
                fh.write(traceback.format_exc())
        except Exception:
            pass
        raise
