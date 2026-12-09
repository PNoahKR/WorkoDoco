from contextlib import closing
from pathlib import Path
import unittest
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

from mail_agent import open_db
from mail_search import document_sections, read_mail, search_index_path, search_local


class MailSearchTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(".mail-agent") / f"search-test-{uuid4().hex}"
        self.folder.mkdir(parents=True)
        self.addCleanup(self.folder.rmdir)
        self.db_path = self.path("test.sqlite3")
        self.index_path = self.path("index.sqlite3")
        with closing(open_db(self.db_path)) as db, db:
            db.executemany("""
                INSERT INTO messages (
                    account_id, uidl, message_id, sender, subject, date_header,
                    body, summary, first_seen_at
                ) VALUES ('test', ?, '', 'sender@example.invalid', ?, 'test date', ?, '', 'test scan')
            """, [
                ("one", "검수자료 요청", "검수는 다음 주입니다. 검수자료의 제출 기한은 금요일입니다."),
                ("two", "회의 공지", "회의실이용 시간입니다."),
            ])

    def path(self, filename):
        path = self.folder / filename
        self.addCleanup(path.unlink, missing_ok=True)
        return path

    def search(self, query, documents_dir=None):
        return search_local(query, self.db_path, documents_dir, index_path=self.index_path)

    def test_returns_mail_and_docx_evidence_with_original_locations(self):
        document = self.path("검수자료 양식.docx")
        with ZipFile(document, "w") as archive:
            archive.writestr("word/document.xml", """
                <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
                  <w:body><w:p><w:r><w:t>검수자료 제출 양식의 항목은 테스트 결과표입니다.</w:t></w:r></w:p></w:body>
                </w:document>
            """)
        text_document = self.path("참고 절차.md")
        text_document.write_text("검수자료 제출 양식은 검수 승인 뒤에 작성합니다.", encoding="utf-8")
        before = self.db_path.read_bytes()
        hits, skipped = self.search("검수자료 제출 양식을 찾아줘", self.folder)
        self.assertEqual(skipped, [])
        mail_hit = next(hit for hit in hits if hit.source.kind == "메일")
        self.assertEqual(mail_hit.source.mail_id, 1)
        self.assertEqual(mail_hit.source.path, self.db_path.resolve())
        self.assertIn("금요일", mail_hit.excerpt)
        self.assertIn("금요일", read_mail(self.db_path, mail_hit.source.mail_id)["body"])
        document_hit = next(hit for hit in hits if hit.source.path == document.resolve())
        self.assertIn("테스트 결과표", document_hit.excerpt)
        self.assertIn("문서 본문", document_hit.location)
        self.assertTrue(any(hit.source.path == text_document.resolve() for hit in hits))
        self.assertEqual(before, self.db_path.read_bytes())

    def test_handles_a_korean_partial_word_and_no_match(self):
        hits, _ = self.search("회의실")
        self.assertEqual(hits[0].source.mail_id, 2)
        hits, skipped = self.search('완전불일치 "폐쇄어"*')
        self.assertEqual((hits, skipped), ([], []))

    def test_missing_pdf_extractor_reports_skip_and_keeps_other_results(self):
        document = self.path("스캔.pdf")
        document.write_bytes(b"%PDF-test")
        with (patch("mail_search.shutil.which", return_value=None),
              patch("mail_search.PdfDocument", None), patch("mail_search.PdfReader", None)):
            hits, skipped = self.search("검수자료", self.folder)
        self.assertEqual(hits[0].source.mail_id, 1)
        self.assertEqual(skipped[0][0], document.resolve())
        self.assertIn("pdftotext", skipped[0][1])

    def test_document_request_prioritizes_filename_with_mixed_script_query(self):
        db = self.db_path
        with closing(open_db(db)) as connection, connection:
            connection.execute("UPDATE messages SET subject = ?, body = ? WHERE id = 1",
                               ("API API XTORM XTORM", "XTORM엔진 API API를 사용하는 문서 안내입니다."))
        guide = self.path("XTORM_API 가이드.pdf")
        guide.write_bytes(b"%PDF-test")
        with patch("mail_search.pdf_pages", return_value=["표지", "XTORM 엔진 API 호출 방법입니다."]):
            hits, skipped = self.search("XTORM엔진에 사용하는 API 문서를 찾아줘", self.folder)
        self.assertEqual(skipped, [])
        self.assertEqual(hits[0].source.path, guide.resolve())
        self.assertIn("2쪽", hits[0].location)
        self.assertIn("API 호출 방법", hits[0].excerpt)

    def test_index_reuses_unchanged_files_and_updates_changed_sources(self):
        manual = self.path("현장 정산.txt")
        manual.write_text("정산기준은 현장승인입니다.", encoding="utf-8")
        stable = self.path("프로젝트 절차.txt")
        stable.write_text("프로젝트는 결재를 거칩니다.", encoding="utf-8")
        self.search("정산기준", self.folder)
        self.assertTrue(self.index_path.is_file())

        with patch("mail_search.document_sections", wraps=document_sections) as extract:
            self.assertEqual(len(self.search("정산기준", self.folder)[0]), 1)
            extract.assert_not_called()

            manual.write_text("새정산산식은 프로젝트별로 확인합니다.", encoding="utf-8")
            stable.unlink()
            with closing(open_db(self.db_path)) as db, db:
                db.execute("""
                    INSERT INTO messages (account_id, uidl, message_id, sender, subject, date_header,
                                          body, summary, first_seen_at)
                    VALUES ('test', 'new', '', '', '새정산산식', '', '담당자가 새정산산식을 제출합니다.', '', '')
                """)
            hits, _ = self.search("새정산산식", self.folder)
            self.assertEqual({hit.source.kind for hit in hits}, {"메일", "문서"})
            self.assertEqual([call.args[0] for call in extract.call_args_list], [manual.resolve()])
            self.assertEqual(self.search("현장승인", self.folder)[0], [])
            self.assertEqual(self.search("결재", self.folder)[0], [])
            self.assertEqual(extract.call_count, 1)

    def test_same_text_groups_different_files_and_stops_listing_removed_copy(self):
        original = self.path("API 사용 원본.txt")
        replica = self.path("다른 파일명.txt")
        formatted = self.path("추가 경로.md")
        original.write_text("이관 API를 호출합니다. 결과표를 제출합니다.", encoding="utf-8")
        replica.write_bytes(original.read_bytes())
        formatted.write_text("이관 API를 호출합니다.\n\n결과표를 제출합니다.", encoding="utf-8")

        with patch("mail_search.document_sections", wraps=document_sections) as extract:
            hits, _ = self.search("이관 API 문서", self.folder)
            self.assertEqual(extract.call_count, 2)
            documents = [hit for hit in hits if hit.source.kind == "문서"]
            self.assertEqual(len(documents), 1)
            paths = {documents[0].source.path, *documents[0].duplicate_paths}
            self.assertEqual(paths, {path.resolve() for path in (original, replica, formatted)})
            replica.unlink()
            hits, _ = self.search("이관 API 문서", self.folder)
            self.assertEqual(extract.call_count, 2)
            hit = next(hit for hit in hits if hit.source.kind == "문서")
            self.assertEqual({hit.source.path, *hit.duplicate_paths}, {original.resolve(), formatted.resolve()})

    def test_default_index_scope_separates_document_folders(self):
        self.assertNotEqual(search_index_path(self.db_path, None),
                            search_index_path(self.db_path, self.folder))

    def test_work_candidates_require_nearby_body_evidence_even_with_a_matching_filename(self):
        by_name = self.path("ECM 암호화 아키텍처.md")
        by_name.write_text("ECM DB 접속 방법과 로그 파일 위치를 안내합니다.", encoding="utf-8")
        separated = self.path("구성도 설명.md")
        separated.write_text("암호화 정책을 확인합니다. " + "일반 시스템 설명입니다. " * 24
                             + "서버 구성도를 작성합니다.", encoding="utf-8")
        real = self.path("기술 부록.md")
        real.write_text("ECM의 암복호화 처리 흐름은 다음 구성도에서 확인할 수 있습니다.", encoding="utf-8")

        hits, skipped = search_local(
            "ECM 암호화 아키텍처",
            self.db_path, self.folder, index_path=self.index_path, documents_only=True,
            work_requests=("ECM 암호화 방식에 대한 아키텍쳐 및 구성도 자료를 요청드립니다.",),
        )
        self.assertEqual(skipped, [])
        self.assertEqual([hit.source.path for hit in hits], [real.resolve()])
        self.assertIn("암복호화", hits[0].excerpt)
        self.assertIn("구성도", hits[0].excerpt)

    def test_work_candidates_do_not_mix_two_unrelated_requests(self):
        self.path("시스템 등록 양식.md").write_text(
            "엔진 ID를 선택한 뒤 엑셀 신청 양식으로 등록합니다.", encoding="utf-8")
        self.path("스캔 자료.md").write_text(
            "법인카드 발급 대상과 이미지 마스킹 유형을 정의합니다.", encoding="utf-8")
        hits, _ = search_local(
            "법인카드 신청서 XVARM 마스킹 이관",
            self.db_path, self.folder, index_path=self.index_path, documents_only=True,
            work_requests=("Subject: XVARM 기능 확인요청", "매니저님 확인 부탁드립니다.",
                           "법인카드 신청 양식을 회신해 주세요.", "이미지 마스킹과 이관 기능을 확인해 주세요."),
        )
        self.assertEqual(hits, [])
