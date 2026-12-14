# WorkoDoco

WorkoDoco는 그룹웨어 메일을 POP3S로 수집해 SQLite에 저장하고, 요청과 기한이 담긴 문장을 추려 메신저로 보냅니다. 저장한 메일과 로컬 문서는 CLI에서 검색할 수 있으며, 결과에 원문 위치가 표시됩니다. 기본 요약은 규칙 기반이며, 카카오톡 미리보기에서는 AI 요약을 선택할 수 있습니다. 관련 문서와 다음 조치를 알림에 자동으로 첨부하는 기능은 [후속 계획](docs/roadmap.md)에 정리했습니다.

## 샘플 메일로 시작하기

Python 3.11 이상이 필요합니다. 검색에는 Python에 연결된 SQLite의 FTS5가 필요합니다. 프로젝트 루트에서 실행하세요.

```sh
./mail-agent demo
./mail-agent list --account demo
```

새 DB에서 첫 번째 수집은 `saved: 1`, 같은 메일을 다시 수집하면 `saved: 0, duplicates: 1`이 표시됩니다. 이 데모는 내장 샘플을 사용합니다.

macOS 또는 Linux에서 기본 `python3`가 3.11보다 낮으면 `uv`가 관리하는 설치된 Python을 찾습니다. 다른 Python을 사용하려면 실행 파일을 지정하세요.

```sh
MAIL_AGENT_PYTHON="$(command -v python3.13)" ./mail-agent demo
```

Windows Git Bash에서도 `./mail-agent`를 사용할 수 있습니다. 프로젝트에 `.mail-agent/python/python.exe`가 있으면 런처가 그 실행 파일을 찾습니다.

Windows PowerShell에서는 아래처럼 실행하세요. 이후 예제에서도 `./mail-agent`를 `.\mail-agent.cmd`로 바꾸면 됩니다.

```powershell
.\mail-agent.cmd demo
```

설정 파일과 기본 DB, 검색 인덱스, 카카오 토큰 경로는 명령을 실행한 폴더를 기준으로 해석됩니다. 기존 Windows DB를 옮길 경우 워커를 종료하고 SQLite DB를 복사하세요. 같은 이름의 `-wal` 파일이 남아 있다면 DB와 함께 복사하세요. macOS 또는 Linux에서도 `--db`로 해당 DB를 지정할 수 있습니다.

## 그룹웨어 계정 연결하기

그룹웨어 관리자에게 POP3S 주소, 포트, USER/PASS 인증과 UIDL 지원 여부를 확인하세요. 첫 `sync`는 POP3로 조회 가능한 기존 메일을 모두 처리하므로 테스트 계정으로 시작하세요.

처음 설정할 때는 프로젝트 루트에서 [TOML 예제](mail_agent.example.toml)를 `mail_agent.local.toml`로 한 번 복사하세요.

Windows PowerShell에서 실행합니다.

```powershell
Copy-Item mail_agent.example.toml mail_agent.local.toml
```

macOS, Linux, Git Bash에서 실행합니다.

```sh
cp mail_agent.example.toml mail_agent.local.toml
```

