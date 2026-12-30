# -*- coding: utf-8 -*-
# 풀모자 FullMoza - 번호판 자동 모자이크 (plate-mosaic) v1.0
# Copyright (C) 2026 wonmoxxx-star
# AGPL-3.0으로 배포됩니다. / Distributed under AGPL-3.0.
"""Manual license-plate mosaic helper for plate-mosaic-pro (standalone)."""
import re
import argparse
import json
import os
import subprocess
import sys
import threading
from collections import deque
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR  # standalone: packages/ and ffmpeg.exe live beside this file
PACKAGES = ROOT / "packages"
if PACKAGES.exists():
    sys.path.insert(0, str(PACKAGES))

import cv2
import numpy as np

cv2.setNumThreads(max(2, min(8, os.cpu_count() or 4)))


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


def _pick_encoder(ffmpeg):
    """Probe hardware H.264 encoders once; fall back to libx264."""
    candidates = [
        ("h264_nvenc", ["-preset", "p1", "-cq", "20", "-b:v", "0"]),
        ("h264_qsv", ["-global_quality", "20"]),
        ("h264_amf", ["-quality", "speed", "-rc", "cqp", "-qp_i", "20", "-qp_p", "20"]),
    ]
    for name, opts in candidates:
        try:
            r = subprocess.run(
                [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                 "-i", "color=c=black:s=320x240:r=10:d=0.3", "-frames:v", "2",
                 "-c:v", name, *opts, "-pix_fmt", "yuv420p", "-f", "null", "-"],
                capture_output=True, timeout=20,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if r.returncode == 0:
                return name, opts
        except Exception:
            continue
    return "libx264", ["-preset", "veryfast", "-crf", "20"]


def load_tracks(path):
    if not path or not Path(path).exists():
        return {"tracks": []}
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("tracks"), list):
            return data
    except Exception:
        pass
    return {"tracks": []}


