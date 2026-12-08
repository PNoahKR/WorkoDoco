# POP3S 메일 수집 MVP

그룹웨어의 테스트 메일함에서 수신 메일을 가져와 SQLite에 본문과 요약을 저장한다. 계정별 POP3 UIDL을 저장 키로 사용하므로 같은 메일을 다시 조회해도 새 레코드가 추가되지 않는다. 요약은 제목과 본문에서 요청·기한 관련 문장 최대 세 개를 골라 만든다. 요약을 위해 외부 모델에 메일을 보내지 않는다.

## 로컬 데모

Windows에서는 프로젝트 폴더에서 `mail-agent.cmd`를 실행한다. 이 PC에는 프로젝트 전용 Python을 `.mail-agent\python\python.exe`에 배치했다. 실행 파일은 이 경로를 사용하므로 Windows의 `python` 명령 설정과 무관하게 동작한다. 다른 PC에서는 사용 가능한 Codex 내장 Python 또는 설치된 Python 3.11 이상을 찾는다. 별도 패키지 설치는 필요 없다.

```powershell
.\mail-agent.cmd demo
.\mail-agent.cmd list --account demo
```

다른 Python 실행 파일을 사용하려면 현재 PowerShell에서 전체 경로를 지정한다.

```powershell
$env:MAIL_AGENT_PYTHON = 'C:\path\to\python.exe'
.\mail-agent.cmd demo
```

빈 DB에서 데모를 시작하면 첫 수집은 `saved: 1`, 같은 메일의 두 번째 수집은 `saved: 0, duplicates: 1`이다. 데모는 메모리의 샘플 메일을 실제 수집과 같은 파싱·저장 경로에 전달한다. 기본 DB 위치는 `.mail-agent/mail.sqlite3`이며, 실행할 때 `--db <경로>`를 하위 명령 앞에 넣어 변경할 수 있다.

## 그룹웨어 테스트 계정

그룹웨어 관리자에게 POP3S 서버 주소, 포트, USER/PASS 인증 허용 여부, UIDL 지원 여부와 수집 후 서버 원본 보관 정책을 확인한다. **최초 `sync`는 POP3로 조회 가능한 메일을 모두 처리하므로 수집 검증은 새 테스트 계정에서 시작한다.**

`mail_agent.local.toml`의 `[pop3]`에 서버 주소와 계정을 입력한다. 파일이 없으면 `mail_agent.example.toml`을 복사해 만든다. 기본 포트는 995이며 그룹웨어 안내에 맞춘다.

```toml
[pop3]
host = "pop.example.com"
port = 995
username = "test@example.com"
```

먼저 `check`로 TLS 연결, 로그인과 UIDL 조회를 확인한다. 이 명령은 보이는 메일 수만 출력하며 본문을 가져오거나 SQLite에 기록하지 않는다. 이어서 `sync`를 실행하면 실제 메일을 저장하고 요약한다.

```powershell
.\mail-agent.cmd check
.\mail-agent.cmd sync
.\mail-agent.cmd sync
.\mail-agent.cmd list --limit 5
```

비밀번호는 대화형 PowerShell에서 숨김 입력으로 받는다. 비대화형 실행은 환경 변수 `POP3_PASSWORD`를 사용한다. 사내 CA가 필요하면 `[pop3]`의 `ca_file`에 관리자가 제공한 PEM 파일의 절대 경로를 적는다. 기존 환경 변수(`POP3_HOST`, `POP3_PORT`, `POP3_USER`, `POP3_CA_FILE`, `POP3_RECEIVED_BY`)도 지원하며, 같은 항목이 있으면 환경 변수가 우선한다. 다른 파일을 지정하려면 `--config <경로>`를 하위 명령 앞에 둔다.

다른 메일이 들어오지 않았다면 두 번째 수집의 `saved`는 0이어야 한다. 수집 뒤 테스트 메일이 그룹웨어 웹메일에도 남아 있는지 확인한다. 최초 `run`은 이미 저장된 메일을 알림 대상에서 제외하므로, 메신저까지 확인할 때는 워커를 시작한 뒤 새 테스트 메일을 보낸다.

수집기는 POP3S로 한 번 접속해 UIDL 목록을 읽고 새 메일만 가져온다. 제목, 발신자, 메일 식별자, 날짜 헤더와 감지 시각을 저장하고, 본문·원본·요약을 SQLite의 별도 필드로 관리한다.

