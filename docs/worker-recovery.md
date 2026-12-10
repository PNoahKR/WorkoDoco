# 워커 운영과 SQLite 복구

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

## 카카오톡 발송 요청 후 응답이 끊긴 경우

`last_result = 'transport_error'`는 워커가 발송 결과를 받지 못했다는 뜻입니다. 수신처에서 이미 요청을 처리했을 수 있습니다. 카카오톡 발송 경로는 재시도 때 로컬 DB의 같은 알림 ID를 사용하지만, HTTP 요청에 그 ID를 중복 방지 키로 전달하지 않습니다.

### 모의 발송으로 확인한 결과

가상 메일 한 건과 별도 SQLite DB를 사용했습니다. 실제 카카오톡 발송 코드를 실행하되 HTTP 연결은 모의 처리했습니다. 모의 수신처가 첫 요청을 수락 목록에 기록한 뒤 연결 종료 오류를 일으켰고, 두 번째 요청에는 발송 성공을 응답했습니다. 회귀 테스트에서 각 단계마다 워커를 새로 시작했습니다. 별도 프로세스 네 개가 같은 SQLite DB를 순서대로 열고 업무시간 내 가상 시각으로 발송 주기를 한 번씩 실행했을 때도 같은 결과였습니다.

| 시점 | 워커와 SQLite 상태 | 모의 수신 건수 |
| --- | --- | --- |
| 첫 요청 직후 | `pending`, 시도 1회, `transport_error`, 다음 시도는 15초 뒤 | 1 |
| 같은 DB로 재시작, 첫 시도 14초 뒤 | 아직 재시도하지 않음 | 1 |
| 같은 DB로 재시작, 첫 시도 15초 뒤 | 같은 알림 ID와 본문으로 재시도. 성공 응답 후 `sent`, 시도 2회, `last_result = '200'` | 2 |
| 성공 기록 뒤 다시 시작 | 추가 요청 없음 | 2 |

이 모의 조건에서는 동일한 카카오톡 요청이 두 번 수락됐습니다. 실제 카카오톡에는 연결하지 않았으므로 실제 수신 건수는 확인 범위에 포함하지 않았습니다.

```text
python -m unittest tests.test_mail_notifications.NotificationsTest.test_kakao_accepted_request_with_lost_response_can_be_sent_twice_after_restart -v
```

### 자동 발송을 재개하기 전에 확인할 것

1. 워커와 자동 재시작을 중지하세요. 사용 중인 SQLite 파일을 확인하고 위 절차로 백업하세요.
2. SQLite를 읽기 전용으로 열고 아래 조회에서 `pending`이면서 이미 시도한 알림을 확인하세요. `transport_error`를 우선 확인하고, 프로세스가 발송 도중 종료됐다면 결과가 비어 있거나 이전 시도 값이 남았을 수 있는 건도 장애 시각과 대조하세요.

   ```sql
   SELECT n.id, n.account_id, n.kind, n.status, n.attempts,
          datetime(n.next_attempt, 'unixepoch', '+9 hours') AS next_attempt_kst,
          n.last_result, nm.message_row_id AS mail_id, n.text
   FROM notifications AS n
   LEFT JOIN notification_messages AS nm ON nm.notification_id = n.id
   WHERE n.status = 'pending' AND n.attempts > 0
   ORDER BY n.next_attempt, n.id, nm.message_row_id;
   ```

3. 실제 발송 계정의 카카오톡 **나와의 채팅**에서 장애 시각 전후를 확인하세요. 제목, 본문, 메일 번호를 DB의 발송 문구와 대조하세요. 아침 묶음은 문구 전체와 포함된 메일 번호가 같은지 확인하세요.
4. 알림 ID별로 확인한 수신 시각과 처리 결과를 기록하세요.

   - **이미 수신한 경우.** 수동으로 다시 보내지 마세요. 해당 건이 `pending`이면 워커 재개 전에 확인된 건의 발송 상태를 정리하세요. 현재 CLI는 개별 알림의 수신 확정 처리를 지원하지 않습니다.
   - **미수신을 확인한 경우.** 기존 `pending` 건을 유지하고 워커 재개 후 재시도를 확인하세요. 동일 건을 수동 발송하면 자동 재시도와 겹칠 수 있습니다.
   - **수신 여부가 불명확한 경우.** 해당 건이 자동으로 재시도되지 않도록 워커를 정지한 상태에서 수신 여부를 확인하세요. 미확정 상태에서 재개하면 중복 발송될 수 있습니다.

5. 대조를 마친 뒤 같은 DB로 워커 한 개를 시작하세요. 대기 건에 대한 처리 결과와 실제 수신 건수를 다시 확인하세요.
