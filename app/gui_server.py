# -*- coding: utf-8 -*-
# 풀모자 FullMoza - 번호판 자동 모자이크 (plate-mosaic) v1.0
# Copyright (C) 2026 wonmoxxx-star
# AGPL-3.0으로 배포됩니다. / Distributed under AGPL-3.0.
"""plate-mosaic-pro local GUI server.

Serves a beginner-friendly Korean web UI on 127.0.0.1 only and drives
plate_engine.py / manual_backend.py as subprocesses. Videos never leave
this computer. Standard library only.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app"
PYTHON = ROOT / "runtime" / "python.exe"
if not PYTHON.exists():
    PYTHON = Path(sys.executable)
ENGINE = ROOT / "plate_engine.py"
BACKEND = ROOT / "manual_backend.py"
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".m4v", ".wmv"}
UPLOAD_DIR = Path(tempfile.gettempdir()) / "plate-pro-uploads"
# Drag-and-drop upload cap: generous enough for normal dashcam videos,
# but stops a stray huge file from filling the disk.
MAX_UPLOAD_BYTES = 8 * 1024 * 1024 * 1024  # 8GB
SUPPORT_URLS = {
    "kakao": "https://qr.kakaopay.com/FQg5G04hr",
    "kofi": "https://ko-fi.com/wonmoxxx",
}


def _resolve_log_dir():
    preferred = ROOT / "logs"
    try:
        preferred.mkdir(parents=True, exist_ok=True)
        probe = preferred / f".write_test_{os.getpid()}"
        probe.write_text("", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return preferred
    except OSError:
        base = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir())
        fallback = base / "PlateMosaicPro" / "logs"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


LOG_DIR = _resolve_log_dir()
LOG_FILE = LOG_DIR / "실행기록.txt"


def _cleanup_stale_uploads(max_age_sec=86400):
    """Remove leftover drag-and-drop temp videos older than 24 hours."""
    try:
        if not UPLOAD_DIR.is_dir():
            return
        now = time.time()
        for p in UPLOAD_DIR.iterdir():
            try:
                if p.is_file() and (now - p.stat().st_mtime) > max_age_sec:
                    p.unlink(missing_ok=True)
            except OSError:
                continue
    except OSError:
        pass


def log(msg):
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except Exception:
        pass



def friendly_error(text):
    """기술 에러 문구를 초보자용 쉬운 안내(한국어+영어)로 바꾼다."""
    t = (text or "").lower()
    if any(k in t for k in ("dll load failed", "지정된 모듈을 찾을 수 없", "modulenotfounderror", "importerror", "no module named")):
        return ("필요한 구성 요소가 없어 실행하지 못했습니다. 압축을 완전히 풀었는지 확인하고, "
                "그래도 안 되면 다시 다운로드해 주세요. / A required component is missing. "
                "Make sure the ZIP was fully extracted, or download it again.")
    if any(k in t for k in ("no space", "not enough space", "디스크 공간", "공간이 부족", "errno 28")):
        return ("저장 공간이 부족합니다. 디스크 공간을 비운 뒤 다시 시도해 주세요. / "
                "Not enough disk space. Please free up space and try again.")
    if any(k in t for k in ("no such file", "filenotfounderror", "파일을 찾을 수 없", "cannot find the file", "permission denied", "액세스가 거부")):
        return ("파일을 찾지 못했거나 열 수 없습니다. 영상이 원래 위치에 있는지, 폴더에 쓸 수 있는지 확인해 주세요. / "
                "A file could not be found or opened. Check the video location and folder permissions.")
    if any(k in t for k in ("invalid data", "unsupported codec", "unknown encoder", "could not open", "영상을 열 수 없", "지원하지 않는")):
        return ("지원하지 않는 영상 형식일 수 있습니다. MP4, MOV, MKV, AVI, M4V, WMV 영상으로 다시 시도해 주세요. / "
                "This video format may not be supported. Please try MP4, MOV, MKV, AVI, M4V, or WMV.")
    return ("알 수 없는 오류가 발생했습니다. 프로그램 폴더의 logs 폴더에 있는 로그 파일을 첨부해 "
            "wonmoxxxstudio@gmail.com 으로 문의해 주세요. / An unknown error occurred. "
            "Please email wonmoxxxstudio@gmail.com with the log file from the logs folder.")

class Job:
    """One background subprocess job (auto batch / manual track / render)."""

    def __init__(self, kind):
        self.id = uuid.uuid4().hex
        self.kind = kind
        self.status = "running"        # running | done | error | cancelled
        self.progress = 0.0            # 0..1
        self.message = ""
        self.lines = []
        self.results = []
        self.skipped = []
        self.failed = []
        self.proc = None
        self.cancelled = False
        self.error_text = ""
        self.lock = threading.Lock()

    def add_line(self, line):
        with self.lock:
            self.lines.append(line)
            if len(self.lines) > 300:
                self.lines = self.lines[-300:]
        log(line)

    def snapshot(self):
        with self.lock:
            return {
                "id": self.id,
                "kind": self.kind,
                "status": self.status,
                "progress": round(self.progress, 4),
                "message": self.message,
                "lines": list(self.lines[-40:]),
                "results": list(self.results),
                "skipped": list(self.skipped),
                "failed": list(self.failed),
            }

    def cancel(self):
        with self.lock:
            self.cancelled = True
            proc = self.proc
        if proc and proc.poll() is None:
            try:
                if os.name == "nt":
                    subprocess.run(
                        ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                        capture_output=True, timeout=10,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                else:
                    proc.kill()
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                if proc.stdout:
                    proc.stdout.close()
            except Exception:
                pass


JOBS = {}
CURRENT = {"job": None}
_JOB_START_LOCK = threading.Lock()

# --- 종료 관리 -------------------------------------------------------------
# 전용 창(Edge 앱 모드)을 X로 닫으면 런처(plate-app.py)가 창 프로세스 종료를
# 감지해 서버를 끈다. 안전망으로 화면 heartbeat가 끊겨도 서버가 스스로 종료한다.
SHUTDOWN_EVENT = threading.Event()
_HEARTBEAT = {"last": None, "started": time.time(), "pagehide": None}
_HEARTBEAT_TIMEOUT = 10.0      # 화면 신호가 이만큼 끊기면 종료 (작업 중 제외)
_HEARTBEAT_START_GRACE = 180.0  # 창이 아예 안 열렸을 때의 최대 대기
_PAGEHIDE_GRACE = 4.0          # 창 닫힘 신호 후 새로고침 복귀를 기다리는 시간


def touch_heartbeat():
    _HEARTBEAT["last"] = time.time()
    _HEARTBEAT["pagehide"] = None  # 새로고침 등으로 화면이 돌아왔다


def touch_pagehide():
    """창이 닫히거나 새로고침될 때 화면이 보내는 신호."""
    if _HEARTBEAT["pagehide"] is None:
        _HEARTBEAT["pagehide"] = time.time()


def heartbeat_age():
    """마지막 화면 heartbeat로부터 지난 초. 아직 없으면 None."""
    last = _HEARTBEAT["last"]
    if last is None:
        return None
    return time.time() - last


def request_shutdown(server, reason=""):
    """서버 종료를 요청한다. 진행 중 작업은 취소한다."""
    if SHUTDOWN_EVENT.is_set():
        return
    SHUTDOWN_EVENT.set()
    log(f"서버 종료 요청: {reason or '사용자 종료'}")
    cur = CURRENT.get("job")
    if cur and cur.status == "running":
        try:
            cur.cancel()
        except Exception:
            pass
    threading.Thread(target=server.shutdown, daemon=True).start()


def _heartbeat_watchdog(server):
    while not SHUTDOWN_EVENT.wait(1.0):
        now = time.time()
        last = _HEARTBEAT["last"]
        pagehide = _HEARTBEAT["pagehide"]
        # X로 창을 닫으면 pagehide 신호가 온다. 새로고침이면 곧
        # heartbeat가 다시 와서 취소되므로, 잠깐 기다린 뒤에도
        # 신호가 없으면 작업 중이어도 취소하고 종료한다.
        # (예전에는 작업 중이면 종료를 미뤄 프로세스와 단일 실행
        #  mutex가 오래 남아 재실행이 막혔다.)
        if pagehide is not None and now - pagehide > _PAGEHIDE_GRACE \
                and (last is None or last <= pagehide):
            request_shutdown(server, "창 닫힘(pagehide)으로 자동 종료")
            return
        if last is None:
            if now - _HEARTBEAT["started"] > _HEARTBEAT_START_GRACE \
                    and not _is_running_job():
                request_shutdown(server, "화면이 열리지 않아 자동 종료")
                return
            continue
        if now - last > _HEARTBEAT_TIMEOUT and not _is_running_job():
            request_shutdown(server, "화면 신호 끊김(창 닫힘)으로 자동 종료")
            return


# --- 사용자 설정 (자동 종료 옵션 등) ---------------------------------------
def _settings_path():
    base = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir())
    return base / "PlateMosaicPro" / "settings.json"


def _read_settings_raw():
    try:
        data = json.loads(_settings_path().read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def load_settings():
    data = _read_settings_raw()
    out_dir = str(data.get("output_dir") or "").strip()
    # 기억해 둔 결과 폴더가 삭제됐으면 비워서 기본 규칙으로 폴백한다.
    if out_dir and not Path(out_dir).is_dir():
        out_dir = ""
    return {"auto_exit": bool(data.get("auto_exit", False)),
            "output_dir": out_dir}


def save_settings(data):
    settings = _read_settings_raw()
    if "auto_exit" in data:
        settings["auto_exit"] = bool(data.get("auto_exit"))
    if "output_dir" in data:
        settings["output_dir"] = str(data.get("output_dir") or "").strip()
    # 알 수 없는 키는 버리고 알려진 설정만 남긴다.
    settings = {"auto_exit": bool(settings.get("auto_exit", False)),
                "output_dir": str(settings.get("output_dir") or "")}
    try:
        path = _settings_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(settings, ensure_ascii=False), encoding="utf-8")
    except Exception as exc:
        log(f"설정 저장 실패: {exc!r}")
    return load_settings()
MANUAL_LOCK = threading.Lock()
MANUAL = {
    "video": None,
    "info": None,
    "tracks": str(Path(tempfile.gettempdir()) / f"plate_pro_manual_{uuid.uuid4().hex}.json"),
    "cache": {"tracks": []},
    "cache_mtime": None,
}
Path(MANUAL["tracks"]).write_text('{"tracks":[]}', encoding="utf-8")


def _get_manual_tracks_data():
    """Return cached manual tracks JSON, re-reading only when file mtime changes."""
    path = Path(MANUAL["tracks"])
    with MANUAL_LOCK:
        try:
            mtime = path.stat().st_mtime_ns
        except OSError:
            return MANUAL["cache"]
        if MANUAL["cache_mtime"] != mtime:
            try:
                data = json.loads(path.read_text(encoding="utf-8-sig"))
                if not isinstance(data, dict) or not isinstance(data.get("tracks"), list):
                    data = {"tracks": []}
            except Exception:
                data = {"tracks": []}
            MANUAL["cache"] = data
            MANUAL["cache_mtime"] = mtime
        return MANUAL["cache"]


def _write_manual_tracks_data(data):
    path = Path(MANUAL["tracks"])
    tmp = path.with_suffix(path.suffix + ".tmp")
    with MANUAL_LOCK:
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
        MANUAL["cache"] = data
        try:
            MANUAL["cache_mtime"] = path.stat().st_mtime_ns
        except OSError:
            MANUAL["cache_mtime"] = None


def _is_running_job(kinds=None):
    cur = CURRENT["job"]
    if not cur or cur.status != "running":
        return False
    if kinds is not None and cur.kind not in kinds:
        return False
    return True


def _unique_output_stems(files):
    """Assign collision-free output stems even when files come from different folders."""
    stems = []
    seen = {}
    for f in files:
        base = Path(f).stem
        key = base.lower()
        if key not in seen:
            seen[key] = 1
            stems.append(base)
        else:
            n = seen[key] + 1
            while f"{base}_{n}".lower() in seen:
                n += 1
            seen[key] = n
            unique = f"{base}_{n}"
            seen[unique.lower()] = 1
            stems.append(unique)
    return stems


def run_proc(job, args, on_line=None):
    """Run a subprocess, streaming lines to the job. Returns exit code."""
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    proc = subprocess.Popen(
        [str(PYTHON)] + [str(a) for a in args],
        cwd=str(ROOT), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    with job.lock:
        job.proc = proc
    in_tb = False
    try:
        for line in proc.stdout:
            line = line.rstrip("\r\n")
            if not line:
                continue
            if line.startswith("Traceback (most recent call last)"):
                in_tb = True
            if in_tb:
                # 기술 로그는 화면에 띄우지 않고 로그 파일에만 남긴다
                job.error_text += line + "\n"
                log(line)
                if line and not line[0].isspace() and "Error" in line or "Exception" in line:
                    in_tb = False
                continue
            if any(k in line.lower() for k in ("error", "failed", "오류", "실패")):
                job.error_text += line + "\n"
            if on_line and on_line(line):
                continue
            job.add_line(line)
    except (ValueError, OSError):
        pass
    return proc.wait()


def auto_worker(job, files, outdir, mode, keep_res, record_log=False):
    manifest_path = None
    try:
        Path(outdir).mkdir(parents=True, exist_ok=True)
        total = len(files)
        stems = _unique_output_stems(files)
        items = [{"input": f, "output_stem": s} for f, s in zip(files, stems)]

        manifest_fd, manifest_str = tempfile.mkstemp(prefix="plate_batch_", suffix=".json")
        os.close(manifest_fd)
        manifest_path = Path(manifest_str)
        manifest_path.write_text(
            json.dumps({
                "outdir": outdir,
                "mode": mode,
                "keep_res": bool(keep_res),
                "record_log": bool(record_log),
                "items": items,
            }, ensure_ascii=False),
            encoding="utf-8",
        )

        job.message = "탐지 모델을 준비하는 중입니다... / Preparing the detection model..."
        names = [Path(f).name for f in files]

        def on_line(line):
            if line.startswith("@@PROGRESS "):
                try:
                    ev = json.loads(line[11:])
                    idx = int(ev.get("index", 0))
                    stage_name = ev.get("stage", "")
                    pct = max(0, min(100, int(ev.get("pct", 0))))
                    if stage_name == "detect":
                        frac = 0.7 * pct / 100.0
                        stage_kr = "번호판을 찾는 중 / Finding plates"
                    else:
                        frac = 0.7 + 0.3 * pct / 100.0
                        stage_kr = "모자이크 영상을 저장하는 중 / Saving mosaic video"
                    job.progress = (idx + frac) / total
                    name = names[idx] if 0 <= idx < len(names) else ""
                    job.message = f"[{idx + 1}/{total}] {name} — {stage_kr}... {int(job.progress * 100)}%"
                except Exception:
                    pass
                return True
            if line.startswith("@@ITEM "):
                try:
                    ev = json.loads(line[7:])
                    idx = int(ev.get("index", 0))
                    st = ev.get("status", "")
                    out_p = ev.get("output") or ""
                    name = names[idx] if 0 <= idx < len(names) else ""
                    if st == "done" and out_p:
                        job.results.append(out_p)
                        job.add_line(f"완료 / Done: {out_p}")
                    elif st == "skipped" and out_p:
                        job.skipped.append(out_p)
                        job.add_line(f"건너뜀(기존 파일 있음) / Skipped (file exists): {out_p}")
                    else:
                        job.failed.append(name or out_p)
                        job.add_line(f"실패 / Failed: {name} ({ev.get('message', '')})")
                    job.progress = min(1.0, (idx + 1) / total)
                except Exception:
                    pass
                return True
            m = re.search(r"탐지\s+(\d+)%", line)
            if m:
                job.progress = max(job.progress, 0.7 * int(m.group(1)) / 100.0 / total)
            else:
                m = re.search(r"저장\s+(\d+)%", line)
                if m:
                    job.progress = max(job.progress, (0.7 + 0.3 * int(m.group(1)) / 100.0) / total)
            return False

        code = run_proc(job, [ENGINE, "--batch-manifest", str(manifest_path)], on_line)
        if job.cancelled:
            job.status = "cancelled"
            job.message = "작업을 취소했습니다. 이미 끝난 영상은 결과 폴더에 있습니다. / Cancelled. Finished videos are in the output folder."
            return
        if code != 0 and not job.results and not job.skipped:
            job.status = "error"
            job.message = friendly_error(job.error_text)
            return

        job.status = "done"
        job.progress = 1.0
        parts = []
        if job.results:
            parts.append(f"완료 {len(job.results)}개 / {len(job.results)} done")
        if job.skipped:
            parts.append(f"건너뜀 {len(job.skipped)}개 / {len(job.skipped)} skipped")
        if job.failed:
            parts.append(f"실패 {len(job.failed)}개 / {len(job.failed)} failed")
        summary = ", ".join(parts) if parts else "처리된 영상 없음 / No videos processed"
        job.message = f"완료! ({summary}) 결과를 확인하고, 놓친 번호판이 있으면 [2. 수동 보정]으로 가세요. / Done! Check the results, and use [2. Manual Fix] for any missed plates."
    except Exception as exc:
        job.status = "error"
        job.message = friendly_error(f"{exc} {job.error_text}")
        log(f"auto_worker 오류: {exc!r}")
    finally:
        if manifest_path is not None:
            manifest_path.unlink(missing_ok=True)


def manual_track_worker(job, video, start, end, box, kind="mosaic"):
    kind = "arrow" if kind == "arrow" else "mosaic"
    what_ko = "차량" if kind == "arrow" else "번호판"
    what_en = "vehicle" if kind == "arrow" else "plate"
    try:
        job.message = f"{what_ko} 움직임을 따라가는 중입니다. 잠시 기다려 주세요... / Tracking the {what_en}. Please wait..."

        def on_line(line):
            m = re.search(r"추적 중:\s*(\d+)/(\d+)", line)
            if m and int(m.group(2)) > 0:
                job.progress = int(m.group(1)) / int(m.group(2))
                job.message = f"{what_ko} 움직임을 따라가는 중 / Tracking the {what_en}... {int(job.progress * 100)}%"
            return False

        code = run_proc(
            job,
            [BACKEND, "track", video, start, end, box[0], box[1], box[2], box[3], MANUAL["tracks"], "--kind", kind],
            on_line,
        )
        if job.cancelled:
            job.status = "cancelled"
            job.message = "취소했습니다. / Cancelled."
            return
        if code == 0:
            job.status = "done"
            job.progress = 1.0
            job.message = ("화살표 구간을 추가했습니다. / Arrow range added."
                           if kind == "arrow" else
                           "구간을 추가했습니다. 다른 놓친 번호판도 같은 방법으로 추가할 수 있습니다. / Range added. You can add other missed plates the same way.")
        else:
            job.status = "error"
            job.message = friendly_error(job.error_text) if job.error_text else f"{what_ko}을(를) 따라가는 데 실패했습니다. 구간을 짧게 나눠 다시 시도해 보세요. / Tracking failed. Try a shorter range."
    except Exception as exc:
        job.status = "error"
        job.message = friendly_error(f"{exc} {job.error_text}")


def _safe_manual_out(video, out):
    """수동 보정 저장 경로를 안전하게 만든다.

    원본과 같은 경로이거나 이미 있는 파일이면 덮어쓰지 않고
    이름 뒤에 _mosaic(필요하면 _mosaic_2, _mosaic_3)를 붙인다.
    """
    src = Path(video)
    if not out:
        out = str(src.with_name(src.stem + "_mosaic.mp4"))
    cand = Path(out)
    if cand.suffix.lower() != ".mp4":
        cand = cand.with_suffix(".mp4")
    def _same(a, b):
        try:
            return a.resolve() == b.resolve()
        except OSError:
            return str(a).lower() == str(b).lower()
    if not cand.exists() and not _same(cand, src):
        return str(cand)
    stem = cand.stem
    if not re.search(r"_mosaic(_\d+)?$", stem):
        stem = stem + "_mosaic"
    n = 1
    while True:
        name = stem + ".mp4" if n == 1 else f"{stem}_{n}.mp4"
        c = cand.with_name(name)
        if not c.exists() and not _same(c, src):
            return str(c)
        n += 1


def manual_render_worker(job, video, out):
    try:
        job.message = "보정 영상을 저장하는 중입니다... / Saving the corrected video..."

        def on_line(line):
            nonlocal out
            if line.startswith("저장 완료: "):
                out = line[len("저장 완료: "):].strip() or out
            m = re.search(r"저장 중:\s*(\d+)%", line)
            if m:
                job.progress = int(m.group(1)) / 100.0
                job.message = f"보정 영상을 저장하는 중 / Saving the corrected video... {m.group(1)}%"
            return False

        code = run_proc(job, [BACKEND, "render", video, out, MANUAL["tracks"]], on_line)
        if job.cancelled:
            job.status = "cancelled"
            job.message = "취소했습니다. / Cancelled."
            return
        if code == 0 and Path(out).exists():
            job.status = "done"
            job.progress = 1.0
            job.results = [out]
            job.message = f"저장 완료 / Saved: {out}"
        else:
            job.status = "error"
            job.message = friendly_error(job.error_text) if job.error_text else "보정 영상을 저장하지 못했습니다. 저장 폴더에 쓸 수 있는지 확인해 주세요. / Could not save. Please check the folder is writable."
    except Exception as exc:
        job.status = "error"
        job.message = friendly_error(f"{exc} {job.error_text}")


def start_job(kind, worker, *args):
    with _JOB_START_LOCK:
        if _is_running_job():
            return None
        job = Job(kind)
        JOBS[job.id] = job
        CURRENT["job"] = job
    threading.Thread(target=worker, args=(job, *args), daemon=True).start()
    return job


def backend_sync(args):
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    r = subprocess.run(
        [str(PYTHON), str(BACKEND)] + [str(a) for a in args],
        cwd=str(ROOT), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=120,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if r.returncode != 0:
        raise RuntimeError((r.stdout + r.stderr).strip() or "백엔드 실행 실패 / Backend failed")
    return r.stdout


# ---------------------------------------------------------------------------
# Windows native file/folder picker using standard WinForms (no dynamic C#
# Add-Type compilation and no -EncodedCommand, avoiding Defender/ASR false
# positives and running much faster).
# ---------------------------------------------------------------------------

_PICKER_PS = r"""$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}
$kind = $env:PLATE_PICK_KIND
$init = $env:PLATE_PICK_INIT
$title = $env:PLATE_PICK_TITLE
$defName = $env:PLATE_PICK_NAME

