# -*- coding: utf-8 -*-
# 풀모자 FullMoza - 번호판 자동 모자이크 (plate-mosaic) v1.0
# Copyright (C) 2026 wonmoxxx-star
# AGPL-3.0으로 배포됩니다. / Distributed under AGPL-3.0.
"""plate-mosaic-pro entry point.

Starts the local GUI server and opens it in a dedicated app window
(Microsoft Edge --app mode: no address bar / tabs, looks like a normal
program). Closing that window (X) shuts the server down too, so no
python process is left behind. Falls back to the default browser when
Edge is unavailable; the server's heartbeat watchdog then handles exit.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "app"))


def hide_console():
    if os.name != "nt":
        return
    try:
        import ctypes
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 0)  # SW_HIDE
    except Exception:
        pass


def show_console():
    if os.name != "nt":
        return
    try:
        import ctypes
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 5)  # SW_SHOW
    except Exception:
        pass


def show_error_box(title, message):
    if os.name != "nt":
        return
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, str(message), str(title), 0x10)
    except Exception:
        pass


def find_edge():
    """Locate msedge.exe (Edge ships with Windows 10/11)."""
    if os.name != "nt":
        return None
    candidates = []
    for env in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        base = os.environ.get(env)
        if base:
            candidates.append(
                Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe")
    try:
        import winreg
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(
                        hive,
                        r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe") as key:
                    value, _ = winreg.QueryValueEx(key, None)
                    if value:
                        candidates.append(Path(value))
            except OSError:
                pass
    except Exception:
        pass
    for cand in candidates:
        try:
            if cand.is_file():
                return str(cand)
        except OSError:
            continue
    return shutil.which("msedge")


_MUTEX_HANDLE = None


def acquire_single_instance():
    """Windows named mutex로 단일 실행을 보장한다.

    이미 실행 중이면 False. (두 번 실행하면 Edge 전용 프로필을 두고
    두 인스턴스가 경합해 창이 안 열리거나 동기화 화면이 뜰 수 있다.)
    """
    global _MUTEX_HANDLE
    if os.name != "nt":
        return True
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        ERROR_ALREADY_EXISTS = 183
        # X로 닫은 직후 다시 실행하면 이전 프로세스가 정리 중이라
        # mutex가 잠깐 남아 있을 수 있다. 몇 초 기다려 보고,
        # 그래도 있으면 진짜 실행 중인 것으로 판단한다.
        deadline = time.time() + 6.0
        while True:
            handle = kernel32.CreateMutexW(
                None, False, "PlateMosaicProSingleInstance")
            if not handle:
                return True  # mutex 생성 실패 시 실행을 막지 않는다
            if kernel32.GetLastError() != ERROR_ALREADY_EXISTS:
                _MUTEX_HANDLE = handle
                return True
            kernel32.CloseHandle(handle)
            if time.time() >= deadline:
                return False
            time.sleep(0.5)
    except Exception:
        return True


def window_profile_dir():
    """전용 창 Edge 프로필 폴더 (고정 경로, 재사용).

    매번 새 임시 프로필을 만들면 Edge가 매번 첫 실행으로 판단해
    Windows 계정 자동 로그인/동기화 화면을 띄운다. 고정 프로필을
    재사용하면 첫 실행 이후로는 그런 화면이 나오지 않는다.
    """
    base = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir())
    return base / "PlateMosaicPro" / "window-profile"


def seed_window_profile(profile):
    """전용 프로필에 동기화/자동 로그인/첫 실행 화면을 끄는 설정을 심는다."""
    try:
        default_dir = profile / "Default"
        default_dir.mkdir(parents=True, exist_ok=True)
        prefs_path = default_dir / "Preferences"
        prefs = {}
        if prefs_path.exists():
            try:
                loaded = json.loads(prefs_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    prefs = loaded
            except Exception:
                prefs = {}
        # 백그라운드 모드가 켜져 있으면 창을 닫아도 Edge 프로세스가
        # 살아남아 다음 실행 때 창 열기를 넘겨받고 런처 프로세스만
        # 즉시 종료되는 일이 생긴다. 파일 존재 여부와 무관하게 끈다.
        prefs.setdefault("browser", {})["check_default_browser"] = False
        prefs.setdefault("sync", {})["requested"] = False
        prefs.setdefault("signin", {})["allowed"] = False
        prefs.setdefault("background_mode", {})["enabled"] = False
        prefs.setdefault("edge", {})["first_run_completed"] = True
        prefs_path.write_text(json.dumps(prefs), encoding="utf-8")
        # Chromium은 이 파일이 있으면 첫 실행 경험을 건너뛴다.
        (profile / "First Run").touch(exist_ok=True)
    except Exception:
        pass


def build_edge_args(edge, url, profile):
    return [
        edge,
        f"--app={url}",
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
        "--no-service-autorun",
        "--disable-background-mode",
        # 새 프로필에서 Windows 계정으로 자동 로그인해 동기화 화면
        # ("현재 모든 장치에서 검색 데이터를 동기화하고 있습니다")을
        # 띄우는 것을 막는다.
        "--disable-sync",
        "--disable-features=Translate,msEdgeSidebarV2,msImplicitSignin",
        "--disable-session-crashed-bubble",
        "--hide-crash-restore-bubble",
        "--noerrdialogs",
        "--window-size=1280,920",
    ]


def launch_app_window(url):
    """Open url in a dedicated Edge app window. Returns (proc, profile_dir)
    or (None, None) when Edge is unavailable.

    A dedicated --user-data-dir makes this Edge instance independent of
    the user's normal Edge, so the process we spawn stays alive exactly
    as long as the app window is open. The profile is kept (not deleted)
    so Edge does not treat every launch as a first run.
    """
    edge = find_edge()
    if not edge:
        return None, None
    profile = window_profile_dir()
    seed_window_profile(profile)
    args = build_edge_args(edge, url, profile)
    try:
        proc = subprocess.Popen(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        return None, None
    return proc, profile


def wait_server_ready(url, timeout=10.0):
    """창을 열기 전에 서버가 실제로 응답하는지 확인한다."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.2)
    return False


