# 워커 운영과 SQLite 복구

## 워커 로그에서 수집과 발송 추적하기

워커는 시작할 때와 파일을 교체할 때 터미널에 `워커 로그` 경로를 표시합니다. 파일명은 `worker-<DB 경로 해시>-<UTC 시각>-<임의 문자열>.jsonl` 형식입니다. 각 줄에 UTC 시각과 이벤트 하나를 기록합니다.

| 이벤트 | 확인할 정보 |
| --- | --- |
| `pop3_baseline`, `pop3_poll` | 수집 결과, 건수, 소요 시간(ms), 실패 시 오류 종류 |
| `mail_saved` | 새 메일 번호와 수집 주기의 `poll_id` |
| `summary_selected` | 메일 번호, 알림 ID, 실제 채택한 요약 방식과 대체 사유 |
| `send_attempt`, `send_result` | 알림 ID, 포함된 메일 번호, 시도 횟수, 발송 상태와 결과 코드. 발송 결과에는 소요 시간도 기록합니다. |

메일 번호로 `mail_saved`와 `summary_selected`를 찾고, `summary_selected`의 알림 ID로 발송 시도와 결과를 연결하세요. `mail_saved`의 `poll_id`로 해당 수집 결과를 찾을 수 있습니다. 발송 상태가 여러 번 기록되면 `attempt`로 재시도를 구분하세요. 결과 코드는 워커가 발송 어댑터에서 받은 값입니다. 통신 응답을 받지 못하면 `transport_error`가 기록됩니다.

