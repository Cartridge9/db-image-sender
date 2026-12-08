# AQIS 비전검사 전송기

처음 설치하거나 검사 한 건을 보내려면 [Windows 사용자 설명서](USER_GUIDE.md)를 참고하세요.

원본 PC에서 MySQL의 확정된 검사 결과를 웹 서버로 보낸다. 웹 서버는 SQL Server에 검사 결과를 기록하고 결과 JPG를 `data/vision_images/aqis` 아래에 보관한다.

## 비전 검사번호와 생산 LOT

AQIS의 `prdt_sn`은 원본 비전 검사번호다. 현장의 생산 LOT 번호와 검사 간 대응 규칙이 확정될 때까지 수신 API는 검사번호 하나당 LOT 하나를 만들고 `t_lot.lot_no`에 `prdt_sn`을 저장한다. 재전송 시에도 이 값으로 LOT를 찾으므로 운영 DB에서 `lot_no`만 바꾸면 같은 검사에 LOT가 추가될 수 있다.

생산 LOT 체계가 확정되면 번호 형식과 검사 간 대응 관계를 각각 확인한다. 다대다(N:N) 관계라면 원본 검사번호와 생산 LOT를 별도로 보관하고 연결 테이블로 대응시킨다. 이때 기존 기록의 이관과 재전송 시 LOT를 찾는 로직을 함께 변경한다. 사진 폴더에는 계속 원본 검사번호를 사용한다.

## 웹 서버 최초 설정

1. 웹 프로젝트의 기존 SQL Server 스키마가 설치되어 있어야 한다. 변경된 웹 프로젝트를 배포하거나 이 저장소의 PowerShell에서 `./install_backend.ps1 -Project '웹 프로젝트 경로'`를 실행한다. 이 스크립트는 수신 라우터와 초기 설정 모듈을 복사하고 main.py에 등록한다.
2. 웹 서버의 기존 환경 설정에서 `DB_BACKEND=mssql`과 기존 `MSSQL_*` 연결값을 설정한다. `VISION_INGEST_KEY`에 무작위 비밀 키를 지정하고 같은 키를 전송 계정 환경에 설정한다.
3. `equipment.example.json`을 `equipment.local.json`으로 복사하고 용접기 한 대와 카메라 두 대의 모델·제조사·설치일, 포인트별 용접 공법, 레시피 적용 시작일을 입력한다. PI001과 PI002는 WELD-001을 공유하며 각각 CAM-PI001, CAM-PI002로 검사한다. 전극·팁 종류와 팁 교환·드레싱 주기(타점 수)는 WELD-001에 한 번 입력한다.
4. 웹 프로젝트 폴더에서 웹 서버 가상환경의 Python으로 `python -m backend.setup_vision "equipment.local.json의 전체 경로"`를 실행한다. 첫 설정에는 테이블 생성 및 변경 권한이 필요하다. 설정기는 트랜잭션 안에서 기준정보를 등록하고 원본 키 대응표를 생성하며 MySQL의 최대 255자 불량 사유를 보존하도록 상세 테이블의 defect_type을 nvarchar(255)로 확장한다. 운영 DB 변경은 백업과 적용 시점을 정해 수행한다.
5. 웹 서버를 재시작한다. 웹 서비스 계정에는 `data/vision_images` 쓰기 권한이 필요하다. HTTPS 프록시는 수신 경로의 POST/PUT와 사진 본문을 허용해야 한다. 사진 한 장의 기본 한도는 32 MiB다.

## 이미지 원본 PC 설정

