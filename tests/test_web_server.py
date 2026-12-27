"""Testes unitários para o servidor web e rotas da API."""
import unittest
from aiohttp.test_utils import AioHTTPTestCase, unittest_run_loop
from src.web.server import AppServer


class TestWebServer(AioHTTPTestCase):
    async def get_application(self):
        server = AppServer(host="127.0.0.1", port=8000)
        return server.app

    @unittest_run_loop
    async def test_index_page(self):
        resp = await self.client.get("/")
        self.assertEqual(resp.status, 200)
        text = await resp.text()
        self.assertIn("Instagram Viral Reels", text)
        self.assertIn("AI Agent", text)

    @unittest_run_loop
    async def test_api_status(self):
        resp = await self.client.get("/api/status")
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertIn("gemini_ready", data)
        self.assertIn("instagram_ready", data)

    @unittest_run_loop
    async def test_api_reports_list(self):
        resp = await self.client.get("/api/reports")
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertIsInstance(data, list)

    @unittest_run_loop
    async def test_api_download_not_found(self):
        resp = await self.client.get("/api/reports/download/inexistente.md")
        self.assertEqual(resp.status, 404)

    @unittest_run_loop
    async def test_api_get_settings(self):
        resp = await self.client.get("/api/settings")
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertIn("gemini_model", data)
        self.assertIn("has_gemini_key", data)

    @unittest_run_loop
    async def test_api_save_settings(self):
        from unittest.mock import patch
        payload = {
            "gemini_model": "gemini-2.5-flash",
            "instagram_username": "teste_web_user",
        }
        with patch("src.web.server.AppServer._update_env_file"):
            resp = await self.client.post("/api/settings", json=payload)
            self.assertEqual(resp.status, 200)
            data = await resp.json()
            self.assertTrue(data.get("success"))


    @unittest_run_loop
    async def test_api_transcribe_validation(self):
        # 1. Sem URLs
        resp = await self.client.post("/api/transcribe", json={"urls": []})
        self.assertEqual(resp.status, 400)
        data = await resp.json()
        self.assertIn("error", data)

        # 2. Com mock da lógica síncrona
        from unittest.mock import patch
        mock_result = {
            "success": True,
            "total_urls": 1,
            "total_transcribed": 1,
            "markdown_file": "transcricoes_test.md",
            "download_url": "/api/reports/download/transcricoes_test.md",
            "reels": [],
        }
        with patch("src.web.server.AppServer._execute_transcribe_sync", return_value=mock_result):
            resp2 = await self.client.post("/api/transcribe", json={"urls": ["https://instagram.com/reel/123/"]})
            self.assertEqual(resp2.status, 200)
            data2 = await resp2.json()
            self.assertTrue(data2.get("success"))
            self.assertEqual(data2.get("markdown_file"), "transcricoes_test.md")

    @unittest_run_loop
    async def test_api_rag_list(self):
        resp = await self.client.get("/api/rag/documents")
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertIn("documents", data)
        self.assertIn("stats", data)

    @unittest_run_loop
    async def test_api_rag_query_empty(self):
        resp = await self.client.post("/api/rag/query", json={"query": ""})
        self.assertEqual(resp.status, 400)

    @unittest_run_loop
    async def test_api_rag_upload_json_mock(self):
        from unittest.mock import patch
        from src.rag.models import DocumentMeta
        mock_meta = DocumentMeta(
            id=1,
            filename="teste.txt",
            uploaded_at="04/11/2026 12:00:00",
            char_count=150,
            chunk_count=1,
        )
        with patch("src.rag.service.RAGService.ingest_txt", return_value=mock_meta):
            resp = await self.client.post("/api/rag/upload", json={"filename": "teste.txt", "content": "Texto de teste"})
            self.assertEqual(resp.status, 200)
            data = await resp.json()
            self.assertTrue(data.get("success"))
            self.assertEqual(len(data.get("uploaded")), 1)

    @unittest_run_loop
    async def test_api_search_creator_fallback_forwarding(self):
        from unittest.mock import patch
        mock_result = {
            "query": "bolo de cenoura",
            "total_reels": 0,
            "reels": [],
        }
        with patch("src.web.server.AppServer._execute_search_sync", return_value=mock_result) as mock_sync:
            resp = await self.client.post(
                "/api/search",
                json={
                    "query": "bolo de cenoura",
                    "creator_fallback": False,
                },
            )
            self.assertEqual(resp.status, 200)
            # Verifica que creator_fallback=False foi repassado para _execute_search_sync
            mock_sync.assert_called_once()
            args, kwargs = mock_sync.call_args
            # O último argumento posicional é creator_fallback
            self.assertFalse(args[-1])


if __name__ == "__main__":
    unittest.main()