로그에는 메일 제목·본문, 알림 문구, 메일 계정과 인증 정보를 기록하지 않습니다. 요약 및 발송 상태를 저장하는 SQLite DB는 [알림 이력 조회](../README.md#자동-알림의-요약-방식-확인하기)에서 확인할 수 있습니다.

## 로그 롤링과 보관

`mail_agent.local.toml`을 수정한 뒤 워커를 다시 시작하세요. 별도 설정 파일을 쓰면 `--config`로 지정한 파일을 수정하세요.

```toml
[logging]
enabled = true
directory = ".mail-agent/logs"
level = "INFO"
rotation = "daily"
max_size_mb = 10
retention_days = 30
max_total_size_mb = 500
compress = true
```

- `directory`는 실행 폴더 기준입니다. 생략하면 DB 옆의 `logs/`를 사용합니다. `enabled = false`이면 기록과 정리를 모두 중지합니다.
- `INFO`는 모든 이벤트를 기록합니다. `WARNING`은 요약 대체 사유가 있는 이벤트, 재시도 대기, 수신 확인 대기와 실패를 기록합니다. `ERROR`는 상태가 `failed`인 이벤트만 기록합니다.
- `daily`는 한국 시간 자정 이후 첫 기록에서 파일을 교체합니다. `size`는 날짜가 바뀌어도 같은 파일을 씁니다. 두 방식 모두 다음 줄을 쓰면 파일 한도를 넘을 때 새 파일을 만듭니다. 한 줄은 쪼개지 않습니다.
- `compress = true`이면 교체한 파일과 이전 실행의 마지막 파일을 gzip으로 압축합니다. macOS와 Linux에서는 `gzip -dc 파일경로.jsonl.gz`로 읽을 수 있습니다.
- 시작 시, 날짜 변경 후, 파일 교체 시, 용량 초과 시 이벤트를 처리하면서 정리합니다. 마지막 수정 후 30일이 지난 파일을 먼저 지웁니다. 현재 파일과 보관 파일의 합계가 500 MiB를 넘으면 30일 이내라도 오래된 파일부터 지웁니다. 용량 단위는 MiB(1,048,576바이트)입니다. 세 숫자는 양의 정수이며 전체 한도는 파일 한도 이상이어야 합니다.
- 한도는 같은 폴더에서 동일한 DB 경로로 만든 새 형식의 로그에만 적용합니다. 사용 중인 파일은 지우지 않습니다. 기존 형식의 로그, 다른 DB의 로그, SQLite 메일과 발송 이력은 정리 대상에서 제외합니다.

## 시작과 정지

프로젝트 루트에서 현재 운영에 사용할 SQLite 파일과 계정 설정을 확인하세요. 같은 메일함과 DB를 처리하는 워커는 한 개만 실행하세요. 터미널에서 시작한 워커는 `Ctrl+C`로 정지하고 프로세스가 종료될 때까지 기다리세요. 예약 작업이나 서비스로 실행했다면 서비스 관리자에서 중지하세요.

Windows PowerShell 실행 예시입니다. macOS와 Linux에서는 `.\mail-agent.cmd`를 `./mail-agent`로 바꾸세요.

```powershell
.\mail-agent.cmd --db .mail-agent/groupware-test.sqlite3 run --new-only
```

- 콘솔에 `POP3 수집에 실패했습니다`가 반복되면 같은 설정으로 `check`를 실행해 접속, 인증서, 로그인부터 확인하세요.
- 콘솔의 `재시도 대기`와 `영구 실패`는 발송 상태입니다. `notifications` 테이블의 `status`, `attempts`, `next_attempt`, `last_result`를 함께 확인하세요. `next_attempt`는 UTC 기반 Unix 초입니다. 발송 기록은 복구할 때 메일 원문과 함께 보존해야 합니다.

## 백업하고 다른 파일로 복원하기

1. 워커를 정지하고 마지막 발송 상태를 확인하세요. 특히 발송 서버가 수신을 승인했는지 불명확한 전송이 있다면 실제 수신 내역을 대조하세요.
2. 아래 코드를 임시 `copy_mail_db.py` 파일로 저장하세요. 원본을 읽기 전용으로 열고, 새 대상 파일에 SQLite 백업 API로 복사합니다. 이미 존재하는 대상은 덮어쓰지 않습니다. 복사 후 무결성과 외래 키를 검사합니다. [Python SQLite 백업 API](https://docs.python.org/3/library/sqlite3.html#sqlite3.Connection.backup)

   ```python
   from contextlib import closing
   from pathlib import Path
   import sqlite3
   import sys

   source = Path(sys.argv[1]).resolve(strict=True)
   destination = Path(sys.argv[2])
   with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as original:
       with destination.open("xb"):
           pass
       with closing(sqlite3.connect(destination)) as copied:
           original.backup(copied)
           if copied.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
               raise SystemExit("SQLite 무결성 검사 실패")
           if copied.execute("PRAGMA foreign_key_check").fetchone() is not None:
               raise SystemExit("SQLite 외래 키 검사 실패")
   print("SQLite 복사와 검사 완료")
   ```

3. 첫 명령으로 운영 DB를 백업하세요. 두 번째 명령으로 백업본을 별도 DB에 복원하세요. 이미 사용한 대상 파일명이 있으면 새 이름을 지정하세요. `-wal` 파일이 남아 있어도 원본 DB와 같은 위치에 둔 상태에서 백업 API를 사용하세요. [SQLite WAL 파일 안내](https://www.sqlite.org/wal.html#the_wal_file)

   ```text
   python copy_mail_db.py .mail-agent/groupware-test.sqlite3 .mail-agent/groupware-backup.sqlite3
   python copy_mail_db.py .mail-agent/groupware-backup.sqlite3 .mail-agent/groupware-restored.sqlite3
   ```

4. 복원본에서 `list`와 `show-mail`로 메일 번호와 본문을 확인하세요. 원본과 복원본의 `messages`, `message_work`, `notification_accounts`, `notification_baseline_uidls`, `notifications`, `notification_messages` 기록을 비교하세요. 백업 파일에도 메일 원문과 첨부파일이 포함되므로 운영 DB와 같은 접근 범위에서 보관하세요.
5. 복원본을 사용할 때는 기존 워커가 정지했는지 확인하고, **복원 DB를 명시해** 워커 한 개를 시작하세요. `start-kakao.cmd`는 기존 기본 DB를 사용하므로 복원 확인에는 아래 명령을 사용하세요. 메신저 공급자와 인증은 기존과 같은 설정을 사용하세요.

   ```powershell
   .\mail-agent.cmd --db .mail-agent/groupware-restored.sqlite3 run --new-only
   ```

6. 테스트 계정에서 이미 발송 완료한 메일이 다시 도착하는지와 새 메일이 정상적으로 발송되는지 확인하세요. `sent`로 남은 메일은 재시작 시 발송 대상에서 제외되며 `pending`은 재시도할 수 있습니다. 백업 이후에 실제로 발송한 메일은 해당 백업에 완료 기록이 없을 수 있습니다. 오래된 백업으로 전환하거나 발송 직후 장애가 났다면 아래 대조 절차를 먼저 수행하세요.

## 가상 메일 복구 검증 결과

Windows에서 회사 계정에 연결하지 않고 가상 메일함과 모의 발송으로 검증했습니다. 원본 워커를 종료한 뒤 SQLite 백업을 생성하고, 다른 파일에 복원해 새 워커 프로세스를 시작했습니다.

| 확인 항목 | 결과 |
| --- | --- |
| 원본·백업·복원 기록 | MIME 원문과 첨부파일을 가진 메일 3건, 업무 항목 3건, 기준 UIDL, 발송 완료 1건, HTTP 429 재시도 대기 1건을 포함한 SQLite 전체 덤프가 일치했습니다. 무결성 검사와 외래 키 검사를 통과했습니다. |
| 이미 발송한 메일 | 복원 뒤 추가 발송 0건. 최초 발송 상태와 시도 횟수가 그대로 유지됐습니다. |
| 재시도 대기 메일 | 같은 알림 ID로 한 번 더 발송했고 완료 상태로 바뀌었습니다. |
| 새로 도착한 메일 | 복원 뒤 한 건을 추가해 한 번 발송했습니다. |

WAL을 사용하는 DB의 백업·복원과 발송 상태 보존은 아래 회귀 테스트로 다시 확인할 수 있습니다.

```text
python -m unittest tests.test_mail_notifications.NotificationsTest.test_sqlite_restore_preserves_sent_and_pending_mail_for_restarted_dispatch -v
```

## 카카오톡 발송 결과가 불명확할 때

카카오톡 자동 발송 중 연결이 끊기거나 HTTP 408·5xx 응답으로 성공 여부를 확인할 수 없으면 워커는 알림을 `awaiting_confirmation` 상태로 보류합니다. 발송 도중 워커가 종료되면 다음 시작 때 진행 중이던 건을 같은 상태로 옮깁니다. 새 버전으로 카카오톡 워커를 처음 시작할 때도 이전 버전의 불명확한 재시도 대기 건을 확인 대기로 옮깁니다. HTTP 429는 서비스가 요청을 제한했다는 응답이므로 기존 재시도 일정에 따라 처리합니다.

구버전은 재시도 요청을 진행 중이라는 상태를 따로 기록하지 않았습니다. 구버전 워커가 발송 도중 종료됐다면 업그레이드 후 다시 시작하기 전에, 직전 결과가 `429`로 남은 대기 건도 실제 수신 내역과 대조하세요.

### 확인 대기 건 조회 및 처리

1. 워커가 사용하는 SQLite 파일을 확인하세요. 아래 명령의 DB 경로를 해당 파일로 바꾸세요. 목록에는 알림의 `id`, 계정, 발송 문구, 포함된 메일 번호(`mail_ids`), 시도 횟수, 마지막 결과가 표시됩니다.

   ```powershell
   .\mail-agent.cmd --db .mail-agent/groupware-test.sqlite3 notification-review list
   ```

2. 실제 발송 계정의 카카오톡 **나와의 채팅**에서 장애 시각 전후의 수신 내역을 열고 제목, 본문, 메일 번호를 대조하세요. 아침 묶음은 본문과 메일 번호 전체를 대조하세요. 장애나 백업 복원으로 여러 DB가 있다면 운영에 사용할 DB를 확인한 뒤 대조하세요.
3. 확인 결과에 해당하는 명령 하나를 실행하세요. 아래 `$notificationId`에는 목록의 알림 `id`를 넣습니다.

   - **수신 확인.** 해당 건을 `sent`로 기록합니다.

     ```powershell
     $notificationId = '목록에 표시된 알림 ID'
     .\mail-agent.cmd --db .mail-agent/groupware-test.sqlite3 notification-review resolve $notificationId --received
     ```

   - **미수신 확인.** 해당 건을 `pending`으로 돌립니다. 워커는 다음 업무시간 발송 주기에 동일한 알림을 다시 시도합니다. 명령 자체는 카카오톡으로 발송하지 않습니다.

     ```powershell
     $notificationId = '목록에 표시된 알림 ID'
     .\mail-agent.cmd --db .mail-agent/groupware-test.sqlite3 notification-review resolve $notificationId --not-received
     ```

   - **확인할 수 없는 경우.** 확인 대기에 둡니다. 워커가 재시작돼도 이 건은 보류 상태를 유지하며 나머지 발송은 계속 처리합니다.

4. 운영 기록에 알림 ID, 수신 대조 시각과 결정을 남기세요. `--not-received`로 재시도를 허용했다면 워커 상태와 실제 수신 내역을 다시 확인하세요. 재시도에서도 응답을 잃으면 새로 확인 대기로 돌아갑니다.

### 모의 발송 및 워커 재시작 검증

가상 메일과 SQLite DB를 사용하고 HTTP 연결을 모의 처리했습니다. 새 워커 실행마다 같은 DB를 다시 열었습니다.

| 시나리오 | 결과 |
| --- | --- |
| 첫 요청을 수락한 뒤 응답이 끊김 | 첫 요청 뒤 `awaiting_confirmation`으로 전환했습니다. 기존 재시도 시간보다 늦게 다시 시작해도 추가 요청은 0건이었습니다. |
| 운영자가 수신을 확인 | `sent`가 기록됐고, 재시작 후에도 요청은 최초 1건뿐이었습니다. |
| 운영자가 미수신을 확인 | 같은 ID와 본문으로 재시도했습니다. 성공 응답 후 재시작에서 추가 요청이 없었습니다. |
| 발송 중 워커가 종료되거나 구버전에 불명확한 결과가 남음 | 다시 시작할 때 `sending`과 이전의 연결 오류 대기 건을 `awaiting_confirmation`으로 옮겼습니다. 추가 요청은 0건이었습니다. |

별도 워커 프로세스 네 개와 운영자 CLI로 수신 확인 및 미수신 후 재시도 흐름을 실행했을 때도 모의 수신처의 최종 기록은 메일별 한 건이었습니다.

```text
python -m unittest tests.test_mail_notifications -v
```
