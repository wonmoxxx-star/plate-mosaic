# 풀모자 FullMoza - 번호판 자동 모자이크 (plate-mosaic) v1.0

블랙박스·휴대폰 영상 속 자동차 번호판을 자동으로 찾아 모자이크 처리하는
Windows 프로그램입니다. 자동 처리 후 놓친 번호판은 수동 보정으로
드래그 박스를 그려 가릴 수 있습니다. 영상은 인터넷으로 전송되지 않고
컴퓨터 안에서만 처리됩니다.

© 2026 wonmoxxx-star

## 소스 공개 안내 (AGPL-3.0)

이 프로그램은 AGPL-3.0 라이선스로 배포됩니다. 이 저장소가 판매 버전
v1.0의 소스 코드입니다. 복사·수정·재배포는 AGPL-3.0 조건을 따릅니다.
전문은 [LICENSE](LICENSE) 파일을 확인하세요.

## 실행 방법 (판매 패키지 기준)

판매 패키지에는 실행에 필요한 runtime(Python), packages(OpenCV,
ONNX Runtime, NumPy), ffmpeg.exe, models, wheels가 함께 들어 있습니다.

1. 패키지 폴더에서 `풀모자 FullMoza.exe`를 더블클릭합니다.
2. 웹 브라우저에 프로그램 화면이 열립니다. (127.0.0.1 로컬 전용)
3. 영상을 끌어다 놓거나 탐색기 창에서 고르고, 모드(매우 빠름/빠름/보통/정밀, 매우 빠름은 오래된 PC용)를
   골라 시작합니다.
4. 끝나면 수동 보정 탭에서 놓친 번호판을 가리고 저장합니다.
   수동 보정에서는 차량 트렁크를 박스로 지정해 따라다니는 빨간
   아래방향 화살표(차량 표시용)도 추가할 수 있습니다.

## 소스에서 직접 실행하려면

- Windows 10/11 64비트, Python 3.13 임베디드 또는 일반 설치
- 패키지: opencv-python, numpy, onnxruntime (GPU 사용 시
  onnxruntime-directml)
- `ffmpeg.exe`를 프로그램 폴더에 배치 (인코딩용, 별도 프로세스 실행)
- 모델 파일 2개를 `models/`에 배치 — [models/모델출처.txt](models/모델출처.txt) 참고
- 실행: `python plate-app.py` (브라우저 GUI가 열립니다)

## 구조

- `plate-app.py` — 진입점 (로컬 GUI 서버 시작)
- `app/gui_server.py`, `app/gui.html` — 브라우저 GUI (127.0.0.1 전용)
- `plate_engine.py` — 자동 탐지·추적·모자이크 엔진
  (tinylens CPU + sumems GPU 앙상블)
- `manual_backend.py` — 수동 보정 추적(옵티컬 플로우)·렌더링

## 주의

자동 탐지가 모든 번호판을 100% 가린다고 보장하지 않습니다.
공유·업로드 전에 결과를 반드시 확인하세요.

## 라이선스

AGPL-3.0. 구성 요소별 출처는 [NOTICE.txt](NOTICE.txt)를 확인하세요.

## 후원 / Support

무료로 사용하여 도움이 되었다면 커피 한 잔 후원해주세요.
If you used it for free and it helped, consider supporting.

- 카카오페이 후원: https://qr.kakaopay.com/FQg5G04hr
  (휴대폰에서 열거나, 프로그램 화면 아래 카카오페이 후원 버튼을 눌러
   QR 코드를 휴대폰으로 스캔해주세요. PC 브라우저에서는 열리지 않을 수 있습니다.)
- Ko-fi 후원 (Support): https://ko-fi.com/wonmoxxx
