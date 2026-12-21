# Opinet Gas Finder — 최저가 주유소 찾기

**오피넷(한국석유공사)** 공개 API를 사용해 전국 지역별 최저가 주유소를 찾는 데스크톱 앱(Python + tkinter)입니다. 데이터는 SQLite에 저장되므로 인터넷이 끊겨도 이미 불러온 결과를 볼 수 있습니다.

```
config.py     설정: API 키(.env), URL, 유종 코드, DB 경로(스크립트 / .exe)
collector.py  오피넷 API 호출(시간 제한, 재시도, 샘플 데이터 대체), KATEC → WGS84 좌표 변환
processor.py  SQLite: 저장/upsert, 구/동 필터, 가격·이름·거리순 정렬
app.py        tkinter GUI + 진입점
tests/        collector, processor 단위 테스트(네트워크 불필요)
```

## 1. 오피넷 API 키 발급

1. https://www.opinet.co.kr → **유가정보 API** (`/user/custapi/openApiInfo.do`)로 이동합니다.
2. **무료 API**를 신청합니다(이메일, 사용 목적 입력). 키는 이메일로 발송됩니다.
3. `.env.example`을 `.env`로 복사하고 키를 입력합니다.
   ```
   OPINET_API_KEY=발급받은_키
   ```

키가 없으면 앱은 자동으로 **샘플 데이터** 모드로 실행됩니다. 17개 시/도 · 230개 시/군/구를 모두 포함하며, 가격은 가상의 값입니다. 따라서 키 없이도 화면 전체를 시험해 볼 수 있습니다.

## 2. 로컬 실행

```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python app.py
```

사용법: 시/도와 구를 고르면 처음 한 번은 자동으로 불러옵니다. **동 / 키워드** 칸으로 주소를 필터링할 수 있습니다(예: `역삼동`). **오피넷에서 새로고침**을 누르면 가격이 갱신되고, 표의 열 제목을 누르면 정렬됩니다. **거리 기준점으로 설정**을 누르면 선택한 주유소로부터의 거리를 계산합니다.

테스트 실행:

```bash
python -m unittest discover -s tests -v
```

### 구 전체 조회 (aroundAll) — 기본 사용

`lowTop10.do`는 구마다 **최저가 20곳**만 돌려줍니다. **"구 전체 조회 (aroundAll)"**에 체크하면 *새로고침* 시 다음과 같이 동작합니다.

1. `lowTop10`으로 기준 주유소를 받아 구의 범위를 추정합니다.
2. 그 범위를 덮는 격자 지점마다 `aroundAll.do`(반경 최대 5 km)를 호출하고 `UNI_ID`로 중복을 제거합니다.
3. `aroundAll`에는 주소가 없으므로, **SQLite에 없는** 주유소만 `detailById`로 조회한 뒤 **주소가 해당 구에 속하는 주유소만** 남깁니다.

API 호출량: 구 하나를 처음 조회할 때 `aroundAll` 약 1–6회, `detailById` 수십 회가 필요합니다. 주소가 SQLite에 저장되므로 이후 새로고침은 몇 회면 됩니다. 하루 호출 한도가 걱정되면 `.env`의 `OPINET_MAX_DETAIL_CALLS`를 줄이거나, 체크를 해제해 `lowTop10`만 사용하세요(1회 호출). 하루 호출 한도는 오피넷 이용안내 페이지에서 확인하세요.

> 오피넷은 **영업시간을 제공하지 않습니다.** 앱은 전화번호를 보여 주므로 전화로 확인할 수 있습니다. 동 필터는 주유소 주소를 기준으로 합니다.

## 3. GitHub에서 .exe 자동 빌드 (Windows PC 불필요)

저장소에 워크플로 [.github/workflows/build-windows.yml](.github/workflows/build-windows.yml)이 들어 있습니다. 버전 태그를 푸시할 때마다 GitHub의 Windows 서버가 테스트를 실행하고, `OpinetGasFinder.exe`를 빌드해 실행 테스트를 한 뒤, `.exe`와 `OpinetGasFinder-Windows.zip`(`.exe` + `README.txt`)이 포함된 **Release**를 자동으로 만듭니다.

```bash
git tag v1.0.0
git push origin v1.0.0
```

진행 상황은 저장소의 **Actions** 탭에서 볼 수 있습니다(약 5–8분). 제출용 다운로드 링크:
`https://github.com/<user>/opinet-gas-finder/releases/latest/download/OpinetGasFinder.exe`

받은 사람은 **.exe를 더블클릭**하기만 하면 되고 설치는 필요 없습니다. 디지털 서명이 없어서 Windows가 *"Windows의 PC 보호"* 경고를 띄울 수 있습니다. 이때는 **추가 정보 → 실행**을 누르면 됩니다.

**.exe에 실제 데이터 포함 (선택):** 저장소 → Settings → Secrets and variables → Actions → **New repository secret**에서 이름을 `OPINET_API_KEY`로 하고 키를 붙여 넣습니다. 이후 빌드부터 키가 `.exe`에 포함됩니다. 대신 **파일을 내려받은 사람은 누구나 키를 추출할 수 있으므로**, 이를 감수할 수 있을 때만 사용하세요. 시크릿이 없으면 `.exe`는 샘플 데이터로 실행됩니다.

## 3b. 내 PC에서 직접 빌드

PyInstaller는 크로스 빌드를 지원하지 않으므로 **.exe는 Windows에서 빌드해야 합니다.**

| 운영체제 | 명령 | 결과 |
|---|---|---|
| Windows | `build.bat` | `dist\OpinetGasFinder.exe` (단일 파일) |
| macOS / Linux | `./build.sh` | `dist/OpinetGasFinder.app` / `dist/OpinetGasFinder` |

스크립트는 `.venv`를 만들고 라이브러리를 설치한 뒤 테스트를 실행하고 빌드합니다. 실행 시 앱은 **.exe 옆의** `data/` 폴더에 데이터를 저장합니다(`gas_stations.db`, `map.html`, `app.log`). 그 폴더에 쓸 수 없으면(예: `Program Files`) `%APPDATA%\OpinetGasFinder`를 사용합니다. 실제 키를 쓰려면 .exe 옆에 `.env` 파일을 두세요.

제출 전 확인: `.exe` 파일만 다른 폴더(예: 바탕 화면)에 복사해 실행해 보고, 옆에 `data/` 폴더가 생기는지 확인하세요.

## 4. GitHub 업로드 및 Releases

```bash
git init
git add .
git commit -m "Opinet gas finder"
git branch -M main
git remote add origin https://github.com/<user>/opinet-gas-finder.git
git push -u origin main
```

`.gitignore`에서 `.env`, `data/`, `build/`, `dist/`, `.venv/`를 제외합니다. 푸시하기 전에 `git status`로 **`.env` 파일이 없는지** 꼭 확인하세요.

## 보안

- `.env`는 커밋하지 마세요. 코드에는 자리표시자 `YOUR_OPINET_API_KEY`만 있습니다.
- 키를 `.exe`에 포함하면(위의 시크릿 방식) 파일을 받은 사람이 키를 볼 수 있습니다. 공개 배포 시에는 각자 `.exe` 옆에 자신의 `.env`를 두는 방식을 권장합니다.