`mail_agent.local.toml`의 `[pop3]`에 서버 주소와 본인의 계정을 입력하세요. 기본 포트는 995입니다. 사내 인증서가 필요한 경우 `ca_file`에 PEM 파일의 절대 경로를 입력하세요. 비밀번호를 따로 설정하지 않았다면 `check`, `sync`, `run`이 터미널에서 `POP3 비밀번호:` 프롬프트를 표시합니다. `.env`는 [무인 실행](#무인-실행에서-pop3-비밀번호-공급하기)이나 [OpenAI API 미리보기](#openai-api-미리보기)를 사용할 때 설정할 수 있습니다.

```sh
./mail-agent check
./mail-agent --db .mail-agent/groupware-test.sqlite3 sync
./mail-agent --db .mail-agent/groupware-test.sqlite3 list --limit 5
```

`check`는 TLS 연결과 로그인, UIDL 조회를 확인합니다. `sync`는 메일을 가져오고, 계정과 UIDL로 중복을 걸러냅니다. 설정 파일은 `--config`로 지정할 수 있고, 환경 변수는 TOML 설정에 우선합니다. 전역 옵션인 `--db`와 `--config`는 하위 명령 앞에 입력하세요.

저장된 메일을 다시 요약하려면 같은 DB에 `refresh-summaries`를 실행하세요. SQLite에는 수집한 메일의 원본 MIME과 첨부파일이 들어갈 수 있으니 사내 보관 정책에 맞는 위치에 저장하세요.

동료에게 전달할 때는 소스 코드, `mail_agent.example.toml`, README를 공유하세요. 실제 `.env`, `mail_agent.local.toml`, `.mail-agent/`에 저장된 메일과 카카오 인증 데이터는 전달물에서 제외하세요. 받는 사람이 [카카오톡 연결](#카카오톡-나와의-채팅)을 직접 진행합니다.

## 메일과 문서 검색하기

```sh
./mail-agent --db .mail-agent/groupware-test.sqlite3 search '검수자료 제출 양식' --docs '/path/to/업무자료'
./mail-agent --db .mail-agent/groupware-test.sqlite3 show-mail 42
```

`42`는 검색 결과에 나온 메일 번호로 바꾸세요. 문서 폴더를 자주 사용하면 로컬 설정의 `[rag]`에 `documents_dir`를 지정하세요. 폴더 설정을 생략하면 저장된 메일만 검색합니다. `search`와 `show-mail`의 기본 DB는 `.mail-agent/groupware-test.sqlite3`이고, `demo`, `sync`, `list` 등의 기본 DB는 `.mail-agent/mail.sqlite3`입니다.

검색은 하위 폴더의 TXT, Markdown, DOCX를 읽습니다. 텍스트 PDF를 검색하려면 Python 환경에 `pypdfium2` 또는 `pypdf`를 설치하거나, Poppler의 `pdftotext`를 PATH에 추가하세요. 스캔 PDF에는 별도 OCR이 필요합니다. 검색 인덱스는 `.mail-agent/search/`에 저장되며, 원문의 검색 가능한 텍스트를 포함합니다.

## 메일별 업무 알림 미리보기

`list` 결과의 `id`에 표시된 메일 번호를 지정하세요.

```sh
./mail-agent --db .mail-agent/groupware-test.sqlite3 preview 42 --docs '/path/to/업무자료'
```

메일 요약, 요청 문장, 명시된 담당자와 기한을 표시합니다. 기한은 원문의 표현을 유지합니다. 문서 후보는 개별 요청의 핵심 표현을 문서 본문에서 확인할 수 있을 때 표시합니다. 파일명만 일치하거나 서로 다른 요청의 표현을 섞은 경우에는 후보에서 제외합니다. 각 후보에 파일 경로, 인용 구절, 페이지 또는 본문 구간을 붙입니다. 기본 표시 개수는 3개이고 `--limit`으로 바꿀 수 있습니다.

`--docs`를 생략하면 `[rag].documents_dir`을 사용합니다. 문서 폴더 설정이 없어도 업무 항목은 확인할 수 있습니다. 미리보기는 메일 DB를 읽기 전용으로 열고, 문서 폴더가 있으면 검색 인덱스를 갱신합니다. 메신저 연결 없이 실행할 수 있습니다.

`--kakao`를 추가하면 보낸 사람, 제목, 핵심 내용과 메일 번호를 담은 카카오톡 알림 문구와 글자 수를 확인할 수 있습니다. 내용에 이미 적힌 기한은 반복하지 않습니다.

```powershell
.\mail-agent.cmd preview 42 --docs 'C:\회사문서\업무자료' --kakao
```

메시지 본문은 최대 200자입니다. 여유가 있으면 근거가 있는 첫 문서의 이름과 페이지 또는 본문 구간을 표시하고, 전체 경로와 근거 구절은 터미널의 출처 상세에 따로 표시합니다. 이 명령은 카카오톡으로 발송하지 않습니다.

새 메일은 수집할 때 같은 SQLite DB의 `message_work`에 업무 항목을 저장합니다. 요청은 본문에서 발췌한 문장이고, 담당자와 기한은 각각 명시된 값과 근거 문장을 저장합니다. 원문에 값이 없거나 미정이면 빈 배열로 저장합니다. 미리보기는 저장된 결과를 읽고, 이전 DB에서 저장된 결과가 없는 메일은 화면에 표시할 때 추출합니다.

이전에 수집한 메일의 업무 항목을 저장하려면 아래 명령을 실행하세요. 저장된 본문과 가능한 경우 전달 메일 원본을 사용합니다.

```powershell
.\mail-agent.cmd --db .mail-agent/groupware-test.sqlite3 refresh-work
```

### AI 요약과 기존 알림 비교하기

`preview --kakao --ai`는 AI 발췌와 원문 근거를 기존 미리보기와 함께 표시합니다. 모델 응답을 사용할 수 없으면 기존 미리보기를 표시합니다. 카카오톡 발송에도 로컬 AI를 사용하려면 아래 업무 브리핑을 켜세요.

모델에는 메일 본문에서 고른 구절을 전달하며 URL, 이메일 주소와 인식한 접속 코드는 가립니다. 일반 첨부파일, 메일 헤더, 검색 문서는 모델 입력에서 제외합니다.

#### Ollama 로컬 미리보기

[Ollama를 설치](https://docs.ollama.com/windows)하고 실행한 뒤 `ollama pull qwen3.5:2b`로 모델을 받으세요. 회사 메일을 사용하기 전에는 [Ollama의 클라우드 기능을 끄고](https://docs.ollama.com/faq#how-do-i-disable-ollamas-cloud-features) Ollama를 재시작하세요.

`mail_agent.local.toml`에 다음 항목을 추가하세요. `model`과 `port`는 아래 값이 기본입니다. Ollama 미리보기는 `127.0.0.1`의 지정 포트에 연결하며 API 키 없이 실행합니다. 실행 환경 변수 `MAIL_AI_PROVIDER`, `OLLAMA_MODEL`, `OLLAMA_PORT`로 해당 설정을 덮어쓸 수 있습니다.

```toml
[ai]
provider = "ollama"
model = "qwen3.5:2b"
port = 11434
```

Ollama는 본문에서 요약에 쓸 핵심 문장과 일정·지원 조건을 선택합니다. WorkoDoco는 선택된 원문 구절을 미리보기에 표시합니다.

Windows에서 가상 메일을 만들고 요약을 비교할 수 있습니다. 전달 메일의 일정과 지원 조건을 확인하는 절차는 [Ollama 미리보기 검증 기록](docs/ai-preview-validation.md)에 있습니다.

```powershell
.\mail-agent.cmd --db .mail-agent/preview-demo.sqlite3 demo
.\mail-agent.cmd --db .mail-agent/preview-demo.sqlite3 preview 1 --kakao --ai
```

#### Ollama 업무 브리핑

업무 브리핑은 메일의 핵심을 짧은 문장으로 정리하고, 원문에 명시된 요청과 기한을 함께 표시합니다. 담당자가 확인되지 않은 요청은 카드에 `담당 확인`으로 표시합니다. 최근 같은 계정에서 보낸 사람·제목·본문이 같은 메일은 앞선 메일 번호를 표시합니다. 메일 원문과 두 메일의 조회 번호는 각각 유지합니다.

```powershell
.\mail-agent.cmd preview 42 --work-brief
.\mail-agent.cmd preview 42 --kakao --work-brief
```

첫 명령은 터미널에서 전체 요약과 원문 근거를 보여 줍니다. 두 번째는 200자 카카오톡 카드와 원문 근거를 터미널에 함께 표시합니다. 두 명령 모두 발송 없이 실행합니다.

단건 자동 알림과 테스트 발송에도 같은 브리핑을 쓰려면 `mail_agent.local.toml`의 `[ai]`에 `kakao_brief = true`를 추가하고 워커를 다시 시작하세요. `provider = "ollama"`가 필요합니다. 모델을 쓸 수 없거나 응답이 검증을 통과하지 못하면 기존 카드로 발송합니다. 아침 묶음은 제목·핵심·메일 번호 형식을 사용합니다.

#### OpenAI API 미리보기

`[ai]`의 `provider`를 생략하거나 `"openai"`로 지정하면 기존 OpenAI 설정을 사용합니다. 프로젝트 루트에 `.env`가 없으면 [예시 파일](.env.example)을 복사하고 `OPENAI_API_KEY=` 뒤에 실제 키를 입력하세요. `.env`는 Git에서 제외됩니다.

`--ai`를 사용하면 현재 실행 폴더의 `.env`에서 `OPENAI_API_KEY`와 `OPENAI_MODEL`을 읽습니다. 이미 내보낸 환경 변수 값이 파일 값보다 우선합니다. 기본 모델은 `gpt-4o-mini`입니다. 다른 Structured Outputs 지원 모델을 쓰려면 `OPENAI_MODEL`을 설정하세요.

```sh
./mail-agent --db .mail-agent/preview-demo.sqlite3 demo
./mail-agent --db .mail-agent/preview-demo.sqlite3 preview 1 --kakao --ai
```

OpenAI 미리보기를 실행하면 가림 처리한 구절을 OpenAI API로 전송합니다. 처음에는 가상 메일로 결과를 확인하세요. 사내 메일을 시험하려면 조직의 외부 전송 기준에 맞는 메일을 사용하세요.

## 메일과 관련 문서를 업무 폴더에 저장하기

### 검색 폴더와 저장 폴더 지정하기

`mail_agent.local.toml`에서 `[rag].documents_dir`은 관련 문서를 검색할 폴더로, `[work].root`는 메일과 선택한 문서를 보관할 폴더로 지정하세요. Windows 경로는 아래처럼 작은따옴표로 감싸면 역슬래시를 그대로 쓸 수 있습니다.

```toml
[rag]
documents_dir = 'C:\업무자료'

[work]
root = 'D:\WorkoDoco\업무보관'
```

`[work].root`를 생략하면 `.mail-agent/work`에 저장합니다. 이번 실행에만 저장 위치를 바꾸려면 `save-work`에 `--work-root 'D:\다른보관폴더'`를 추가하세요. 저장 폴더는 현재 계정이 쓸 수 있고 하드 링크를 지원해야 합니다. 메일 본문과 문서 근거가 들어가므로 접근이 제한된 위치를 사용하세요.

### 메일과 선택한 문서 저장하기

`preview`로 관련 문서의 대표 경로를 확인한 뒤, 메일 번호와 업무 ID를 지정해 저장하세요. 업무 ID는 영문 또는 숫자로 시작하며 밑줄과 하이픈을 포함해 64자까지 사용할 수 있습니다.

```powershell
.\mail-agent.cmd preview 42
.\mail-agent.cmd save-work 42 QA-42 --copy 'C:\업무자료\검수 양식.docx'
```

위 설정에서 결과는 `D:\WorkoDoco\업무보관\work-QA-42\mail-42\`에 저장됩니다.

- `message.eml`은 첨부파일을 포함한 메일 원문이고, `message.txt`는 UTF-8 읽기용 사본입니다. 원문이 없는 이전 메일은 `message.txt`만 저장합니다.
- `documents/<SHA-256>/`에 `--copy`로 선택한 문서 사본이 저장됩니다.
- `references/`의 JSON에는 메일 번호, 원본 경로, SHA-256, 페이지 또는 본문 구간과 근거 구절이 들어갑니다.

출처만 저장하려면 `--reference`를 사용하세요. 두 옵션은 문서별로 반복할 수 있습니다. 문서를 선택하지 않고 실행하면 메일만 저장합니다. 다른 폴더에서 문서를 검색하려면 `--docs`로 이번 실행의 검색 위치를 지정하세요.

같은 명령을 다시 실행하면 동일한 파일을 재사용합니다. 원본 문서의 내용이 바뀌면 새 버전을 저장하고, 저장 폴더의 기존 파일이 예상과 다르면 기존 파일을 보존하고 오류를 표시합니다.

## 메신저 알림 보내기

### 카카오톡 나와의 채팅

1. 카카오디벨로퍼스 앱에서 카카오 로그인을 활성화하고 `talk_message` 동의항목을 설정하세요. [카카오 로그인 설정](https://developers.kakao.com/docs/ko/kakaologin/prerequisite)
2. 리다이렉트 URI `http://localhost:8765/kakao/callback`과 메시지 버튼의 웹 도메인을 등록하세요. [카카오톡 메시지 API](https://developers.kakao.com/docs/ko/kakaotalk-message/rest-api)
3. `mail_agent.local.toml`의 `[messenger]`에 `provider = "kakao"`를 지정하세요. `[kakao]`에는 `rest_api_key`와 `link_url`, 활성화된 경우 `client_secret`을 입력하세요.
4. `./mail-agent kakao-connect`를 실행한 뒤 터미널에 출력된 URL을 같은 컴퓨터의 브라우저에서 여세요. 연결이 성공하면 `.mail-agent/kakao-auth.sqlite3`에 토큰이 저장됩니다.

### FLOW 또는 Slack 웹훅

테스트 채팅방이나 채널에서 발급한 URL을 `[messenger]`의 `webhook_url`에 입력하고 `provider = "webhook"`을 지정하세요. FLOW 커스텀 웹훅에는 채팅 동작의 `/service` URL과 `flow_webhook_token`을 지정하세요. [FLOW 웹훅 가이드](https://api.flow.team/docs/webhook) · [Slack Incoming Webhooks 가이드](https://docs.slack.dev/messaging/sending-messages-using-incoming-webhooks)

### 테스트 발송과 자동 수집

한국 시간 평일 08:00 이상 19:00 미만에 테스트 계정으로 고유 제목의 가상 업무 메일을 보낸 뒤 실행하세요.

```sh
./mail-agent --db .mail-agent/groupware-test.sqlite3 sync
./mail-agent --db .mail-agent/groupware-test.sqlite3 test-notification --subject '[테스트] 검수자료 요청 A1'
```

`test-notification`은 제목이 정확히 일치하는 한 통을 발송합니다. 기존 메일을 제외하려면 테스트 메일을 보내기 전 `list --limit 1`로 확인한 마지막 메일의 `id`를 `--after-id`로 지정하세요. 자동 워커를 켜지 않고 테스트할 수 있습니다. 카카오톡은 `preview --kakao`와 동일한 형식을 사용합니다. 문서 후보를 포함하려면 테스트 명령에도 `--docs`를 지정하거나 `[rag].documents_dir`을 설정하세요.

주기 수집과 자동 알림을 시작하려면 아래 명령을 사용하세요.

```sh
./mail-agent --db .mail-agent/groupware-test.sqlite3 run --new-only
```

최초 `--new-only` 실행은 이미 저장된 메일과 그때 서버에 있던 메일을 알림에서 제외합니다. 카카오톡 업무 알림 형식을 처음 사용하는 자동 워커는 시작 시 이 기준을 한 번 갱신합니다. 기본 수집 간격은 120초입니다. 업무시간 중에는 개별 발송하고, 업무시간 밖에 받은 메일은 다음 평일 오전 8시부터 묶어 보냅니다. 카카오톡 아침 묶음에는 메일별 제목, 핵심, 메일 번호가 표시됩니다. 항목을 추가했을 때 줄바꿈을 포함해 200자를 넘으면 해당 항목을 통째로 다음 메시지에 보냅니다. 공휴일은 평일 판정에 반영하지 않습니다. `[pop3].received_by`에 신뢰할 수 있는 수신 서버를 설정하면 최상단 `Received` 헤더를 확인하며, 해당 시각을 쓸 수 없으면 최초 감지 시각을 사용합니다. 워커는 Ctrl+C로 종료합니다. Windows에서는 `start-kakao.cmd`로 실행할 수 있습니다. 이 때도 `--docs <폴더>`를 지정할 수 있습니다.

### 카카오톡 자동 발송에 Ollama 적용하기

`mail_agent.local.toml`의 기존 `[ai]`에 `provider = "ollama"`와 `auto_send = true`를 설정한 뒤 워커를 재시작하세요. 기본값은 `false`입니다. Ollama를 켜 두면 단건과 아침 묶음에 로컬 모델을 사용합니다. `kakao_brief`도 켜면 단건은 업무 브리핑을 먼저 시도하고, 사용할 수 없을 때 일반 Ollama 요약을 시도합니다.

터미널에 메일 번호와 함께 `Ollama 요약 적용` 또는 `Ollama 대신 규칙 기반 알림 사용`이 표시됩니다. 연결 실패, 잘못된 응답, 알림 한도 초과 시 규칙 기반 요약으로 보냅니다. 대기열에 이미 저장된 알림은 저장 당시의 메시지를 사용합니다.

### 자동 알림의 요약 방식 확인하기

워커를 재시작한 뒤, 같은 SQLite DB를 지정해 최근 자동 알림을 확인하세요.

```sh
./mail-agent --db .mail-agent/groupware-test.sqlite3 notification-history --limit 30
```

`summary_source`는 `ollama`(일반 요약), `ollama_work_brief`(업무 브리핑), `rules`(규칙 기반), `unknown`(이력 기능 도입 전) 중 하나입니다. `status`는 발송 상태입니다. 아침 묶음은 같은 알림 ID 아래 메일별 기록을 반환합니다. `--limit`은 메일 수입니다.

`fallback_reason`에는 `disabled`(설정 꺼짐), `connection_error`(연결 오류), `timeout`(시간 초과), `http_503` 같은 HTTP 상태, `invalid_response`(원문 검증 또는 응답 형식 오류), `message_too_long`(발송 한도 초과) 등이 표시됩니다. 발송용 문구와 요약 이력은 대기열에 함께 저장되며, 재시도 시 같은 기록을 사용합니다. 조회 명령은 DB를 읽기 전용으로 열고 메일 본문을 표시하지 않습니다.

### 무인 실행에서 POP3 비밀번호 공급하기

예약 작업이나 서비스에서 입력 없이 실행하려면 프로젝트 루트의 `.env`에 아래 값을 설정하세요. `.env`가 없다면 [예시 파일](.env.example)을 복사해서 만들 수 있습니다. 작업 디렉터리는 프로젝트 루트로 지정하세요.

```dotenv
POP3_PASSWORD="실제 POP3 비밀번호"
```

`check`, `sync`, `run`은 프로세스 환경 변수의 `POP3_PASSWORD`를 먼저 읽고, 없으면 `.env`에서 읽습니다. 두 곳 모두에 값이 없으면 대화형 터미널에서 비밀번호를 묻습니다. `.env`와 `mail_agent.local.toml`은 Git에서 제외됩니다.

카카오톡 발송 결과가 불명확하면 해당 알림은 수신 확인 대기로 남습니다. `notification-review list`로 확인 대기 알림을 찾고, 실제 수신 내역을 대조한 뒤 수신 완료 또는 재시도 여부를 기록하세요. [워커 운영과 SQLite 복구](docs/worker-recovery.md)

워커의 JSONL 로그는 `mail_agent.local.toml`의 `[logging]`에서 설정합니다. 기본값은 한국 시간 기준 매일 또는 파일당 10 MiB에 교체하고, gzip으로 압축해 DB별로 최대 30일, 500 MiB까지 보관합니다. [로그 롤링과 보관](docs/worker-recovery.md#로그-롤링과-보관)

## 개발과 테스트

```sh
python3 -m unittest discover -s tests -v
```

GitHub의 **CI**는 푸시와 풀 리퀘스트에서 Windows, macOS, Linux의 Python 3.11로 실행합니다. 각 작업은 전체 테스트를 돌리고, 해당 OS의 런처로 가상 메일 수집, 카카오톡 미리보기, `save-work`를 확인합니다. 회사 계정과 API 키 없이 실행합니다. [워크플로](.github/workflows/ci.yml)

| 위치 | 역할 |
| --- | --- |
| `mail_agent.py` | CLI, POP3S 수집과 SQLite 저장 |
| `mail_summary.py` | 요청과 기한 중심 발췌 요약 |
| `mail_search.py` | 문서 본문 추출, FTS5 색인과 검색 |
| `mail_export.py` | 메일 원문, 읽기용 사본, 문서 출처와 사본 저장 |
| `mail_notifications.py`, `mail_kakao.py` | 발송 대기열, 웹훅, 카카오 인증과 발송 |
| `tests/` | 단위 테스트 |
| `docs/` | 설계 문서와 [후속 계획](docs/roadmap.md) |
