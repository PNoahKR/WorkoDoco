# Ollama AI 미리보기 검증

2026-12-11에 Windows에서 로컬 Ollama와 `qwen3.5:2b`로 기본 데모 메일과 가상 DR 전달 메일을 검증했다. 사용자가 실행한 `.mail-agent/preview-demo.sqlite3`의 데모 메일도 수정 후 다시 확인했다. 전체 회귀 테스트 56개가 통과했다. 회사 메일과 카카오톡 발송은 사용하지 않았다.

첫 실측에서 모델이 “한국 시간”을 “한국시간”으로 바꿔 원문 검증에 실패했고, 자유롭게 쓴 요약에서는 지원 범위와 기한을 다르게 표현했다. Ollama가 요약에 사용할 핵심 문장과 일정·조건을 가림 처리된 본문의 줄 중에서 선택하도록 수정했다. WorkoDoco는 허용된 원문 줄만 받아 미리보기에 표시한다.

| 실제 모델 확인 항목 | 결과 |
| --- | --- |
| 기본 데모 메일 | “검수 체크리스트와 테스트 결과표를 준비해 주세요.”가 핵심 문장과 원문 근거에 표시됐다. 기한은 “금요일 15시까지”로 유지됐다. |
| DR 전환의 요약과 근거 | “DR 전환 작업을 진행합니다.”가 핵심 문장과 원문 근거에 표시됐다. |
| DR 전환 일정 및 지원 조건 | “한국 시간 12/10 01:00~05:00”과 “서비스 정지 및 시작 중 문제가 생길 때만 지원해 주세요.”가 원문대로 표시됐다. |
| 실제 연결 오류 | Ollama는 켜 둔 채 연결을 받지 않는 로컬 포트를 지정했다. 복귀 안내가 표시됐고, 미리보기 본문은 `--ai` 없는 실행과 동일했다. |

## 실제 모델 추가 검증

2026-12-11에 Windows, Ollama `0.40.21`, `qwen3.5:2b` 모델 ID `0689d44085e0`에서 [가상 메일 세 통](../tests/fixtures/ollama-preview-cases.json)을 확인했다. 같은 가상 DB로 규칙 기반 미리보기와 AI 미리보기를 각각 실행했다.

### 수정 전

| 가상 메일 | 확인 기준 | 실제 AI 미리보기 및 판정 |
| --- | --- | --- |
| 1. 여러 줄에 나뉜 DR 전환 일정 | DR 전환 작업, 한국 시간 12월 15일 01:00~05:00, 장애 발생 시에만 지원 | 한국 시간, 시작 시각 `12월 15일 01:00`, 조건부 지원 문구는 표시했다. 종료 시각 `05:00`이 빠졌고, 요약과 근거에는 작업 내용 대신 `작업 일정: 한국 시간`이 표시됐다. **미통과.** |
| 2. 검색 서비스 작업 일정과 회신 기한 | 작업 일정과 회신 마감을 서로 다른 항목으로 표시 | `작업 일정: 12월 16일 02:00~04:00 (한국 시간)`과 `기한 · 12월 15일 17:00 (한국 시간)`이 함께 표시됐다. 작업 일정과 지원 조건은 Ollama에서 선택했고, 회신 기한은 기존 업무 항목에서 가져왔다. **통과.** |
| 3. 일정·조건이 없는 자료 게시 공지 | 개정본 게시 사실을 전달하고 일정·조건을 생략 | 일정·조건·확인 요청은 추가되지 않았다. 요약에는 개정본의 구성만 표시됐고, “업무 자료실에 검수 체크리스트 개정본을 게시했습니다.”라는 핵심 사실이 빠졌다. **일정·조건 검증 통과, 핵심 요약 미통과.** |

세 응답 모두 원문에 있는 줄을 사용했고 규칙 기반 미리보기로 돌아가지 않았다. 일정 후보가 한 줄씩 제공돼 시작과 종료를 함께 선택할 수 없었다. 공지는 게시 사실과 세부 설명이 모두 요약 후보여서 모델이 세부 설명을 골랐다.

### 수정 후

같은 Ollama 서버와 모델, 같은 가상 메일 DB로 `preview --kakao --ai`를 다시 실행했다. 인접한 시작·종료 줄과 주변의 일정 제목·시간대 줄은 원문의 순서대로 묶는다. 완전한 일정이 하나 확인되면 Ollama가 일정 필드를 비워도 전체를 표시한다. 별도 조치 요청이 없는 공지에서 게시·공개·업로드가 완료됐다는 문장이 확인되면 그 문장을 요약 근거로 사용한다.

| 가상 메일 | 실제 AI 미리보기 및 판정 |
| --- | --- |
| 1. 여러 줄 DR 일정 | “DR 전환 작업을 진행합니다.”가 요약과 근거에 표시됐다. `작업 일정: 한국 시간 시작: 12월 15일 01:00 종료: 12월 15일 05:00`과 문제 발생 시에만 지원한다는 조건이 함께 표시됐다. **통과.** |
| 2. 작업 일정과 회신 기한 | 한국 시간 12월 16일 02:00~04:00 작업 일정과 12월 15일 17:00 회신 기한이 구분돼 표시됐다. 점검 중 오류가 발생했을 때만 지원 요청을 받는다는 조건도 유지됐다. **통과.** |
| 3. 일정·조건 없는 공지 | “업무 자료실에 검수 체크리스트 개정본을 게시했습니다.”가 요약과 근거에 표시됐다. 일정·기한·지원 조건은 추가되지 않았다. **통과.** |