def save_tracks(path, data):
    path = Path(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def probe(path):
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        raise RuntimeError("영상을 열 수 없습니다.")
    fps = float(cap.get(cv2.CAP_PROP_FPS) or 0)
    frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
    height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
    cap.release()
    if fps <= 0 or frames <= 0 or width <= 0 or height <= 0:
        raise RuntimeError("영상 정보(FPS, 프레임 수, 크기)를 읽지 못했습니다.")
    return {"fps": fps, "frames": frames, "width": width, "height": height,
            "duration": frames / fps}


def track_kind(track):
    """Track kind; tracks saved before arrows existed are mosaic."""
    return "arrow" if track.get("kind") == "arrow" else "mosaic"


def typed_boxes_for_frame(data, frame_no):
    found = []
    for track in data.get("tracks", []):
        box = track.get("boxes", {}).get(str(frame_no))
        if box and len(box) == 4:
            found.append((track_kind(track), [float(v) for v in box]))
    return found


def box_for_frame(data, frame_no):
    return [box for _kind, box in typed_boxes_for_frame(data, frame_no)]


def draw_arrow(frame, box):
    """Draw a red down-arrow above box (e.g. over a car trunk).

    Arrow width scales with the box width; the whole arrow is clamped
    inside the frame, shifting down over the box top if there is no
    room above it.
    """
    h, w = frame.shape[:2]
    x1, y1, x2, y2 = [float(v) for v in box]
    bw = max(1.0, x2 - x1)
    arrow_w = float(np.clip(bw * 0.55, 28.0, max(28.0, w * 0.35)))
    arrow_h = arrow_w * 1.1
    gap = max(6.0, bw * 0.08)
    cx = float(np.clip((x1 + x2) / 2.0, arrow_w / 2.0 + 2, max(arrow_w / 2.0 + 2, w - arrow_w / 2.0 - 2)))
    tip_y = y1 - gap
    top_y = tip_y - arrow_h
    if top_y < 2:
        top_y = 2.0
        tip_y = top_y + arrow_h
    if tip_y > h - 2:
        tip_y = float(h - 2)
        top_y = max(2.0, tip_y - arrow_h)
    shaft_half = arrow_w * 0.19
    head_y = tip_y - arrow_h * 0.45
    pts = np.array([
        [cx - shaft_half, top_y],
        [cx + shaft_half, top_y],
        [cx + shaft_half, head_y],
        [cx + arrow_w / 2.0, head_y],
        [cx, tip_y],
        [cx - arrow_w / 2.0, head_y],
        [cx - shaft_half, head_y],
    ], dtype=np.int32)
    outline = max(2, int(round(arrow_w * 0.06)))
    cv2.polylines(frame, [pts], True, (255, 255, 255), outline + 2, cv2.LINE_AA)
    cv2.fillPoly(frame, [pts], (0, 0, 255), cv2.LINE_AA)
    cv2.polylines(frame, [pts], True, (255, 255, 255), max(1, outline // 2), cv2.LINE_AA)


def extract_frame(video, frame_no, output, tracks_json=None):
    cap = cv2.VideoCapture(str(video))
    if not cap.isOpened():
        raise RuntimeError("영상을 열 수 없습니다.")
    cap.set(cv2.CAP_PROP_POS_FRAMES, int(frame_no))
    ok, frame = cap.read()
    cap.release()
    if not ok:
        raise RuntimeError(f"{frame_no}번 프레임을 읽지 못했습니다.")
    if tracks_json:
        data = load_tracks(tracks_json)
        for kind, b in typed_boxes_for_frame(data, int(frame_no)):
            if kind == "arrow":
                draw_arrow(frame, b)
            else:
                x1, y1, x2, y2 = map(int, b)
                cv2.rectangle(frame, (x1, y1), (x2, y2), (40, 220, 80), 2)
    if not cv2.imwrite(str(output), frame):
        raise RuntimeError("미리보기 이미지 저장에 실패했습니다.")


def center(box):
    return (box[:2] + box[2:]) / 2.0


def _flow_advance(previous, current, box, scale, velocity):
    """One optical-flow step. Returns (box, inliers, ratio, turn) or None.

    Points are taken only from inside the box. The old version sampled a
    much larger region, so
    static background (road markings, buildings) often outnumbered the car
    and the box lagged behind or stayed put. Motion is a robust median
    translation plus a tightly clamped scale change, so a few bad points
    cannot stretch, shrink or spin the box in one frame.
    """
    b = box * scale
    x1, y1, x2, y2 = b
    bw, bh = max(8.0, x2 - x1), max(5.0, y2 - y1)
    vel = velocity * scale
    # Search ROI: room for the box to move, but points only near the box.
    pad_x = max(70.0, bw * 0.8) + abs(vel[0]) * 1.5
    pad_y = max(55.0, bh * 1.2) + abs(vel[1]) * 1.5
    left = max(0, int(x1 - pad_x))
    top = max(0, int(y1 - pad_y))
    right = min(previous.shape[1], int(x2 + pad_x))
    bottom = min(previous.shape[0], int(y2 + pad_y))
    if right - left < 16 or bottom - top < 12:
        return None
    prev_roi = previous[top:bottom, left:right]
    curr_roi = current[top:bottom, left:right]

    # Points from inside the box only, slightly inset from its edges:
    # the strip around a trunk/plate box is mostly road, trees and
    # buildings, whose camera-turn motion is coherent enough to
    # outvote the car exactly while turning.
    mask = np.zeros(prev_roi.shape, dtype=np.uint8)
    ix = bw * 0.02
    iy_top = bh * 0.03
    iy_bot = bh * 0.02
    mask[max(0, int(y1 + iy_top - top)):min(mask.shape[0], int(y2 - iy_bot - top) + 1),
         max(0, int(x1 + ix - left)):min(mask.shape[1], int(x2 - ix - left) + 1)] = 255
    points = cv2.goodFeaturesToTrack(prev_roi, maxCorners=160, qualityLevel=0.01,
                                     minDistance=5, blockSize=3, mask=mask)
    pts = []
    if points is not None:
        pts.append(points.reshape(-1, 2))
    # A coarse grid inside the box guarantees coverage even on smooth
    # trunk/plate surfaces where corner detectors find almost nothing.
    # It is only a fallback: grid points can land on background inside a
    # loosely dragged box, so real corners are preferred when available.
    if not pts or len(pts[0]) < 24:
        nx = int(np.clip(bw / 20, 4, 10))
        ny = int(np.clip(bh / 16, 3, 6))
        gx = np.linspace(x1 + bw * 0.15, x2 - bw * 0.15, nx) - left
        gy = np.linspace(y1 + bh * 0.18, y2 - bh * 0.18, ny) - top
        grid = np.array([[px, py] for py in gy for px in gx], dtype=np.float32)
        grid = grid[(grid[:, 0] >= 2) & (grid[:, 0] < prev_roi.shape[1] - 2) &
                    (grid[:, 1] >= 2) & (grid[:, 1] < prev_roi.shape[0] - 2)]
        if len(grid):
            pts.append(grid)
    if not pts:
        return None
    points = np.vstack(pts).astype(np.float32).reshape(-1, 1, 2)
    if len(points) < 6:
        return None

    criteria = (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 30, 0.01)
    # Seed LK with the predicted motion so fast cars stay in range.
    guess = (points + np.array([vel[0], vel[1]], dtype=np.float32)).copy()
    nxt, status, _ = cv2.calcOpticalFlowPyrLK(
        prev_roi, curr_roi, points, guess, winSize=(25, 25), maxLevel=4,
        criteria=criteria, flags=cv2.OPTFLOW_USE_INITIAL_FLOW)
    if nxt is None:
        return None
    back, back_status, _ = cv2.calcOpticalFlowPyrLK(
        curr_roi, prev_roi, nxt, points.copy(), winSize=(25, 25), maxLevel=4,
        criteria=criteria, flags=cv2.OPTFLOW_USE_INITIAL_FLOW)
    if back is None:
        return None
    src_all = points.reshape(-1, 2)
    dst_all = nxt.reshape(-1, 2)
    good = ((status.ravel() > 0) & (back_status.ravel() > 0) &
            (np.linalg.norm(src_all - back.reshape(-1, 2), axis=1) < 1.8))
    if int(good.sum()) < 6:
        return None
    src = src_all[good]
    dst = dst_all[good]
    disp = dst - src

    # Robust translation: median displacement, MAD-based outlier removal
    # (two passes). Background points moving differently are dropped here.
    keep = np.ones(len(disp), dtype=bool)
    for _ in range(2):
        med = np.median(disp[keep], axis=0)
        dist = np.linalg.norm(disp - med, axis=1)
        mad = np.median(dist[keep])
        keep = dist <= max(3.0, 4.0 * 1.4826 * mad)
        if int(keep.sum()) < 6:
            return None
    mad_count = int(keep.sum())

    # Displacement is often bimodal while turning: the car cluster
    # moves with the predicted velocity, the background cluster inside
    # the box (revealed as the car turns away) moves with the camera.
    # The median can pick the background, the box stops, the template
    # then re-learns the background and the lock is permanent. When a
    # decent-sized cluster agrees with the predicted motion, prefer
    # it over the median cluster.
    pred_disp = (vel[:2] + vel[2:]) / 2.0
    if np.linalg.norm(pred_disp) > 2.0:
        near_pred = (np.linalg.norm(disp - pred_disp, axis=1)
                     <= max(4.0, 0.6 * np.linalg.norm(pred_disp)))
        if int(near_pred.sum()) >= max(10, 0.3 * mad_count):
            keep = near_pred
            mad_count = int(keep.sum())

    # Turning cars break the single-translation assumption: the rear
    # foreshortens while the side grows, so points across the box move
    # by different amounts and MAD alone throws the turning parts away
    # (often keeping a background cluster instead). A RANSAC affine fit
    # allows displacement to vary linearly across the box -- rotation,
    # anisotropic scale and mild shear -- which is what a turning
    # trunk/plate actually does. It is only trusted when it explains
    # about as many points as the translation model and its shape
    # change for one frame is physically plausible.
    affine = None
    if len(src) >= 12:
        try:
            mat, inl = cv2.estimateAffine2D(
                src, dst, method=cv2.RANSAC, ransacReprojThreshold=2.5,
                maxIters=300, confidence=0.99)
        except cv2.error:
            mat, inl = None, None
        if mat is not None and inl is not None:
            a_inliers = inl.ravel() > 0
            lin = mat[:, :2].astype(float)
            sv = np.linalg.svd(lin, compute_uv=False)
            if (int(a_inliers.sum()) >= max(12, 0.85 * mad_count)
                    and np.all(np.isfinite(lin))
                    and 0.90 <= sv.min() and sv.max() <= 1.10
                    and np.linalg.det(lin) > 0.80):
                affine = lin
                keep = a_inliers
    src, dst, disp = src[keep], dst[keep], disp[keep]
    inliers = len(disp)
    ratio = inliers / max(1, int(good.sum()))
    move = np.median(disp, axis=0)

    # Shape change. With an affine fit, transform the box corners by
    # the (damped) linear part and take the axis-aligned extent, so
    # width and height can change independently as the car turns.
    # Without one, fall back to the old uniform zoom from pairwise
    # inlier distances. Either way the per-frame change is damped and
    # clamped: scale noise otherwise compounds into a box that
    # balloons or shrinks away, while a real turn/approach still
    # accumulates over many frames.
    old_w, old_h = box[2] - box[0], box[3] - box[1]
    turn = 0.0
    # A box clipped by the frame edge only shows part of the car, so
    # its point spread says nothing reliable about size: move only.
    clipped = (b[0] < -4 or b[1] < -4 or b[2] > previous.shape[1] + 4
               or b[3] > previous.shape[0] + 4)
    if affine is not None and not clipped and ratio >= 0.45:
        # Column norms of the linear part are the x/y scale factors
        # (rotation alone keeps them at 1). Taking the AABB of rotated
        # corners instead would inflate both sides every frame.
        sx = float(np.linalg.norm(affine[:, 0]))
        sy = float(np.linalg.norm(affine[:, 1]))
        new_w = old_w * float(np.clip(1.0 + (sx - 1.0) * 0.5, 0.975, 1.025))
        new_h = old_h * float(np.clip(1.0 + (sy - 1.0) * 0.5, 0.975, 1.025))
        # Cap how fast the aspect ratio itself may change in one frame.
        aspect = (new_w / new_h) / (old_w / old_h)
        if aspect > 1.03 or aspect < 1 / 1.03:
            fix = float(np.sqrt(np.clip(aspect, 1 / 1.03, 1.03) / aspect))
            new_w *= fix
            new_h /= fix
        turn = abs(float(np.log((new_w / new_h) / (old_w / old_h))))
    else:
        zoom = 1.0
        if inliers >= 8 and not clipped:
            sample = src[::max(1, inliers // 48)][:48]
            sample_dst = dst[::max(1, inliers // 48)][:48]
            d_src = np.linalg.norm(sample[:, None, :] - sample[None, :, :],
                                   axis=2)
            d_dst = np.linalg.norm(sample_dst[:, None, :] -
                                   sample_dst[None, :, :], axis=2)
            far = d_src > max(18.0, bw * 0.35)
            if int(far.sum()) >= 12:
                raw_zoom = float(np.median(d_dst[far] / d_src[far]))
                if np.isfinite(raw_zoom) and raw_zoom > 0:
                    zoom = float(np.clip(1.0 + (raw_zoom - 1.0) * 0.55,
                                         0.972, 1.028))
        new_w, new_h = old_w * zoom, old_h * zoom
    new_center = center(box) + move / scale
    result = np.array([new_center[0] - new_w / 2, new_center[1] - new_h / 2,
                       new_center[0] + new_w / 2, new_center[1] + new_h / 2],
                      dtype=float)
    return result, inliers, ratio, turn


def _make_template(gray, box, scale):
    """Template of the box interior, or None if too small/clipped."""
    x1, y1, x2, y2 = [int(round(v * scale)) for v in box]
    if x1 < 2 or y1 < 2 or x2 > gray.shape[1] - 2 or y2 > gray.shape[0] - 2:
        return None
    if x2 - x1 < 14 or y2 - y1 < 7:
        return None
    return gray[y1:y2, x1:x2].copy()


def _template_search(current, template, predicted, scale, widen=1.0):
    """Multi-scale template match around the predicted box.

    Returns (box, score) or None. Used when optical flow is weak/lost and
    to re-find the car after a brief occlusion.
    """
    if template is None:
        return None
    th, tw = template.shape[:2]
    pc = center(predicted) * scale
    pc = np.array([np.clip(pc[0], 0, current.shape[1]),
                   np.clip(pc[1], 0, current.shape[0])])
    bw = max(10.0, (predicted[2] - predicted[0]) * scale)
    bh = max(6.0, (predicted[3] - predicted[1]) * scale)
    rad_x = max(45.0, bw * 0.6) * widen
    rad_y = max(38.0, bh * 1.1) * widen
    best = None
    # Anisotropic factors too: a turning rear gets wider/narrower
    # relative to its height, so a uniformly scaled template of the
    # pre-turn shape matches poorly exactly when it is needed most.
    for fx, fy in ((1.0, 1.0), (0.92, 0.97), (1.08, 1.03), (0.85, 1.0),
                   (1.18, 1.0), (0.92, 1.05), (1.08, 0.95)):
        w2, h2 = int(round(tw * fx)), int(round(th * fy))
        if w2 < 10 or h2 < 5:
            continue
        left = max(0, int(pc[0] - rad_x - w2 / 2))
        top = max(0, int(pc[1] - rad_y - h2 / 2))
        right = min(current.shape[1], int(pc[0] + rad_x + w2 / 2))
        bottom = min(current.shape[0], int(pc[1] + rad_y + h2 / 2))
        if right - left < w2 or bottom - top < h2:
            continue
        tmpl = template if (fx, fy) == (1.0, 1.0) else cv2.resize(
            template, (w2, h2), interpolation=cv2.INTER_AREA)
        res = cv2.matchTemplate(current[top:bottom, left:right], tmpl,
                                cv2.TM_CCOEFF_NORMED)
        _mn, score, _ml, loc = cv2.minMaxLoc(res)
        if best is None or score > best[1]:
            cx = (left + loc[0] + w2 / 2) / scale
            cy = (top + loc[1] + h2 / 2) / scale
            w_orig, h_orig = w2 / scale, h2 / scale
            best = (np.array([cx - w_orig / 2, cy - h_orig / 2,
                              cx + w_orig / 2, cy + h_orig / 2], dtype=float),
                    float(score))
    return best


def advance_box(previous, current, box, scale):
    """Backward-compatible single optical-flow step (box or None)."""
    out = _flow_advance(previous, current, box, scale, np.zeros(4))
    return None if out is None else out[0]


def gray_for_tracking(frame):
    h, w = frame.shape[:2]
    scale = min(1.0, 1280.0 / max(1, w))
    small = cv2.resize(frame, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA) if scale < 1 else frame
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    return cv2.GaussianBlur(gray, (3, 3), 0), scale


def track_region(video, start_frame, end_frame, box, tracks_json, kind="mosaic"):
    kind = "arrow" if kind == "arrow" else "mosaic"
    start_frame, end_frame = int(start_frame), int(end_frame)
    if end_frame < start_frame:
        raise RuntimeError("종료 프레임은 시작 프레임보다 뒤여야 합니다.")
    cap = cv2.VideoCapture(str(video))
    if not cap.isOpened():
        raise RuntimeError("영상을 열 수 없습니다.")
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    if start_frame < 0 or end_frame >= total:
        cap.release()
        raise RuntimeError("지정한 프레임 범위가 영상 길이를 벗어났습니다.")
    cap.set(cv2.CAP_PROP_POS_FRAMES, start_frame)
    ok, first = cap.read()
    if not ok:
        cap.release()
        raise RuntimeError("추적 시작 프레임을 읽지 못했습니다.")
    h, w = first.shape[:2]
    b = np.array(box, dtype=float)
    b[[0, 2]] = np.clip(b[[0, 2]], 0, w)
    b[[1, 3]] = np.clip(b[[1, 3]], 0, h)
    if b[2] - b[0] < 4 or b[3] - b[1] < 4:
        cap.release()
        raise RuntimeError("드래그한 영역이 너무 작습니다.")

    previous, scale = gray_for_tracking(first)
    template = _make_template(previous, b, scale)
    template_frame = start_frame
    # A second, older anchor template: recent template follows the
    # turning shape for re-finding, anchor only corrects slow drift
    # while the shape still matches it well (straight driving).
    anchor_template = template
    anchor_frame = start_frame
    boxes = {str(start_frame): b.tolist()}
    last_box = b.copy()          # last accepted (or predicted while lost)
    confident_box = b.copy()     # last box we actually saw
    confident_frame = start_frame
    velocity = np.zeros(4, dtype=float)
    misses = 0
    pending = []                 # predicted boxes while lost, not yet saved
    current_no = start_frame
    try:
        while current_no < end_frame:
            ok, frame = cap.read()
            if not ok:
                break
            current_no += 1
            current, _ = gray_for_tracking(frame)
            predicted = last_box + velocity
            flow = _flow_advance(previous, current, last_box, scale, velocity)
            turn = 0.0
            accepted = None
            confident = False
            if flow is not None:
                fbox, inliers, ratio, turn = flow
                if inliers >= 12 and ratio >= 0.5:
                    accepted, confident = fbox, True
                elif inliers >= 6:
                    accepted = fbox  # weak: template may overrule below
            if not confident:
                widen = min(4.0, 1.0 + 0.8 * misses)
                found = _template_search(current, template, predicted, scale,
                                         widen=widen)
                if (found is None or found[1] < 0.58) and anchor_template is not template:
                    alt = _template_search(current, anchor_template,
                                           predicted, scale, widen=widen)
                    if alt is not None and (found is None or alt[1] > found[1]):
                        found = alt
                if found is not None and found[1] >= 0.58:
                    tbox = found[0]
                    far = np.linalg.norm(center(tbox) - center(predicted)) > max(
                        28.0, (predicted[2] - predicted[0]) * 0.28)
                    if accepted is None and not (far and misses == 0):
                        accepted, confident = tbox, found[1] >= 0.68
                    elif accepted is not None and found[1] >= 0.72 and not far:
                        accepted, confident = tbox, found[1] >= 0.68
                    elif accepted is not None and np.linalg.norm(
                            center(tbox) - center(accepted)) <= max(
                            25.0, (accepted[2] - accepted[0]) * 0.35):
                        # Flow and template agree: average out the jitter.
                        accepted = (accepted + tbox) / 2.0
                        confident = True
            # Reject implausible jumps away from the predicted position.
            if accepted is not None:
                jump = np.linalg.norm(center(accepted) - center(predicted))
                if jump > max(90.0, (b[2] - b[0]) * 0.75) and misses == 0:
                    accepted = None
                elif (accepted[2] <= 0 or accepted[3] <= 0 or
                      accepted[0] >= w or accepted[1] >= h):
                    accepted = None
            if (accepted is not None and confident and
                    current_no - anchor_frame >= 10):
                # Anchor check against the older anchor template pulls
                # slow drift (e.g. background points inside a trunk box
                # expanding as the camera moves) back toward the car.
                # Strict score/distance gates keep a false template peak
                # (or a pre-turn shape) from dragging the box away:
                # during a turn the old shape scores low and is ignored.
                found = _template_search(current, anchor_template, accepted, scale)
                if found is not None and found[1] >= 0.82:
                    tbox = found[0]
                    if np.linalg.norm(center(tbox) - center(accepted)) <= max(
                            35.0, (accepted[2] - accepted[0]) * 0.3):
                        accepted = accepted * 0.65 + tbox * 0.35
            if accepted is None:
                misses += 1
                last_box = predicted
                last_box[[0, 2]] = np.clip(last_box[[0, 2]], -w * 0.2, w * 1.2)
                last_box[[1, 3]] = np.clip(last_box[[1, 3]], -h * 0.2, h * 1.2)
                pending.append((current_no, last_box.copy()))
                # Decay harder while lost: during a turn the old
                # velocity points the wrong way, and extrapolating it
                # runs the search centre away from where the car
                # reappears. Do not give up just because the predicted
                # centre left the frame -- a turning car often swings
                # back in; the miss limit below still bounds the search.
                velocity *= 0.85
                if misses > 60:
                    break  # lost for 2s: stop instead of drifting forever
            else:
                dt = max(1, current_no - confident_frame)
                new_velocity = (accepted - confident_box) / dt
                # Cap how fast velocity itself can change, so one bad
                # jump cannot seed the next LK step with a huge guess.
                dv = max(14.0, (accepted[2] - accepted[0]) * 0.2)
                new_velocity = np.clip(new_velocity, velocity - dv,
                                       velocity + dv)
                # Turning reverses/changes the velocity direction;
                # smoothing with the old direction then seeds LK
                # wrongly, so weight the new direction more then.
                reversing = float(np.dot(velocity[:2] + velocity[2:],
                                         new_velocity[:2] +
                                         new_velocity[2:])) < 0
                # Also trust the new velocity more while accelerating
                # into a turn, or the box lags behind the car.
                accelerating = (np.linalg.norm(new_velocity) >
                                1.25 * np.linalg.norm(velocity) + 1.0)
                w_new = 0.8 if (reversing or accelerating) else 0.55
                velocity = velocity * (1 - w_new) + new_velocity * w_new
                vmax = max(60.0, (accepted[2] - accepted[0]) * 0.8)
                velocity = np.clip(velocity, -vmax, vmax)
                if pending:
                    # Recovered after a gap: interpolate the lost frames
                    # between the last seen box and this one.
                    for fno, _pbox in pending:
                        t = (fno - confident_frame) / dt
                        boxes[str(fno)] = (confident_box +
                                           (accepted - confident_box) * t).tolist()
                    pending = []
                boxes[str(current_no)] = accepted.tolist()
                last_box = accepted
                confident_box = accepted
                confident_frame = current_no
                misses = 0
                # Refresh the recent template often (every 6 frames,
                # sooner while the shape is turning) so it always
                # shows the car's current aspect; only from confident
                # boxes. The anchor refreshes rarely, for drift checks.
                if confident and (current_no - template_frame >= 6 or
                                  turn > 0.012 or template is None):
                    new_template = _make_template(current, accepted, scale)
                    if new_template is not None:
                        template = new_template
                        template_frame = current_no
                if confident and current_no - anchor_frame >= 30:
                    new_anchor = _make_template(current, accepted, scale)
                    if new_anchor is not None:
                        anchor_template = new_anchor
                        anchor_frame = current_no
            previous = current
            if (current_no - start_frame) % 150 == 0:
                print(f"추적 중: {current_no - start_frame}/{end_frame - start_frame} 프레임", flush=True)
    finally:
        cap.release()

    if pending:
        # Never recovered: keep only a short predicted tail (brief
        # occlusion at the segment end), drop the rest so a wrong box is
        # not drawn over whatever happens to be there.
        for fno, pbox in pending[:10]:
            boxes[str(fno)] = pbox.tolist()
        if len(pending) > 10:
            print(f"추적 대상을 놓쳐 {confident_frame}프레임 이후 구간은 "
                  f"짧게만 이어 붙였습니다. 필요하면 그 지점부터 다시 "
                  f"드래그해 주세요.", flush=True)
    last_saved = max(int(k) for k in boxes)
    data = load_tracks(tracks_json)
    data.setdefault("tracks", []).append({
        "start": start_frame, "end": last_saved,
        "boxes": boxes,
        "kind": kind,
        "note": "manual optical-flow track"
    })
    save_tracks(tracks_json, data)
    print(f"추적 완료: {len(boxes)} 프레임", flush=True)


def render_video(video, output, tracks_json):
    video, output = Path(video), Path(output)
    output = _unique_render_output(video, output)
    try:
        _render_video_once(video, output, tracks_json, audio_copy=True)
    except RuntimeError as exc:
        msg = str(exc).lower()
        if not any(k in msg for k in (
                "codec", "audio", "could not find tag",
                "not currently supported in container", "invalid argument",
                "error initializing output stream")):
            raise
        print("오디오 복사 실패, AAC로 다시 인코딩합니다.", flush=True)
        try:
            output.unlink(missing_ok=True)
        except OSError:
            pass
        _render_video_once(video, output, tracks_json, audio_copy=False)
    print(f"저장 완료: {output}", flush=True)


def _unique_render_output(video, output):
    # 원본과 같거나 이미 있는 파일이면 덮어쓰지 않고 _mosaic 접미사/번호를 붙인다.
    def _same(a, b):
        try:
            return a.resolve() == b.resolve()
        except OSError:
            return str(a).lower() == str(b).lower()
    if output.exists() or _same(output, video):
        stem = output.stem
        if not re.search(r"_mosaic(_\d+)?$", stem):
            stem = stem + "_mosaic"
        n = 1
        while True:
            name = stem + ".mp4" if n == 1 else f"{stem}_{n}.mp4"
            cand = output.with_name(name)
            if not cand.exists() and not _same(cand, video):
                output = cand
                break
            n += 1
    return output


def _render_video_once(video, output, tracks_json, audio_copy=True):
    data = load_tracks(tracks_json)
    if not data.get("tracks"):
        raise RuntimeError("추가된 수동 보정 구간이 없습니다.")
    cap = cv2.VideoCapture(str(video))
    if not cap.isOpened():
        raise RuntimeError("영상을 열 수 없습니다.")
    fps = float(cap.get(cv2.CAP_PROP_FPS) or 0)
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    if fps <= 0 or w <= 0 or h <= 0:
        cap.release()
        raise RuntimeError("영상 정보 확인에 실패했습니다.")
    # yuv420p requires even width and height.
    ow = max(2, w // 2 * 2)
    oh = max(2, h // 2 * 2)
    ffmpeg = ROOT / "ffmpeg.exe"
    ffmpeg_str = str(ffmpeg) if ffmpeg.exists() else "ffmpeg"
    encoder, enc_opts = _pick_encoder(ffmpeg_str)
    cmd = [ffmpeg_str, "-hide_banner", "-loglevel", "error", "-f", "rawvideo",
           "-pix_fmt", "bgr24", "-s", f"{ow}x{oh}", "-r", str(fps), "-i", "pipe:0",
           "-i", str(video), "-map", "0:v:0", "-map", "1:a?", "-c:v", encoder,
           *enc_opts, "-pix_fmt", "yuv420p"]
    cmd += ["-c:a", "copy"] if audio_copy else ["-c:a", "aac", "-b:a", "160k"]
    cmd += ["-movflags", "+faststart", "-y", str(output)]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE)
    err_buf = deque(maxlen=60)
    err_thread = threading.Thread(target=_drain_stderr, args=(proc.stderr, err_buf), daemon=True)
    err_thread.start()
    frame_no = 0
    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            typed = typed_boxes_for_frame(data, frame_no)
            for kind, b in typed:
                if kind == "arrow":
                    continue
                x1, y1, x2, y2 = b
                bw, bh = x2 - x1, y2 - y1
                # Slightly expand the selected box to cover plate edges.
                px, py = bw * 0.12, bh * 0.18
                x1 = max(0, int(x1 - px)); y1 = max(0, int(y1 - py))
                x2 = min(w, int(x2 + px)); y2 = min(h, int(y2 + py))
                if x2 <= x1 or y2 <= y1:
                    continue
                crop = frame[y1:y2, x1:x2]
                small_w = max(1, (x2 - x1) // 14)
                small_h = max(1, (y2 - y1) // 14)
                small = cv2.resize(crop, (small_w, small_h), interpolation=cv2.INTER_AREA)
                frame[y1:y2, x1:x2] = cv2.resize(small, (x2 - x1, y2 - y1),
                                                  interpolation=cv2.INTER_NEAREST)
            # Arrows go on top, after mosaic, so they stay crisp.
            for kind, b in typed:
                if kind == "arrow":
                    draw_arrow(frame, b)
            if (ow, oh) != (w, h):
                frame = cv2.resize(frame, (ow, oh), interpolation=cv2.INTER_AREA)
            if not frame.flags["C_CONTIGUOUS"]:
                frame = np.ascontiguousarray(frame)
            try:
                proc.stdin.write(memoryview(frame))
            except (BrokenPipeError, OSError):
                err_thread.join(timeout=2)
                err = "".join(err_buf)[-1500:]
                raise RuntimeError(f"FFmpeg 인코딩 실패 ({encoder}): {err}")
            frame_no += 1
            if frame_no % 60 == 0:
                pct = f" {100.0 * frame_no / total:.0f}%" if total else ""
                print(f"저장 중:{pct} ({frame_no}프레임)", flush=True)
        proc.stdin.close()
        code = proc.wait()
        err_thread.join(timeout=2)
        if code != 0:
            err = "".join(err_buf)[-2000:]
            raise RuntimeError(f"FFmpeg 인코딩 실패 ({encoder}): {err}")
    finally:
        cap.release()
        if proc.poll() is None:
            proc.kill()


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("probe"); p.add_argument("video")
    p = sub.add_parser("frame"); p.add_argument("video"); p.add_argument("frame", type=int); p.add_argument("output"); p.add_argument("--tracks")
    p = sub.add_parser("track"); p.add_argument("video"); p.add_argument("start", type=int); p.add_argument("end", type=int); p.add_argument("box", nargs=4, type=float); p.add_argument("tracks"); p.add_argument("--kind", choices=["mosaic", "arrow"], default="mosaic")
    p = sub.add_parser("render"); p.add_argument("video"); p.add_argument("output"); p.add_argument("tracks")
    args = parser.parse_args()
    try:
        if args.command == "probe":
            print(json.dumps(probe(args.video), ensure_ascii=False))
        elif args.command == "frame":
            extract_frame(args.video, args.frame, args.output, args.tracks)
        elif args.command == "track":
            track_region(args.video, args.start, args.end, args.box, args.tracks, kind=args.kind)
        elif args.command == "render":
            render_video(args.video, args.output, args.tracks)
    except Exception as exc:
        print(f"오류: {exc}", file=sys.stderr)
        raise SystemExit(2)


if __name__ == "__main__":
    main()
