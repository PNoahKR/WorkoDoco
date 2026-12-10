# Ollama AI 미리보기 검증

2026-12-11에 Windows에서 로컬 Ollama와 `qwen3.5:2b`로 기본 데모 메일과 가상 DR 전달 메일을 검증했다. 사용자가 실행한 `.mail-agent/preview-demo.sqlite3`의 데모 메일도 수정 후 다시 확인했다. 전체 회귀 테스트 56개가 통과했다. 회사 메일과 카카오톡 발송은 사용하지 않았다.

첫 실측에서 모델이 “한국 시간”을 “한국시간”으로 바꿔 원문 검증에 실패했고, 자유롭게 쓴 요약에서는 지원 범위와 기한을 다르게 표현했다. Ollama가 요약에 사용할 핵심 문장과 일정·조건을 가림 처리된 본문의 줄 중에서 선택하도록 수정했다. WorkoDoco는 허용된 원문 줄만 받아 미리보기에 표시한다.

| 실제 모델 확인 항목 | 결과 |
| --- | --- |
| 기본 데모 메일 | “검수 체크리스트와 테스트 결과표를 준비해 주세요.”가 핵심 문장과 원문 근거에 표시됐다. 기한은 “금요일 15시까지”로 유지됐다. |
| DR 전환의 요약과 근거 | “DR 전환 작업을 진행합니다.”가 핵심 문장과 원문 근거에 표시됐다. |
| DR 전환 일정 및 지원 조건 | “한국 시간 12/10 01:00~05:00”과 “서비스 정지 및 시작 중 문제가 생길 때만 지원해 주세요.”가 원문대로 표시됐다. |
| 실제 연결 오류 | Ollama는 켜 둔 채 연결을 받지 않는 로컬 포트를 지정했다. 복귀 안내가 표시됐고, 미리보기 본문은 `--ai` 없는 실행과 동일했다. |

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