def kill_tree(proc):
    if proc is None or proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True, timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        else:
            proc.terminate()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def main():
    import gui_server
    from gui_server import main as serve, log
    hide_console()
    if not acquire_single_instance():
        log("이미 실행 중이라 새 창을 열지 않음")
        show_error_box(
            "번호판 자동 모자이크",
            "프로그램이 이미 실행 중입니다.\n열려 있는 창을 확인해 주세요.")
        return
    server = None
    window_proc = None
    profile_dir = None
    try:
        server, port = serve(0)  # random free port on 127.0.0.1
        url = f"http://127.0.0.1:{port}"
        server_thread = threading.Thread(
            target=server.serve_forever, daemon=True)
        server_thread.start()
        wait_server_ready(url)

        window_proc, profile_dir = launch_app_window(url)
        window_launched_at = time.time()
        if window_proc is not None:
            log(f"전용 창으로 GUI 열기: {url}")
        else:
            log(f"Edge를 찾지 못해 기본 브라우저로 GUI 열기: {url}")
            threading.Timer(0.5, lambda: webbrowser.open(url)).start()

        # 창이 닫히거나(X) 종료가 요청되면(종료 버튼/자동 종료/heartbeat)
        # 반대쪽도 정리하고 프로세스를 끝낸다. 작업 중 X를 닫으면
        # request_shutdown이 진행 중 작업을 취소한다.
        while True:
            if gui_server.SHUTDOWN_EVENT.wait(0.5):
                kill_tree(window_proc)
                break
            if window_proc is not None and window_proc.poll() is not None:
                # Edge가 창 열기를 기존 백그라운드 프로세스에 넘기고
                # 런처 프로세스만 즉시 종료하는 경우가 있다. 그때는
                # 화면이 떠 있는데 서버만 죽어 영상을 못 가져온다.
                # 인계는 실행 직후에만 일어나므로, 실행 후 15초 안에
                # 프로세스가 죽고 heartbeat가 오면 인계로 보고 서버를
                # 유지한다. 그 뒤의 프로세스 종료는 X로 창을 닫은
                # 것이므로 즉시 종료한다. (예전에는 닫은 직후에도
                # 최근 heartbeat 때문에 인계로 오인해 워치독 30초를
                # 기다렸고, 작업 중이면 그마저 미뤄져 재실행이 막혔다.)
                handed_off = False
                if time.time() - window_launched_at <= 15.0:
                    deadline = time.time() + 8.0
                    while time.time() < deadline:
                        age = gui_server.heartbeat_age()
                        if age is not None and age <= 10.0:
                            handed_off = True
                            break
                        if gui_server.SHUTDOWN_EVENT.wait(0.5):
                            break
                if gui_server.SHUTDOWN_EVENT.is_set():
                    break
                if handed_off:
                    log("전용 창 프로세스가 기존 Edge에 인계됨, "
                        "heartbeat로 창 생존 확인해 서버 유지")
                    window_proc = None
                    continue
                gui_server.request_shutdown(server, "전용 창 닫힘")
                break
            if not server_thread.is_alive():
                kill_tree(window_proc)
                break
        server_thread.join(timeout=10)
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        import traceback
        err = traceback.format_exc()
        log("GUI 시작 오류:\n" + err)
        if sys.stderr is not None:
            show_console()
            traceback.print_exc()
        else:
            show_error_box("번호판 자동 모자이크 오류", f"프로그램을 시작하지 못했습니다.\n\n{exc}")
        raise
    finally:
        log("GUI 종료")
        if server is not None:
            try:
                server.server_close()
            except Exception:
                pass
        # 전용 프로필은 지우지 않는다. 지우면 다음 실행이 다시
        # 첫 실행이 되어 동기화 화면이 뜰 수 있다.


if __name__ == "__main__":
    main()
