from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mail_agent import load_settings, main
from mail_ai import request_brief


class MailAIPreviewTest(unittest.TestCase):
    def test_opt_in_compares_model_and_local_previews(self):
        with TemporaryDirectory() as scratch:
            db = str(Path(scratch) / "demo.sqlite3")
            dotenv = Path(scratch) / ".env"
            dotenv.write_text('OPENAI_API_KEY="test-key"\nOPENAI_MODEL=test-model\n', encoding="utf-8")
            with patch("sys.argv", ["mail-agent", "--db", db, "demo"]), redirect_stdout(StringIO()):
                self.assertEqual(main(), 0)
            with (
                patch("sys.argv", ["mail-agent", "--db", db, "preview", "1", "--kakao", "--ai"]),
                patch.dict("os.environ", {}, clear=True),
                patch("mail_agent.LOCAL_ENV", dotenv),
                patch("mail_ai.http.client.HTTPSConnection") as connect,
                redirect_stdout(StringIO()) as output,
            ):
                self.respond(connect, {
                    "summary": "검수 체크리스트와 결과표를 준비합니다.",
                    "evidence": "검수 체크리스트와 테스트 결과표를 준비해 주세요.",
                    "schedule": "금요일 15시까지",
                    "condition": "",
                    "confirmation": "",
                })
                self.assertEqual(main(), 0)
                _, _, payload, headers = connect.return_value.request.call_args.args
                self.assertEqual(headers["Authorization"], "Bearer test-key")
                self.assertEqual(json.loads(payload)["model"], "test-model")

        preview = output.getvalue()
        self.assertIn("제목 · 검수자료 제출 요청\n내용\n- 검수 체크리스트와 결과표를 준비합니다.", preview)
        self.assertIn("- 금요일 15시까지", preview)
        self.assertIn("기존 발췌 미리보기", preview)
        self.assertIn("- 검수 체크리스트와 테스트 결과표를 준비해 주세요.", preview)

    def test_process_environment_takes_precedence_over_dotenv(self):
        with TemporaryDirectory() as scratch:
            dotenv = Path(scratch) / ".env"
            dotenv.write_text("OPENAI_API_KEY=file-key\nPOP3_PASSWORD=ignored\n", encoding="utf-8")
            with patch("mail_agent.LOCAL_ENV", dotenv):
                settings = load_settings(environ={"OPENAI_API_KEY": "process-key"}, include_ai=True)

        self.assertEqual(settings["OPENAI_API_KEY"], "process-key")
        self.assertNotIn("POP3_PASSWORD", settings)

    def test_redacts_input_and_rejects_unsupported_schedule(self):
        with patch("mail_ai.http.client.HTTPSConnection") as connect:
            self.respond(connect, {
                "summary": "전환을 진행합니다.",
                "evidence": "전환 작업을 진행합니다.",
                "schedule": "월요일 20:00",
                "condition": "",
                "confirmation": "",
            })
            brief = request_brief([
                "전환 작업을 진행합니다.",
                "링크 https://example.invalid/private",
                "참여코드는 example-secret입니다.",
                "비밀번호:",
                "standalone-secret",
            ], "test-key", "test-model")

        _, path, payload, _ = connect.return_value.request.call_args.args
        self.assertEqual(path, "/v1/responses")
        self.assertEqual(json.loads(payload)["input"], "전환 작업을 진행합니다.\n링크 [가림]")
        self.assertFalse(json.loads(payload)["store"])
        self.assertIsNone(brief)

    def test_missing_credentials_still_prints_local_preview(self):
        with TemporaryDirectory() as scratch:
            db = str(Path(scratch) / "demo.sqlite3")
            with patch("sys.argv", ["mail-agent", "--db", db, "demo"]), redirect_stdout(StringIO()):
                self.assertEqual(main(), 0)
            with (
                patch("sys.argv", ["mail-agent", "--db", db, "preview", "1", "--kakao", "--ai"]),
                patch.dict("os.environ", {"OPENAI_API_KEY": ""}),
                redirect_stdout(StringIO()) as output,
                redirect_stderr(StringIO()) as errors,
            ):
                self.assertEqual(main(), 0)

        self.assertIn("기존 미리보기를 표시합니다.", errors.getvalue())
        self.assertIn("기한 · 금요일 15시까지", output.getvalue())

    @staticmethod
    def respond(connect, brief):
        response = connect.return_value.getresponse.return_value
        response.status = 200
        response.read.return_value = json.dumps({
            "status": "completed",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(brief)}]}],
        }).encode()