이 재검증의 여러 줄 일정에는 시작·종료 표기가 있었다. 표기 없이 시각만 나열한 일정은 검증 범위에 포함하지 않았다. 추가 회귀 테스트 두 개를 포함한 전체 테스트 58개가 통과했다.

### 가상 메일 세 통 재현

저장소 루트에서 아래 명령을 실행한다. 세 가상 메일을 별도 SQLite DB에 넣고, 기본 포트의 로컬 Ollama로 미리보기만 실행한다.

```powershell
$previewScratch = Join-Path .mail-agent ("ollama-cases-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $previewScratch | Out-Null
$previewDb = Join-Path $previewScratch "mail.sqlite3"
$previewConfig = Join-Path $previewScratch "preview.toml"
Set-Content -Encoding Ascii -Path $previewConfig -Value '[ai]', 'provider = "ollama"', 'model = "qwen3.5:2b"', 'port = 11434'
@'
from contextlib import closing
from email import policy
from email.message import EmailMessage
import json
from pathlib import Path
import sys
from mail_agent import DemoMailbox, open_db, sync_mailbox

cases = json.loads(Path("tests/fixtures/ollama-preview-cases.json").read_text(encoding="utf-8"))
with closing(open_db(Path(sys.argv[1]))) as db:
    for number, case in enumerate(cases, start=1):
        message = EmailMessage(policy=policy.SMTP)
        message["From"] = "Pilot QA <qa@example.invalid>"
        message["To"] = "Pilot Recipient <recipient@example.invalid>"
        message["Message-ID"] = f"<ollama-case-{number}@example.invalid>"
        message["Subject"] = case["subject"]
        message.set_content("\n".join(case["body"]))
        mailbox = DemoMailbox()
        mailbox.raw = message.as_bytes()
        sync_mailbox(db, mailbox, f"ollama-case-{number}")
'@ | .\.mail-agent\python\python.exe -X utf8 -B - $previewDb
foreach ($previewId in 1..3) {
    .\mail-agent.cmd --db $previewDb --config $previewConfig preview $previewId --kakao --ai
}
```

## 모의 응답 검증

| 확인 항목 | 가상 메일 및 모의 응답 결과 |
| --- | --- |
| 요약과 원문 근거 | 핵심 문장인 “DR 전환 작업을 진행합니다.”를 미리보기와 원문 근거에 표시했다. |
| 작업 일정 | 원문과 같은 “한국 시간 12/10 01:00~05:00”을 표시했다. 날짜를 12/11로 바꾼 모의 응답은 거부했다. |
| 지원 조건 | “서비스 정지 및 시작 중 문제가 생길 때만 지원해 주세요.”를 유지했다. 상시 대기로 바꾼 모의 응답은 거부했다. |
| 규칙 기반 복귀 | 연결 거부, HTTP 503, 잘못된 JSON, 원문에 없는 일정·조건에서 `--ai` 없이 실행했을 때와 동일한 본문을 출력했다. Ollama 서비스에 연결할 수 없는 상태에서 모의 응답 없이 실행했을 때도 같은 본문을 출력했다. |
| 미리보기 요청 범위 | `--ai`에서만 루프백 주소로 요청했다. 가상 참여코드는 모델 입력에서 빠졌고, OpenAI 키가 설정돼 있어도 Ollama 오류 시 OpenAI를 호출하지 않았다. |

## 회귀 테스트 재현

저장소 루트에서 실행한다. 테스트는 가상 메일을 임시 DB에 만들며 Ollama 서버를 모의 처리한다.

```powershell
.\.mail-agent\python\python.exe -X utf8 -B -m unittest discover -s tests -p test_mail_ai.py
```

## 실제 모델로 확인하는 절차

Ollama를 시작한 뒤 `ollama pull qwen3.5:2b`를 실행한다. 아래 명령은 회귀 테스트에 쓰인 전달 메일 한 통을 별도 SQLite DB에 기록하고, 기본 포트 11434에서 모델을 실행하는 Ollama에 미리보기를 요청한다.

```powershell
$previewScratch = Join-Path .mail-agent ("ollama-preview-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $previewScratch | Out-Null
$previewDb = Join-Path $previewScratch "mail.sqlite3"
$previewConfig = Join-Path $previewScratch "preview.toml"
Set-Content -Encoding Ascii -Path $previewConfig -Value '[ai]', 'provider = "ollama"'
.\.mail-agent\python\python.exe -X utf8 -B -c "import runpy, sys; from pathlib import Path; runpy.run_path('tests/test_mail_ai.py')['seed_dr_preview'](Path(sys.argv[1]))" $previewDb
.\mail-agent.cmd --db $previewDb --config $previewConfig preview 1 --kakao --ai
```

성공하면 “카카오톡 AI 미리보기”와 “AI 요약 원문 근거”가 표시된다. 요약이 DR 전환 지원을 뜻하는지, 근거가 전환 작업을 뒷받침하는 원문인지, 한국 시간 12월 10일 01:00~05:00 전체와 문제가 생겼을 때만 지원한다는 조건이 보존되는지 확인한다.

같은 명령에서 `--ai`를 빼고 규칙 기반 결과를 기록한다. Ollama를 종료하고 `--ai` 명령을 다시 실행해 복귀 안내와 같은 규칙 기반 결과가 나온다면 오류 경로도 확인한 것이다.