| 필드 | 내용 |
| --- | --- |
| `body` | MIME에서 추출한 텍스트 본문. HTML 메일은 텍스트로 변환한다. |
| `raw_message` | POP3에서 받은 원본 MIME 바이트. 헤더, HTML과 첨부파일을 포함한다. |
| `summary` | 서명과 전화번호를 걸러낸 발췌 요약. 전달 메일은 본문의 전달 구간이나 첨부된 메일의 본문에서 요청과 기한을 우선 뽑는다. 일반 첨부파일의 내용은 요약하지 않는다. |

원본 MIME을 보관하기 전의 레코드는 `body`와 `summary`가 있고 `raw_message`는 비어 있다. `list`의 `has_original`로 확인할 수 있다. SQLite 파일에는 사내 메일 원본과 첨부파일이 포함될 수 있으므로 회사 데이터 보관 정책에 맞는 위치에 둔다.

### 기존 DB 요약 갱신

같은 SQLite DB에 저장된 본문 또는 원본으로 요약만 계산한다. POP3 접속, 재다운로드, 메신저 발송 없이 실행된다.

```powershell
.\mail-agent.cmd --db .\.mail-agent\groupware-test.sqlite3 refresh-summaries
```

[Python POP3 클라이언트](https://docs.python.org/3/library/poplib.html) · [Python MIME 파서](https://docs.python.org/3/library/email.parser.html)

## 메일과 사내 문서 검색

검색과 출처 확인은 카카오톡 자동 발송과 별도로 실행한다. 기본 검색 DB는 `.mail-agent\groupware-test.sqlite3`이며 읽기 전용으로 연다. 다른 DB를 쓰려면 `--db`를 명령 앞에 둔다.

```powershell
.\mail-agent.cmd search '검수자료 제출에 필요한 양식을 찾아줘' --docs 'C:\회사문서\업무자료'
```

매번 문서 경로를 입력하는 대신 `mail_agent.local.toml`에 다음을 추가할 수 있다. 문서 폴더를 지정하지 않으면 저장된 메일을 검색한다.

```toml
[rag]
documents_dir = 'C:\회사문서\업무자료'
```

결과에는 관련 구절과 출처가 표시된다. 메일은 제목, 발신자, 날짜, DB 경로와 메일 번호를, 문서는 파일 경로와 본문 구간 또는 PDF 페이지를 표시한다. 추출한 본문이 같으면 문서 결과 한 건에 **같은 내용**으로 원본 경로를 모두 표시한다. 페이지와 구간은 첫 번째 경로의 위치다. 예를 들어 검색에서 인용된 메일 번호가 42라면 아래 명령으로 저장된 본문을 확인할 수 있다.

```powershell
.\mail-agent.cmd show-mail 42
```

문서 폴더는 하위 폴더까지 검색한다. TXT, Markdown, DOCX는 바로 읽는다. 이 PC의 프로젝트 전용 Python에는 PDFium 추출기를 배치해 텍스트 PDF의 본문과 페이지를 검색할 수 있다. 다른 환경에서는 `pypdfium2`, `pypdf`, PATH에 있는 `pdftotext` 중 하나를 사용한다. 이미지로만 된 스캔 PDF에는 OCR이 필요하다. 파싱할 수 없는 문서는 제외 목록에 표시한다.

SQLite FTS5로 키워드와 한국어 부분어를 찾고 원문 발췌를 보여준다. 문서나 가이드를 찾는 질의에서는 파일명이 주요 검색어와 일치하는 문서를 우선 표시한다. 첫 검색에서 `.mail-agent\search\`에 메일 DB와 문서 폴더 조합별 검색 인덱스를 만든다. 이후 같은 조합으로 검색하면 새 메일과 새 파일, 크기나 수정 시각 등 파일 정보가 바뀐 문서를 반영한다. 삭제된 원본 경로는 해당 조합의 검색 결과에서 제거한다. 인덱스에 검색 가능한 본문이 포함되므로 원본과 같은 기준으로 보관한다. 아직 로컬 DB에 저장되지 않은 메일은 `sync`나 자동 수집 후 검색할 수 있다. [SQLite FTS5 문서](https://www.sqlite.org/fts5.html)

## 평일 메신저 알림

### 카카오톡 나와의 채팅 설정

1. [카카오디벨로퍼스 앱 관리](https://developers.kakao.com/console/app)에서 앱을 만들고 카카오 로그인을 활성화한다. **동의항목**에서 **카카오톡 메시지 전송**(`talk_message`)을 설정한다.
2. **앱 → 플랫폼 키 → REST API 키**에 로그인 리다이렉트 URI `http://localhost:8765/kakao/callback`을 등록한다. 같은 화면에서 REST API 키와 활성화된 클라이언트 시크릿을 확인한다.
3. **앱 → 제품 링크 관리 → 웹 도메인**에 메시지 버튼이 열 주소의 도메인을 등록하고 로컬 설정 파일에 입력한다. 아래 주소는 테스트 버튼 링크의 예시다. [카카오 로그인 설정](https://developers.kakao.com/docs/ko/kakaologin/prerequisite) · [카카오톡 메시지 설정 및 발송](https://developers.kakao.com/docs/ko/kakaotalk-message/rest-api)

```toml
[messenger]
provider = "kakao"

[kakao]
rest_api_key = "<REST API 키>"
client_secret = "<활성화된 클라이언트 시크릿>"
link_url = "https://developers.kakao.com"
```

기존 `[messenger]` 절이 있다면 그 절을 수정한다. 클라이언트 시크릿을 쓰는 앱은 실제 값을 넣거나 `KAKAO_CLIENT_SECRET`으로 지정한다.

```powershell
.\mail-agent.cmd kakao-connect
```

PowerShell에 출력된 링크를 같은 PC의 브라우저에서 열고, 메시지를 받을 카카오 계정으로 로그인해 동의한다. 연결이 성공하면 `kakao_connected: true`가 출력된다. 발급된 토큰은 프로젝트의 `.mail-agent\kakao-auth.sqlite3`에 저장하고 필요할 때 갱신한다. 권한이 철회되거나 갱신 토큰이 만료되면 `kakao-connect`를 다시 실행한다.

아래의 한 통 테스트에서는 이전에 사용하지 않은 제목과 가상 업무 내용으로 진행한다. 카카오톡 텍스트 메시지는 최대 200자로 표시하며 아침 묶음은 최대 두 통씩 나눠 보낸다. [카카오톡 텍스트 템플릿](https://developers.kakao.com/docs/ko/message-template/default#text)

### FLOW와 Slack 설정

FLOW 관리자가 개발자 포털에서 봇과 웹훅을 만든다. 테스트 채팅방의 연동 코드를 복사해 웹훅 동작을 **채팅**으로 설정한다. 발급된 URL의 서비스 구분은 커스텀 연동용 `/service`를 사용한다. 회사에서 관리하는 테스트 채팅방이나 받는 사람을 지정할 수 있는 알림봇 API를 우선 검토한다.

```toml
[messenger]
webhook_url = "https://api.flow.team/webhook/<hookId>/service"
flow_webhook_token = "<FLOW 웹훅 관리 화면에서 복사한 토큰>"
```

토큰은 로컬 설정에 보관하거나 `FLOW_WEBHOOK_TOKEN` 환경 변수로 설정한다. 에이전트는 FLOW 커스텀 웹훅에 `x-flow-webhook-token` 헤더를 추가한다. [FLOW 공식 웹훅 가이드](https://api.flow.team/docs/webhook)

Slack은 워크스페이스에 설치한 앱의 Incoming Webhook을 테스트용 비공개 채널에 연결하고 URL만 `webhook_url`에 지정한다. 개인 워크스페이스에서는 회사 정보가 없는 샘플로 테스트한다. [Slack 공식 Incoming Webhooks 가이드](https://docs.slack.dev/messaging/sending-messages-using-incoming-webhooks)

### 실제 메신저에 테스트 메일 한 통 보내기

1. 카카오톡은 위 절에 따라 연결한다. FLOW나 Slack은 `mail_agent.local.toml`의 `[messenger]`에서 테스트 대화용 `webhook_url`을 지정한다. 환경 변수 `MESSENGER_WEBHOOK_URL`이 있으면 그 값이 우선한다.
2. 연동한 그룹웨어 계정으로 **기존에 쓴 적 없는 고유 제목**의 메일을 한 통 보낸다. 예시 제목은 아래처럼 사용한다.
3. 기존 DB에 새 메일을 수집한 뒤, 한국 시간 평일 08:00~19:00에 같은 제목으로 테스트 발송한다. 이 테스트 동안 일반 `run` 워커는 실행하지 않는다.

```powershell
$testSubject = '[메일에이전트 테스트] 2026-12-08 A1'
.\mail-agent.cmd --db .\.mail-agent\groupware-test.sqlite3 sync
.\mail-agent.cmd --db .\.mail-agent\groupware-test.sqlite3 test-notification --subject $testSubject
```

`sync`는 새 메일을 DB에 수집한다. `test-notification`은 설정한 계정의 저장 메일에서 제목이 정확히 일치하고 원본 MIME이 있는 메일 한 통의 요약만 보낸다. 일반 알림 대기열은 사용하지 않는다. 성공하면 `sent: 1`을 반환하고, 같은 메일의 테스트 발송을 다시 실행하면 `already_sent: true`로 표시한다. 이 명령은 업무시간 밖에 실행하면 발송을 예약하는 대신 오류를 표시한다.

### 자동 발송

이 프로젝트에서 확인한 그룹웨어 DB로 카카오톡 자동 발송을 시작하려면 PowerShell에서 아래 명령을 실행하고 POP3 비밀번호를 숨김 입력으로 입력한다.

```powershell
.\start-kakao.cmd
```

최초 시작 때 DB에 저장된 메일과 POP3 서버에 이미 보이는 메일을 발송 대상에서 제외한다. POP3 UIDL 목록을 SQLite에 기록한 뒤 수집·발송을 시작하므로, 토큰이나 메일 본문을 기준선 로그에 출력하지 않는다. 이 기준선은 재시작해도 유지된다. PC 절전이나 프로그램 종료로 중단된 동안의 메일은 다음 실행에서 처리한다. 08:00 발송을 위해서는 PC와 실행 창이 그 시각에 켜져 있어야 한다. 종료는 Ctrl+C다.

KakaoTalk 발송은 한국 시간 평일 08:00부터 19:00 전까지 한다. 업무시간에 받은 메일은 개별 발송하고, 그 외 메일은 다음 평일 08:00부터 묶어 보낸다. POP3는 기본 120초마다 수집하고, 수신 시각을 확인할 수 없는 메일에는 최초 감지 시각을 쓴다.

위 POP3 설정과 대상 메신저 설정을 완료한 뒤 실행한다. 웹훅 방식에서는 환경 변수나 로컬 설정 파일에 URL을 지정한다.

```powershell
.\mail-agent.cmd run --poll-seconds 120
```

- 메일은 밤과 주말에도 수집한다. 한국 시간 월~금 **08:00 이상 19:00 미만**에 메일 요약을 개별 발송한다. 업무시간 밖에 도착한 메일은 다음 평일 08:00부터 묶어 발송하며, 10건을 초과하면 여러 메시지로 나눈다. 공휴일 설정은 평일 판정에 포함되지 않는다.
- POP3는 수신 시각을 별도 필드로 제공하지 않는다. 메일 관리자가 확인해 준 최상단 Received 헤더의 수신 서버 이름을 `POP3_RECEIVED_BY`에 설정하면 해당 헤더의 수신 시각을 사용한다. 그 외에는 워커가 처음 감지한 시각을 사용하므로, 업무시간 경계에 늦게 감지한 메일은 감지 시각 기준으로 분류될 수 있다.
- 최초 `run` 시작 전 같은 DB에 이미 저장된 메일은 알림 대상에서 제외된다. 아직 수집한 적이 없는 메일함에서는 POP3가 노출하는 기존 메일도 새로 저장되고 알림 대상이 되므로 새 테스트 계정으로 시작한다.
- 수집과 발송은 따로 진행된다. 요약과 발송 상태를 SQLite에 기록하므로 재시작 뒤에도 미발송 건을 이어서 처리한다. 네트워크 오류, HTTP 408·429·5xx는 업무시간에 재시도한다. 그 외의 오류는 영구 실패로 기록한다.

웹훅은 `POST` 요청의 JSON 본문 `{"text":"메일 요약"}`과 `Idempotency-Key` 헤더를 받는다. 사내 메신저의 형식이 다르면 회사 내부의 변환 웹훅을 연결한다. 수신 측에서 이 키로 중복을 제거하면 응답 유실 후 재시도도 중복 발송을 방지할 수 있다. 사내 CA가 필요하면 PEM 파일 경로를 `MESSENGER_CA_FILE`에 설정한다. 테스트가 끝나면 Ctrl+C로 워커를 종료한다.
