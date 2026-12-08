# storytold-backup-bot

ArtCraft(`storytold`) GitHub 조직의 **전체 리포지토리(소스코드 + 전체 브랜치/태그)와 최신 릴리즈(모든 OS 설치 파일)**를 본인의 **비공개(Private) GitHub Organization**에 자동으로 백업하는 봇입니다.

## 주요 기능

- **전체 자동 감지**: 현재 `storytold`에 있는 93개 리포지토리뿐 아니라, 앞으로 새로 추가되는 앱도 자동으로 감지하여 Private 리포지토리로 생성·백업합니다.
- **최신 릴리즈 전체 OS 파일 백업**: 각 리포지토리의 최신 릴리즈 노트와 모든 OS 빌드 파일(`.msi`, `.exe`, `.dmg`, `.AppImage`, `.deb`, `.zip`, `SHA256SUMS` 등)을 복제합니다. (기존에 백업해 둔 과거 릴리즈는 삭제하지 않고 그대로 누적 보관합니다.)
- **원본 삭제 시 안전장치**: `storytold`가 내려가거나 비공개 전환·오류가 발생하면 즉시 중단되어 **마지막으로 정상 백업된 버전이 안전하게 보존**됩니다.
- **스마트 증분 백업**: 이미 최신 커밋 및 최신 릴리즈 애셋이 일치하는 리포지토리는 건너뛰므로 GitHub Actions 실행 시간을 크게 절약합니다.
- **크기 균형 병렬 배치**: 용량이 큰 저장소(`artcraft`, `vectorcraft` 등)를 여러 배치로 균등 분배하고, 각 저장소·파일 처리 직후 임시 디스크를 비워 Runner 용량 부족을 방지합니다.

---

## 설정 방법 (최초 1회, 약 5분)

### 1단계: 백업용 무료 GitHub Organization 생성
1. GitHub 우측 상단 `+` → **New organization** 클릭
2. **Create a free organization** 선택 (무료)
3. Organization 이름 입력 (예: `my-storytold-backup`) — 이 이름이 `TARGET_ORG`가 됩니다.
4. 소속 유형은 **My personal account** 선택 후 생성 완료

### 2단계: Personal Access Token(PAT) 발급
1. GitHub 우측 상단 프로필 → **Settings** → 좌측 하단 **Developer settings** → **Personal access tokens** → **Tokens (classic)** 클릭
2. **Generate new token (classic)** 선택
3. Expiration(만료 기간) 설정 (예: No expiration 또는 1년)
4. 권한 체크:
   - `repo` (전체 체크 — Private 리포지토리 생성 및 코드/릴리즈 업로드)
   - `workflow` (체크 — `.github/workflows/` 파일이 포함된 저장소 미러링 필수!)
   - `admin:org` → `write:org` (또는 `admin:org` 전체 체크 — Organization 내 리포지토리 생성)
5. 생성된 토큰(`ghp_...`)을 복사해 둡니다.

### 3단계: 이 백업 봇 리포지토리 생성 및 업로드
1. 방금 만든 Organization(또는 본인 개인 계정)에 제어용 리포지토리 생성 (예: `storytold-backup-bot`)
   - **Actions 무료 한도 팁**:
     - 백업되는 93개 리포지토리는 자동으로 **Private**으로 생성됩니다.
     - 이 제어용 봇 리포지토리도 **Private**으로 둘 수 있으며(주 1회 증분 백업 기준 무료 월 2,000분 내 충분), 만약 **Actions 실행 시간 제한 없이 무제한**으로 쓰고 싶다면 이 봇 리포지토리만 **Public**으로 두셔도 됩니다. (토큰과 조직명은 Secrets에 저장되므로 안전합니다.)
2. 이 폴더의 파일들을 생성한 리포지토리에 push 합니다:
   ```bash
   cd storytold-backup-bot
   git init
   git add .
   git commit -m "Initial storytold backup bot"
   git branch -M main
   git remote add origin https://github.com/<본인계정 또는 조직>/storytold-backup-bot.git
   git push -u origin main
   ```

### 4단계: GitHub Secrets 등록
봇 리포지토리의 **Settings** → **Secrets and variables** → **Actions** → **New repository secret**에서 아래 2개를 등록합니다.

| Secret 이름 | 값 |
| --- | --- |
| `TARGET_ORG` | 1단계에서 만든 백업용 Organization 이름 (예: `my-storytold-backup`) |
| `MIRROR_TOKEN` | 2단계에서 발급한 `ghp_...` 토큰 |

### 5단계: 첫 테스트 및 전체 백업 실행
1. 봇 리포지토리의 **Actions** 탭 → 좌측 **Mirror storytold Organization** → **Run workflow** 클릭
2. **권장 테스트**: 먼저 `only_repos`에 `craft-launcher`만 입력하고 실행해 Private 리포지토리와 최신 릴리즈 파일 49개가 잘 복제되는지 확인합니다.
3. 확인이 끝나면 `only_repos`를 비우고 **Run workflow**를 실행하면 93개 전체 리포지토리가 6개 배치로 병렬 백업됩니다.
4. 이후에는 **약 10일 간격(매월 2일·12일·22일 오전 4시 KST)**마다 변경된 리포지토리만 자동으로 증분 백업됩니다. (주기 변경은 `.github/workflows/mirror-storytold.yml`의 `cron` 수정)