일반 사용자는 [Windows 배포 페이지](https://github.com/Cartridge9/db-image-sender/releases/latest)에서 `AQIS-Sender.exe`를 받아 담당자가 제공한 `.env`와 같은 폴더에 두고 더블클릭한다. 기본 메뉴에서 번호 또는 `help`를 입력한다. 아래 Python 설치 절차는 소스 실행용이다.

Python 3.10 이상에서 다음 명령으로 설치한다.

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

전송기 폴더의 `.env` 파일에 아래 값을 `이름=값`으로 입력한다. UTF-8로 저장하며 따옴표를 붙이지 않는다. 값에 포함된 `#`와 `=`는 그대로 읽는다. 같은 이름의 환경변수가 있으면 환경변수가 우선한다. `.env`는 Git에서 제외된다. 샘플 조회만 할 때는 MySQL 접속값만 채운 뒤 `.\.venv\Scripts\python.exe check_source.py`를 실행한다.

| 변수 | 값 |
|---|---|
| AQIS_HOST, AQIS_PORT | MySQL 호스트와 포트. 기본 포트는 3306 |
| AQIS_USER, AQIS_PASSWORD | aqis_vms의 두 원본 테이블을 조회할 계정 |
| VISION_API_URL | 웹 서버의 HTTP 또는 HTTPS 기본 주소. 포트까지 포함한 예시 `http://vision.example.internal:8000` |
| VISION_INGEST_KEY | 서버에 설정한 전용 API 키 |
| AQIS_IMAGE_ROOT | 원본 JPG를 허용할 루트. 기본 `D:\AQIS_VMS\DATA` |
| REQUESTS_CA_BUNDLE | 사내 인증기관 사용 시 해당 CA PEM 파일 경로 |

## 실행과 검증

```powershell
.\.venv\Scripts\python.exe sender.py --serial 20260824071224-1
.\.venv\Scripts\python.exe sender.py --once
.\.venv\Scripts\python.exe sender.py --watch
```

첫 명령은 샘플 한 건, 두 번째는 전 범위 1회, 세 번째는 전체 이관과 반복 조회다. 30초 주기로 조회를 시작하고 직전 순회가 더 오래 걸리면 완료 직후 다음 순회를 시작한다. Windows 작업 스케줄러에서 시작 시 실행하려면 프로그램에 가상환경의 python.exe, 인수에 sender.py의 전체 경로와 --watch를 지정한다. 작업 중복 실행은 허용하지 않는다. 표준 오류로 내보내는 로그를 파일로 보관하려면 PowerShell 실행 시 `2>> sender.log`를 사용한다.

`--watch`는 30초 주기로 마지막으로 확인한 제품번호보다 큰 신규 건을 조회하고, 판정 미확정·사진 대기·전송 실패 건을 다시 확인한다. 처음 실행하면 기존 데이터도 이관한다. 이후 완료된 과거 구간은 원본 PC의 현지 날짜 기준 하루 한 번 확인한다. 뒤늦게 작은 제품번호로 삽입된 행과 과거 수정 사항도 이때 발견한다. 과거 조회와 재시도는 나누어 처리하며 적체 시 다음 주기에 이어진다. 전송기의 transfer.sqlite3에는 서버별 전송 이력·조회 위치·대기 목록·마지막 전체 확인 날짜가 저장된다. `--once`는 일정과 관계없이 전 범위를 한 번 조회한다. 서버 DB 또는 이미지 저장소 복구 후 재검증하려면 --state로 새 상태 파일을 지정한다.

검사 날짜로 비전 화면을 조회해 PI001, PI002의 카드와 사진을 확인한다. 같은 건을 다시 보내도 LOT 1개, 검사 2개, 상세 2개, 이미지 2개가 유지되어야 한다. 늦게 도착한 JPG는 다음 순회에서 등록한다. 삭제 플래그가 있는 사진은 재시도하지 않는다. 테스트·숨김 플래그는 원본 조회 시 적용하며 이미 등록된 과거 실적을 삭제하지 않는다.

## 수신 API

- `POST /api/vision-ingest/inspections`에서 제품·포인트 결과를 한 트랜잭션으로 등록하고 포인트별 detail_id를 반환한다.
- `PUT /api/vision-ingest/details/{detail_id}/image`에서 JPG 본문을 받아 해당 상세의 OVERLAY로 등록한다.
- 두 요청에 `X-API-Key`를 사용한다. 기존 화면의 이미지 GET 주소와 로그인 방식은 유지된다.

## 로컬 검증

Windows 배포 파일을 다시 만들 때는 전송기 가상환경에서 `python -m pip install pyinstaller` 후 `python -m PyInstaller --onefile --console --name AQIS-Sender sender.py`를 실행한다. 배포 파일은 dist 폴더에 생성된다.

전송기 폴더의 PowerShell에서 아래 명령을 실행한다. 웹 프로젝트 가상환경과 전송기 가상환경의 패키지를 함께 사용한다. 임시 SQLite와 127.0.0.1 전용 HTTPS 서버에서 실제 전송 클라이언트로 검사 등록, 중복 처리, 지연 도착, 포인트별 JPG 바이트 일치를 확인한다. 테스트 인증서는 임시 폴더에서만 사용한다.

```powershell
$env:AQIS_WEB_PROJECT = 'C:\Users\UsersPC\Downloads\AJIN-Handover-Code-main'
$env:PYTHONPATH = (Resolve-Path '.venv\Lib\site-packages').Path
& "$env:AQIS_WEB_PROJECT\.venv\Scripts\python.exe" -B test_transfer.py -v
```