Add-Type -AssemblyName System.Windows.Forms
[System.Windows.Forms.Application]::EnableVisualStyles()

$owner = New-Object System.Windows.Forms.Form
$owner.TopMost = $true
$owner.ShowInTaskbar = $false
$owner.FormBorderStyle = 'None'
$owner.Width = 1; $owner.Height = 1
$owner.StartPosition = 'CenterScreen'
$owner.Opacity = 0
$owner.Show()
$owner.Activate()

function Out-Json($obj) {
  [Console]::Out.WriteLine(($obj | ConvertTo-Json -Compress -Depth 4))
}

try {
  $filter = '영상 파일|*.mp4;*.mov;*.mkv;*.avi;*.m4v;*.wmv|모든 파일|*.*'
  if ($kind -eq 'folder') {
    $d = New-Object System.Windows.Forms.FolderBrowserDialog
    $d.Description = $title
    $d.ShowNewFolderButton = $true
    if ($init -and (Test-Path -LiteralPath $init)) { $d.SelectedPath = $init }
    if ($d.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) {
      Out-Json @{ paths = @($d.SelectedPath) }
    } else {
      Out-Json @{ cancelled = $true }
    }
    $d.Dispose()
  } elseif ($kind -eq 'save') {
    $d = New-Object System.Windows.Forms.SaveFileDialog
    $d.AutoUpgradeEnabled = $true
    $d.Title = $title
    $d.Filter = $filter
    $d.DefaultExt = 'mp4'
    $d.OverwritePrompt = $false
    if ($init -and (Test-Path -LiteralPath $init)) { $d.InitialDirectory = $init }
    if ($defName) { $d.FileName = $defName }
    if ($d.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) {
      Out-Json @{ paths = @($d.FileName) }
    } else {
      Out-Json @{ cancelled = $true }
    }
    $d.Dispose()
  } else {
    $d = New-Object System.Windows.Forms.OpenFileDialog
    $d.AutoUpgradeEnabled = $true
    $d.Title = $title
    $d.Filter = $filter
    $d.Multiselect = ($kind -eq 'videos')
    if ($init -and (Test-Path -LiteralPath $init)) { $d.InitialDirectory = $init }
    if ($d.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) {
      Out-Json @{ paths = @($d.FileNames) }
    } else {
      Out-Json @{ cancelled = $true }
    }
    $d.Dispose()
  }
} catch {
  Out-Json @{ error = $_.Exception.Message }
  exit 3
} finally {
  $owner.Close()
  $owner.Dispose()
}
"""


def _powershell_exe():
    if os.name == "nt":
        sys_root = os.environ.get("SystemRoot", r"C:\Windows")
        candidate = Path(sys_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        if candidate.is_file():
            return str(candidate)
    return "powershell.exe"


def native_pick(kind, init_dir="", title="", default_name=""):
    """Show the Windows Explorer-style picker. Returns a result dict:
    {"paths": [...]} | {"cancelled": True} | {"fallback": True, "error": ...}
    """
    if os.name != "nt":
        return {"fallback": True, "error": "Windows가 아니어서 탐색기 창을 띄울 수 없습니다."}
    if kind not in ("videos", "video", "folder", "save"):
        return {"fallback": True, "error": f"알 수 없는 선택 종류: {kind}"}
    env = dict(
        os.environ,
        PLATE_PICK_KIND=kind,
        PLATE_PICK_INIT=init_dir or "",
        PLATE_PICK_TITLE=title or "",
        PLATE_PICK_NAME=default_name or "",
    )
    script_path = None
    try:
        fd, script_str = tempfile.mkstemp(prefix="plate_pick_", suffix=".ps1")
        os.close(fd)
        script_path = Path(script_str)
        # UTF-8 with BOM so Windows PowerShell 5.1 reads Korean filter/text properly
        script_path.write_bytes(b"\xef\xbb\xbf" + _PICKER_PS.encode("utf-8"))
        r = subprocess.run(
            [_powershell_exe(), "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass",
             "-File", str(script_path)],
            env=env, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=900,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as exc:
        log(f"탐색기 선택 창 실행 실패: {exc!r}")
        return {"fallback": True, "error": str(exc)}
    finally:
        if script_path is not None:
            script_path.unlink(missing_ok=True)
    lines = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]
    for line in reversed(lines):
        try:
            data = json.loads(line)
        except Exception:
            continue
        if data.get("cancelled"):
            return {"cancelled": True}
        if data.get("paths"):
            return {"paths": [str(p) for p in data["paths"]]}
        if data.get("error"):
            log(f"탐색기 선택 창 오류: {data['error']}")
            return {"fallback": True, "error": str(data["error"])}
    err = (r.stderr or "").strip()[-500:]
    log(f"탐색기 선택 창 응답 없음 (코드 {r.returncode}): {err}")
    return {"fallback": True, "error": err or "탐색기 창을 띄우지 못했습니다."}


def browse(path):
    p = Path(path).expanduser() if path else Path.home()
    if not p.is_dir():
        p = Path.home()
    dirs, videos = [], []
    try:
        for child in sorted(p.iterdir(), key=lambda c: c.name.lower()):
            try:
                if child.is_dir() and not child.name.startswith("."):
                    dirs.append({"name": child.name, "path": str(child)})
                elif child.is_file() and child.suffix.lower() in VIDEO_EXTS:
                    videos.append({"name": child.name, "path": str(child),
                                   "size": child.stat().st_size})
            except OSError:
                continue
    except OSError as exc:
        raise RuntimeError(f"폴더를 열 수 없습니다 / Could not open the folder: {exc}")
    drives = []
    if os.name == "nt":
        import string
        drives = [f"{d}:\\" for d in string.ascii_uppercase
                  if Path(f"{d}:\\").exists()]
    return {
        "path": str(p),
        "parent": str(p.parent) if p.parent != p else None,
        "dirs": dirs,
        "videos": videos,
        "drives": drives,
        "home": str(Path.home()),
    }


def _parse_multipart_filename(header_bytes):
    """Extract filename from Content-Disposition header (supports filename* RFC5987)."""
    text = header_bytes.decode("utf-8", "replace")
    m_star = re.search(r"filename\*\s*=\s*([^;\r\n]+)", text, re.I)
    if m_star:
        val = m_star.group(1).strip().strip('"')
        parts = val.split("'", 2)
        if len(parts) == 3:
            return Path(urllib.parse.unquote(parts[2])).name
    m = re.search(r'filename\s*=\s*"([^"]+)"', text, re.I)
    if m:
        return Path(m.group(1)).name
    m_plain = re.search(r'filename\s*=\s*([^;\r\n]+)', text, re.I)
    if m_plain:
        return Path(m_plain.group(1).strip().strip('"')).name
    return ""


def _is_local_host(host_value):
    if not host_value:
        return True
    host = host_value.split(":", 1)[0].strip("[]").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def _is_allowed_origin(origin_value):
    if not origin_value:
        return True
    try:
        parsed = urllib.parse.urlparse(origin_value)
        return (parsed.hostname or "").lower() in ("127.0.0.1", "localhost", "::1")
    except Exception:
        return False


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _check_local_request(self):
        if not _is_local_host(self.headers.get("Host", "")):
            self.send_json({"error": "허용되지 않은 Host 요청입니다."}, 403)
            return False
        if not _is_allowed_origin(self.headers.get("Origin", "")):
            self.send_json({"error": "외부 사이트에서의 요청은 차단됩니다."}, 403)
            return False
        return True

    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw.decode("utf-8") or "{}")

    def do_GET(self):
        if not self._check_local_request():
            return
        url = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(url.query)
        try:
            if url.path in ("/", "/index.html"):
                body = (APP / "gui.html").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif url.path == "/kakaopay-qr.png":
                body = (APP / "kakaopay-qr.png").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif url.path == "/api/defaults":
                home = Path.home()
                self.send_json({
                    "home": str(home),
                    "desktop": str(home / "Desktop"),
                    "videos": str(home / "Videos"),
                    "documents": str(home / "Documents"),
                    "upload_dir": str(UPLOAD_DIR),
                    "log_file": str(LOG_FILE),
                })
            elif url.path == "/api/settings":
                self.send_json(load_settings())
            elif url.path == "/api/browse":
                self.send_json(browse((qs.get("path") or [""])[0]))
            elif url.path == "/api/job":
                job = JOBS.get((qs.get("id") or [""])[0])
                if not job:
                    self.send_json({"error": "작업을 찾을 수 없습니다."}, 404)
                else:
                    self.send_json(job.snapshot())
            elif url.path == "/api/manual/tracks":
                data = _get_manual_tracks_data()
                fps = (MANUAL["info"] or {}).get("fps", 30)
                include_full = (qs.get("full") or ["0"])[0] == "1"
                tracks = []
                for t in data.get("tracks", []):
                    item = {
                        "start": t["start"],
                        "end": t["end"],
                        "start_sec": t["start"] / fps,
                        "end_sec": t["end"] / fps,
                        "kind": "arrow" if t.get("kind") == "arrow" else "mosaic",
                    }
                    if include_full:
                        item["boxes"] = t.get("boxes", {})
                    tracks.append(item)
                self.send_json({"tracks": tracks, "video": MANUAL["video"],
                                "info": MANUAL["info"]})
            elif url.path == "/api/manual/boxes":
                try:
                    frame_no = int((qs.get("frame") or ["0"])[0])
                except ValueError:
                    frame_no = 0
                data = _get_manual_tracks_data()
                boxes = []
                for i, t in enumerate(data.get("tracks", [])):
                    box = t.get("boxes", {}).get(str(frame_no))
                    if box and len(box) == 4:
                        boxes.append({"index": i, "box": [float(v) for v in box],
                                      "kind": "arrow" if t.get("kind") == "arrow" else "mosaic"})
                self.send_json({"frame": frame_no, "boxes": boxes})
            elif url.path == "/api/video":
                self.serve_video((qs.get("path") or [""])[0])
            else:
                self.send_json({"error": "없는 주소입니다."}, 404)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return
        except Exception as exc:
            try:
                self.send_json({"error": str(exc)}, 500)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return

    def serve_video(self, path):
        p = Path(path)
        if not p.is_file() or p.suffix.lower() not in VIDEO_EXTS:
            self.send_json({"error": "영상을 찾을 수 없습니다. / Video not found."}, 404)
            return
        size = p.stat().st_size
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                if m.group(1) and m.group(2):
                    start = int(m.group(1))
                    end = min(int(m.group(2)), size - 1)
                elif m.group(1):
                    start = int(m.group(1))
                elif m.group(2):
                    start = max(0, size - int(m.group(2)))
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        length = end - start + 1
        mime = {
            ".mp4": "video/mp4",
            ".m4v": "video/mp4",
            ".mov": "video/quicktime",
            ".mkv": "video/x-matroska",
            ".avi": "video/x-msvideo",
            ".wmv": "video/x-ms-wmv",
        }.get(p.suffix.lower(), "video/mp4")
        self.send_response(206 if rng else 200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Disposition", "inline")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Accept-Ranges", "bytes")
        if rng:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Length", str(length))
        self.end_headers()
        with open(p, "rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(1024 * 256, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    return
                remaining -= len(chunk)

    def do_POST(self):
        if not self._check_local_request():
            return
        url = urllib.parse.urlparse(self.path)
        try:
            if url.path == "/api/upload":
                self.handle_upload()
                return
            data = self.read_json()
            if url.path == "/api/pick":
                self.send_json(native_pick(
                    str(data.get("kind", "")),
                    str(data.get("initial_dir", "") or ""),
                    str(data.get("title", "") or ""),
                    str(data.get("default_name", "") or ""),
                ))
            elif url.path == "/api/auto/start":
                files = [f for f in data.get("files", []) if Path(f).is_file()]
                if not files:
                    self.send_json({"error": "처리할 영상이 없습니다. 영상을 먼저 추가해 주세요. / No videos to process. Please add videos first."}, 400)
                    return
                outdir = (data.get("outdir") or "").strip()
                if not outdir:
                    outdir = load_settings()["output_dir"] or str(
                        Path(files[0]).parent / "_모자이크결과")
                save_settings({"output_dir": outdir})
                job = start_job(
                    "auto", auto_worker, files, outdir,
                    data.get("mode", "balanced"),
                    bool(data.get("keep_res", False)),
                    bool(data.get("record_log", False)),
                )
                if not job:
                    self.send_json({"error": "이미 작업이 진행 중입니다. / A job is already running."}, 409)
                    return
                self.send_json({"job": job.id, "outdir": outdir})
            elif url.path == "/api/job/cancel":
                job = JOBS.get(data.get("id", ""))
                if job:
                    job.cancel()
                self.send_json({"ok": True})
            elif url.path == "/api/open-folder":
                folder = data.get("path", "")
                if folder and Path(folder).is_dir():
                    if os.name == "nt":
                        os.startfile(folder)  # noqa: S606 - local user action
                    self.send_json({"ok": True})
                else:
                    self.send_json({"error": "폴더를 찾을 수 없습니다. / Folder not found."}, 404)
            elif url.path == "/api/open-support":
                support_url = SUPPORT_URLS.get(str(data.get("kind", "")))
                if not support_url:
                    self.send_json({"error": "알 수 없는 후원 링크입니다. / Unknown support link."}, 400)
                    return
                # Open in the user's default browser so the dedicated
                # program window stays on the mosaic screen.
                if not webbrowser.open(support_url, new=2):
                    self.send_json({"error": "기본 브라우저를 열지 못했습니다. / Could not open the default browser."}, 500)
                    return
                self.send_json({"ok": True})
            elif url.path == "/api/manual/open":
                if _is_running_job({"track", "render"}):
                    self.send_json({"error": "수동 보정 작업이 진행 중입니다. 완료 또는 취소 후 다른 영상을 열어 주세요. / A manual job is running. Please wait or cancel before opening another video."}, 409)
                    return
                path = data.get("path", "")
                if not Path(path).is_file():
                    self.send_json({"error": "영상을 찾을 수 없습니다. / Video not found."}, 404)
                    return
                info = json.loads(backend_sync(["probe", path]).strip().splitlines()[-1])
                MANUAL["video"] = path
                MANUAL["info"] = info
                _write_manual_tracks_data({"tracks": []})
                self.send_json({"info": info, "video": path})
            elif url.path == "/api/manual/track":
                if not MANUAL["video"]:
                    self.send_json({"error": "먼저 결과 영상을 열어 주세요. / Please open a result video first."}, 400)
                    return
                job = start_job(
                    "track", manual_track_worker, MANUAL["video"],
                    int(data["start"]), int(data["end"]),
                    [float(v) for v in data["box"]],
                    "arrow" if data.get("kind") == "arrow" else "mosaic",
                )
                if not job:
                    self.send_json({"error": "이미 작업이 진행 중입니다. / A job is already running."}, 409)
                    return
                self.send_json({"job": job.id})
            elif url.path == "/api/manual/delete":
                if _is_running_job():
                    self.send_json({"error": "작업이 진행 중입니다. 완료 후 삭제해 주세요. / A job is running. Please delete after it finishes."}, 409)
                    return
                idx = int(data.get("index", -1))
                d = json.loads(json.dumps(_get_manual_tracks_data()))
                tracks = d.get("tracks", [])
                if 0 <= idx < len(tracks):
                    tracks.pop(idx)
                    _write_manual_tracks_data({"tracks": tracks})
                self.send_json({"ok": True})
            elif url.path == "/api/manual/render":
                if not MANUAL["video"]:
                    self.send_json({"error": "먼저 결과 영상을 열어 주세요. / Please open a result video first."}, 400)
                    return
                out = _safe_manual_out(
                    MANUAL["video"], (data.get("out") or "").strip())
                try:
                    Path(out).parent.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    self.send_json({"error": f"저장 폴더를 만들지 못했습니다 / Could not create the output folder: {exc}"}, 400)
                    return
                job = start_job("render", manual_render_worker, MANUAL["video"], out)
                if not job:
                    self.send_json({"error": "이미 작업이 진행 중입니다. / A job is already running."}, 409)
                    return
                self.send_json({"job": job.id, "out": out})
            elif url.path == "/api/heartbeat":
                touch_heartbeat()
                self.send_json({"ok": True})
            elif url.path == "/api/pagehide":
                touch_pagehide()
                self.send_json({"ok": True})
            elif url.path == "/api/settings":
                self.send_json(save_settings(data))
            elif url.path == "/api/shutdown":
                self.send_json({"ok": True})
                request_shutdown(self.server, "종료 버튼/자동 종료 옵션")
            else:
                self.send_json({"error": "없는 주소입니다."}, 404)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return
        except Exception as exc:
            log(f"POST {url.path} 오류: {exc!r}")
            try:
                self.send_json({"error": str(exc)}, 500)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return

    def handle_upload(self):
        """Accept one dragged video file (multipart/form-data, field 'file')."""
        ctype = self.headers.get("Content-Type", "")
        m = re.search(r"boundary=(.+)$", ctype)
        if not m:
            self.send_json({"error": "업로드 형식이 올바르지 않습니다."}, 400)
            return
        boundary = m.group(1).strip().strip('"').encode("ascii", "ignore")
        if not boundary:
            self.send_json({"error": "업로드 경계 정보가 올바르지 않습니다."}, 400)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            self.send_json({"error": "업로드할 파일 내용이 비어 있습니다."}, 400)
            return
        if length > MAX_UPLOAD_BYTES:
            self.send_json(
                {"error": "영상이 너무 큽니다. 8GB 이하 영상만 끌어다 놓을 수 "
                          "있습니다. 폴더에서 고르기를 이용하거나 영상을 나눠 "
                          "주세요. / Video is too large. Drag-and-drop accepts "
                          "up to 8GB; please pick it from a folder or split it."},
                413)
            return
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        tmp = UPLOAD_DIR / f"upload_{uuid.uuid4().hex}.part"
        remaining = length
        with open(tmp, "wb") as f:
            while remaining > 0:
                chunk = self.rfile.read(min(1024 * 256, remaining))
                if not chunk:
                    break
                f.write(chunk)
                remaining -= len(chunk)
        try:
            size = tmp.stat().st_size
            # Read only the first 64KB (never load multi-GB videos into RAM).
            with open(tmp, "rb") as src:
                raw_head = src.read(65536)
                header_end_idx = raw_head.find(b"\r\n\r\n")
                if header_end_idx < 0:
                    raise RuntimeError("업로드 헤더를 해석하지 못했습니다.")
                header_bytes = raw_head[:header_end_idx]
                filename = _parse_multipart_filename(header_bytes)
                if not filename:
                    raise RuntimeError("파일 이름을 읽지 못했습니다.")
                if Path(filename).suffix.lower() not in VIDEO_EXTS:
                    raise RuntimeError("MP4, MOV, MKV, AVI, M4V, WMV 영상만 추가할 수 있습니다. / Only MP4, MOV, MKV, AVI, M4V, WMV videos can be added.")
                data_start = header_end_idx + 4

                # Locate the closing multipart boundary inside only the tail bytes.
                tail_len = min(size - data_start, len(boundary) + 4096)
                src.seek(size - tail_len)
                raw_tail = src.read(tail_len)
                trailer_marker = b"\r\n--" + boundary
                pos = raw_tail.rfind(trailer_marker)
                if pos >= 0:
                    data_end = (size - tail_len) + pos
                else:
                    # Fallback if boundary lacks leading CRLF
                    pos2 = raw_tail.rfind(b"--" + boundary)
                    if pos2 >= 0:
                        data_end = (size - tail_len) + pos2
                    else:
                        raise RuntimeError("업로드 데이터의 끝을 찾지 못했습니다.")
                if data_end < data_start:
                    raise RuntimeError("업로드 파일이 손상되었습니다.")

                dest = UPLOAD_DIR / filename
                data_len = data_end - data_start
                duplicate = dest.exists() and dest.stat().st_size == data_len
                if dest.exists() and not duplicate:
                    dest = UPLOAD_DIR / f"{dest.stem}_{uuid.uuid4().hex[:6]}{dest.suffix}"
                if not duplicate:
                    src.seek(data_start)
                    left = data_len
                    with open(dest, "wb") as dst:
                        while left > 0:
                            chunk = src.read(min(1024 * 256, left))
                            if not chunk:
                                break
                            dst.write(chunk)
                            left -= len(chunk)
            log(f"드래그 업로드 저장: {dest}" + (" (중복, 기존 파일 재사용)" if duplicate else ""))
            self.send_json({"path": str(dest), "name": filename,
                            "size": data_len, "duplicate": duplicate})
        finally:
            tmp.unlink(missing_ok=True)


def main(port=0):
    _cleanup_stale_uploads()
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    actual = server.server_address[1]
    _HEARTBEAT["started"] = time.time()
    threading.Thread(target=_heartbeat_watchdog, args=(server,),
                     daemon=True).start()
    log(f"GUI 서버 시작: http://127.0.0.1:{actual}")
    return server, actual


if __name__ == "__main__":
    srv, port = main(8765)
    print(f"http://127.0.0.1:{port}", flush=True)
    srv.serve_forever()
