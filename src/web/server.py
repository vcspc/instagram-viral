"""Servidor web assíncrono para interface visual da aplicação."""
import asyncio
from datetime import datetime
import json
import logging
from pathlib import Path
from aiohttp import web
from src.agent.gemini_client import GeminiClient
from src.agent.profile_analyzer import ProfileAnalyzer
from src.agent.search_planner import SearchPlanner
from src.agent.viral_analyzer import ViralAnalyzer
from src.audio.manager import AudioTranscriptionManager
from src.config.settings import settings
from src.instagram.collector import InstagramCollector
from src.instagram.date_filter import parse_timeframe
from src.instagram.engagement import sort_reels_by_viral_score
from src.instagram.session_manager import InstagramSessionManager
from src.models.instagram import ReelItem
from src.rag.service import RAGService
from src.reports.exporter import ReportExporter

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"


class AppServer:
    """Servidor da interface web que expõe as funcionalidades da aplicação via REST."""

    def __init__(self, host: str = "127.0.0.1", port: int = 8000):
        self.host = host
        self.port = port
        self.app = web.Application()
        self._setup_routes()

    def _setup_routes(self) -> None:
        # Página principal (SPA)
        self.app.router.add_get("/", self.handle_index)

        # APIs de Status e Credenciais
        self.app.router.add_get("/api/status", self.handle_status)
        self.app.router.add_get("/api/settings", self.handle_get_settings)
        self.app.router.add_post("/api/settings", self.handle_save_settings)

        # APIs de Operação (Pesquisa de Nicho e Auditoria de Perfil)
        self.app.router.add_post("/api/search", self.handle_search)
        self.app.router.add_post("/api/profile", self.handle_profile)
        self.app.router.add_post("/api/transcribe", self.handle_transcribe)

        # APIs de Relatórios e Download
        self.app.router.add_get("/api/reports", self.handle_list_reports)
        self.app.router.add_get("/api/reports/download/{filename}", self.handle_download_report)

        # APIs de Base de Conhecimento RAG
        self.app.router.add_get("/api/rag/documents", self.handle_rag_list)
        self.app.router.add_post("/api/rag/upload", self.handle_rag_upload)
        self.app.router.add_delete("/api/rag/documents/{filename}", self.handle_rag_delete)
        self.app.router.add_post("/api/rag/query", self.handle_rag_query)

        # Arquivos estáticos
        if STATIC_DIR.exists():
            self.app.router.add_static("/static/", path=STATIC_DIR, name="static")

    async def handle_index(self, request: web.Request) -> web.Response:
        """Serve o front-end HTML da Single Page Application."""
        index_file = STATIC_DIR / "index.html"
        if not index_file.exists():
            return web.Response(text="Front-end não encontrado.", status=404)
        return web.FileResponse(index_file)

    async def handle_status(self, request: web.Request) -> web.Response:
        """Retorna o status atual das conexões (Instagram e Gemini)."""
        session_file = settings.instagram_session_dir / f"{settings.instagram_username or 'instagram'}.session.json"
        is_instagram_connected = session_file.exists() or bool(settings.instagram_sessionid) or (
            bool(settings.instagram_username) and bool(settings.instagram_password)
        )
        try:
            rag_stats = RAGService().get_stats()
        except Exception:
            rag_stats = {"total_documents": 0, "total_chunks": 0}

        data = {
            "gemini_ready": bool(settings.gemini_api_key),
            "gemini_model": settings.gemini_model,
            "gemini_embedding_model": getattr(settings, "gemini_embedding_model", "gemini-embedding-001"),
            "instagram_ready": is_instagram_connected,
            "instagram_username": settings.instagram_username,
            "has_session_file": session_file.exists(),
            "rag_stats": rag_stats,
        }
        return web.json_response(data)

    async def handle_get_settings(self, request: web.Request) -> web.Response:
        """Retorna as configurações atuais para preenchimento do formulário na UI."""
        return web.json_response({
            "gemini_api_key": settings.gemini_api_key,
            "has_gemini_key": bool(settings.gemini_api_key),
            "gemini_model": settings.gemini_model,
            "instagram_username": settings.instagram_username,
            "has_instagram_password": bool(settings.instagram_password),
            "instagram_sessionid": settings.instagram_sessionid or "",
            "instagram_2fa_seed": settings.instagram_2fa_seed or "",
            "request_delay_min": settings.request_delay_min,
            "request_delay_max": settings.request_delay_max,
        })

    async def handle_save_settings(self, request: web.Request) -> web.Response:
        """Salva as variáveis de ambiente diretamente no arquivo .env e atualiza a sessão."""
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Corpo da requisição JSON inválido."}, status=400)

        env_path = Path(".env")
        updates = {}

        if "gemini_api_key" in body and body["gemini_api_key"] is not None:
            updates["GEMINI_API_KEY"] = str(body["gemini_api_key"]).strip()
        if "gemini_model" in body and body["gemini_model"]:
            updates["GEMINI_MODEL"] = str(body["gemini_model"]).strip()
        if "instagram_username" in body and body["instagram_username"] is not None:
            updates["INSTAGRAM_USERNAME"] = str(body["instagram_username"]).lstrip("@").strip()
        if "instagram_password" in body and body["instagram_password"]:
            updates["INSTAGRAM_PASSWORD"] = str(body["instagram_password"]).strip()
        if "instagram_sessionid" in body:
            updates["INSTAGRAM_SESSIONID"] = str(body["instagram_sessionid"] or "").strip()
        if "instagram_2fa_seed" in body:
            updates["INSTAGRAM_2FA_SEED"] = str(body["instagram_2fa_seed"] or "").strip()

        # Grava no arquivo .env preservando comentários
        self._update_env_file(env_path, updates)

        # Atualiza a instância em memória
        if "GEMINI_API_KEY" in updates:
            settings.gemini_api_key = updates["GEMINI_API_KEY"]
        if "GEMINI_MODEL" in updates:
            settings.gemini_model = updates["GEMINI_MODEL"]
        if "INSTAGRAM_USERNAME" in updates:
            settings.instagram_username = updates["INSTAGRAM_USERNAME"]
        if "INSTAGRAM_PASSWORD" in updates:
            settings.instagram_password = updates["INSTAGRAM_PASSWORD"]
        if "INSTAGRAM_SESSIONID" in updates:
            settings.instagram_sessionid = updates["INSTAGRAM_SESSIONID"] or None
        if "INSTAGRAM_2FA_SEED" in updates:
            settings.instagram_2fa_seed = updates["INSTAGRAM_2FA_SEED"] or None

        return web.json_response({
            "success": True,
            "message": "Configurações salvas com sucesso no arquivo .env!",
        })

    def _update_env_file(self, env_path: Path, updates: dict[str, str]) -> None:
        """Escreve ou atualiza as chaves no arquivo .env mantendo a estrutura."""
        lines = []
        if env_path.exists():
            lines = env_path.read_text(encoding="utf-8").splitlines()

        updated_keys = set()
        new_lines = []
        for line in lines:
            stripped = line.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                key = stripped.split("=", 1)[0].strip()
                if key in updates:
                    new_lines.append(f"{key}={updates[key]}")
                    updated_keys.add(key)
                    continue
            new_lines.append(line)

        for k, v in updates.items():
            if k not in updated_keys:
                new_lines.append(f"{k}={v}")

        env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")

    async def handle_search(self, request: web.Request) -> web.Response:
        """Executa a pesquisa de nicho em background e retorna os resultados estruturados."""
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Corpo da requisição JSON inválido."}, status=400)

        query = body.get("query", "").strip()
        if not query:
            return web.json_response({"error": "O campo 'query' é obrigatório."}, status=400)

        limit = int(body.get("limit", 20))
        rounds = int(body.get("rounds", 2))
        timeframe = str(body.get("timeframe", "all"))
        top_transcribe = int(body.get("top_transcribe", 3))
        whisper_model = str(body.get("whisper_model", "base"))
        language = str(body.get("language", "pt"))
        no_analysis = bool(body.get("no_analysis", False))
        creator_fallback = bool(body.get("creator_fallback", True))

        loop = asyncio.get_running_loop()
        try:
            result = await loop.run_in_executor(
                None,
                self._execute_search_sync,
                query,
                limit,
                rounds,
                timeframe,
                top_transcribe,
                whisper_model,
                language,
                no_analysis,
                creator_fallback,
            )
            return web.json_response(result)
        except Exception as exc:
            logger.exception("Erro durante a pesquisa de nicho:")
            return web.json_response({"error": str(exc)}, status=500)

    def _execute_search_sync(
        self,
        query: str,
        limit: int,
        rounds: int,
        timeframe: str,
        top_transcribe: int,
        whisper_model: str,
        language: str,
        no_analysis: bool,
        creator_fallback: bool = True,
    ) -> dict:
        """Lógica síncrona de execução da pesquisa de nicho."""
        min_taken_at, timeframe_desc = parse_timeframe(timeframe)

        # 1. Autenticação no Instagram
        session_mgr = InstagramSessionManager(
            username=settings.instagram_username,
            password=settings.instagram_password,
            session_dir=settings.instagram_session_dir,
            sessionid=settings.instagram_sessionid,
            two_factor_seed=settings.instagram_2fa_seed,
            proxy=settings.instagram_proxy,
        )
        client = session_mgr.get_authenticated_client()
        collector = InstagramCollector(client=client, niche_context=query)
        exporter = ReportExporter(output_dir=settings.outputs_dir)

        # 2. Agente Gemini Planejador
        gemini_client = GeminiClient(api_key=settings.gemini_api_key, model=settings.gemini_model)
        planner = SearchPlanner(gemini_client=gemini_client)
        strategy = planner.plan_search(query)

        # 3. Coleta Híbrida
        all_reels: list[ReelItem] = []
        explored_terms: list[str] = []

        initial_search_items = [{"type": "keyword", "value": query}]
        for kw in strategy.search_keywords:
            initial_search_items.append({"type": "keyword", "value": kw})
        for tag in strategy.primary_hashtags + strategy.long_tail_hashtags:
            initial_search_items.append({"type": "hashtag", "value": tag})

        current_queue = initial_search_items

        for current_round in range(1, rounds + 1):
            for item in current_queue:
                if len(all_reels) >= limit:
                    break
                term_val = item["value"].strip()
                term_type = item["type"]
                term_key = f"{term_type}:{term_val.lower()}"
                if term_key in explored_terms or not term_val:
                    continue
                explored_terms.append(term_key)
                needed = max(5, limit - len(all_reels) + 5)

                if term_type == "keyword":
                    reels_found = collector.search_reels_by_keyword(
                        term_val,
                        amount=min(15, needed),
                        min_taken_at=min_taken_at,
                        enable_creator_fallback=creator_fallback,
                    )
                else:
                    reels_found = collector.search_reels_by_hashtag(
                        term_val,
                        amount=min(15, needed),
                        min_taken_at=min_taken_at,
                        enable_creator_fallback=creator_fallback,
                    )
                all_reels.extend(reels_found)

            if len(all_reels) >= limit or current_round == rounds:
                break

            evaluation = planner.evaluate_and_refine(
                current_reels=all_reels,
                target_count=limit,
                explored_terms=[t.split(":", 1)[-1] for t in explored_terms],
                original_query=query,
            )
            if not evaluation.should_continue or not evaluation.new_terms_to_try:
                break

            current_queue = []
            for new_term in evaluation.new_terms_to_try:
                if new_term.startswith("#"):
                    current_queue.append({"type": "hashtag", "value": new_term.lstrip("#")})
                else:
                    current_queue.append({"type": "keyword", "value": new_term})

        if not all_reels and not creator_fallback:
            logger.warning(
                "A busca direta SERP do Instagram retornou 0 Reels (endpoints bloqueados/vazios). "
                "Ativando recuperação automática via criadores de autoridade do nicho..."
            )
            all_reels.extend(
                collector.search_reels_via_niche_creators(
                    query, amount=limit, min_taken_at=min_taken_at
                )
            )
            for kw in strategy.search_keywords[:3]:
                if len(all_reels) >= limit:
                    break
                all_reels.extend(
                    collector.search_reels_via_niche_creators(
                        kw, amount=limit - len(all_reels), min_taken_at=min_taken_at
                    )
                )

        ranked_reels = sort_reels_by_viral_score(all_reels)

        # 4. Transcrição com Whisper e Visão Computacional dos Top N
        if top_transcribe > 0 and ranked_reels:
            audio_mgr = AudioTranscriptionManager(
                client=client,
                whisper_model=whisper_model,
                language=language,
                gemini_client=gemini_client,
            )
            ranked_reels = audio_mgr.process_top_reels(ranked_reels, top_n=top_transcribe)

        # 5. Análise do Gemini (com enriquecimento RAG)
        analysis = None
        if not no_analysis and ranked_reels:
            rag_service = RAGService()
            _, rag_context = rag_service.retrieve_context(f"copywriting marketing ganchos retencao {query}")
            analyzer = ViralAnalyzer(gemini_client=gemini_client)
            analysis = analyzer.analyze_top_reels(
                ranked_reels[:10], niche_topic=query, rag_context=rag_context
            )

        # 6. Exportação dos relatórios
        paths = exporter.export_all(
            query=query,
            strategy=strategy,
            reels=ranked_reels,
            analysis=analysis,
            timeframe_desc=timeframe_desc,
        )

        return {
            "success": True,
            "query": query,
            "timeframe": timeframe_desc,
            "strategy": strategy.model_dump(),
            "analysis": analysis.model_dump() if analysis else None,
            "total_reels": len(ranked_reels),
            "reels": [r.model_dump(mode="json") for r in ranked_reels],
            "reports": {k: p.name for k, p in paths.items()},
        }

    async def handle_profile(self, request: web.Request) -> web.Response:
        """Executa a auditoria de perfil em background e retorna os resultados estruturados."""
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Corpo da requisição JSON inválido."}, status=400)

        username = body.get("username", "").strip()
        if not username:
            return web.json_response({"error": "O campo 'username' é obrigatório."}, status=400)

        limit = int(body.get("limit", 30))
        timeframe = str(body.get("timeframe", "all"))
        top_transcribe = int(body.get("top_transcribe", 3))
        whisper_model = str(body.get("whisper_model", "base"))
        language = str(body.get("language", "pt"))
        no_analysis = bool(body.get("no_analysis", False))

        loop = asyncio.get_running_loop()
        try:
            result = await loop.run_in_executor(
                None,
                self._execute_profile_sync,
                username,
                limit,
                timeframe,
                top_transcribe,
                whisper_model,
                language,
                no_analysis,
            )
            return web.json_response(result)
        except Exception as exc:
            logger.exception("Erro durante a auditoria de perfil:")
            return web.json_response({"error": str(exc)}, status=500)

    def _execute_profile_sync(
        self,
        username: str,
        limit: int,
        timeframe: str,
        top_transcribe: int,
        whisper_model: str,
        language: str,
        no_analysis: bool,
    ) -> dict:
        """Lógica síncrona de execução da auditoria de perfil."""
        min_taken_at, timeframe_desc = parse_timeframe(timeframe)

        session_mgr = InstagramSessionManager(
            username=settings.instagram_username,
            password=settings.instagram_password,
            session_dir=settings.instagram_session_dir,
            sessionid=settings.instagram_sessionid,
            two_factor_seed=settings.instagram_2fa_seed,
            proxy=settings.instagram_proxy,
        )
        client = session_mgr.get_authenticated_client()
        collector = InstagramCollector(client=client, niche_context=query)
        exporter = ReportExporter(output_dir=settings.outputs_dir)

        # 1. Obtenção do perfil
        profile = collector.get_user_profile(username)

        # 2. Coleta de Reels do perfil
        reels = collector.get_user_reels(user_id=profile.pk, amount=limit, min_taken_at=min_taken_at)
        ranked_reels = sort_reels_by_viral_score(reels)

        # 3. Download, Transcrição com Whisper e Visão Computacional
        gemini_client = GeminiClient(api_key=settings.gemini_api_key, model=settings.gemini_model) if settings.gemini_api_key else None
        if top_transcribe > 0 and ranked_reels:
            audio_mgr = AudioTranscriptionManager(
                client=client,
                whisper_model=whisper_model,
                language=language,
                gemini_client=gemini_client,
            )
            ranked_reels = audio_mgr.process_top_reels(ranked_reels, top_n=top_transcribe)

        # 4. Análise com Gemini (com enriquecimento RAG)
        analysis = None
        if not no_analysis and ranked_reels and gemini_client:
            rag_service = RAGService()
            query_rag = f"posicionamento bio copywriting ganchos roteiros {profile.category} {profile.biography[:150]}"
            _, rag_context = rag_service.retrieve_context(query_rag)
            analyzer = ProfileAnalyzer(gemini_client=gemini_client)
            analysis = analyzer.analyze_profile(
                profile=profile, reels=ranked_reels, rag_context=rag_context
            )

        # 5. Exportação
        paths = exporter.export_profile_all(
            profile=profile,
            reels=ranked_reels,
            analysis=analysis,
            timeframe_desc=timeframe_desc,
        )

        return {
            "success": True,
            "profile": profile.model_dump(),
            "timeframe": timeframe_desc,
            "analysis": analysis.model_dump() if analysis else None,
            "total_reels": len(ranked_reels),
            "reels": [r.model_dump(mode="json") for r in ranked_reels],
            "reports": {k: p.name for k, p in paths.items()},
        }

    async def handle_transcribe(self, request: web.Request) -> web.Response:
        """Executa a transcrição literal de uma lista de URLs de Reels."""
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Corpo da requisição JSON inválido."}, status=400)

        urls = body.get("urls", [])
        if isinstance(urls, str):
            urls = [u.strip() for u in urls.replace(",", "\n").splitlines() if u.strip()]

        if not urls:
            return web.json_response({"error": "Nenhuma URL de Reel informada."}, status=400)

        whisper_model = str(body.get("whisper_model", "base"))
        language = str(body.get("language", "pt"))

        loop = asyncio.get_running_loop()
        try:
            result = await loop.run_in_executor(
                None,
                self._execute_transcribe_sync,
                urls,
                whisper_model,
                language,
            )
            return web.json_response(result)
        except Exception as exc:
            logger.exception("Erro durante a transcrição de Reels:")
            return web.json_response({"error": str(exc)}, status=500)

    def _execute_transcribe_sync(
        self,
        urls: list[str],
        whisper_model: str,
        language: str,
    ) -> dict:
        """Lógica síncrona de download e transcrição literal de Reels enviados por link."""
        client = None
        try:
            session_mgr = InstagramSessionManager(
                username=settings.instagram_username,
                password=settings.instagram_password,
                session_dir=settings.instagram_session_dir,
                sessionid=settings.instagram_sessionid,
                two_factor_seed=settings.instagram_2fa_seed,
                proxy=settings.instagram_proxy,
            )
            client = session_mgr.get_authenticated_client()
        except Exception as exc:
            logger.warning(f"Aviso de autenticação ao transcrever ({exc}). Prosseguindo...")

        collector = InstagramCollector(client=client) if client else None
        audio_mgr = AudioTranscriptionManager(
            client=client,
            whisper_model=whisper_model,
            language=language,
            enable_vision=False,
        )
        exporter = ReportExporter(output_dir=settings.outputs_dir)

        reels = audio_mgr.transcribe_reels_from_urls(urls, collector=collector)
        md_path = exporter.export_transcriptions_markdown(
            reels=reels,
            language=language,
            whisper_model=whisper_model,
        )

        return {
            "success": True,
            "total_urls": len(urls),
            "total_transcribed": len([r for r in reels if r.transcript]),
            "markdown_file": md_path.name,
            "download_url": f"/api/reports/download/{md_path.name}",
            "reels": [r.model_dump(mode="json") for r in reels],
        }

    async def handle_list_reports(self, request: web.Request) -> web.Response:
        """Lista todos os relatórios disponíveis no diretório outputs/."""
        reports_dir = settings.outputs_dir
        if not reports_dir.exists():
            return web.json_response([])

        items = []
        for f in sorted(reports_dir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            if f.is_file() and f.suffix in (".md", ".csv", ".json"):
                items.append({
                    "filename": f.name,
                    "extension": f.suffix.lstrip("."),
                    "size_bytes": f.stat().st_size,
                    "modified_at": datetime.fromtimestamp(f.stat().st_mtime).strftime("%d/%m/%Y %H:%M:%S"),
                })
        return web.json_response(items)

    async def handle_download_report(self, request: web.Request) -> web.Response:
        """Realiza o download de um arquivo de relatório pelo nome."""
        filename = request.match_info.get("filename", "")
        # Sanitização de segurança para impedir path traversal
        clean_name = Path(filename).name
        file_path = settings.outputs_dir / clean_name

        if not file_path.exists() or not file_path.is_file():
            return web.Response(text="Arquivo não encontrado.", status=404)

        return web.FileResponse(
            file_path,
            headers={
                "Content-Disposition": f'attachment; filename="{clean_name}"',
            },
        )

    async def handle_rag_list(self, request: web.Request) -> web.Response:
        """Retorna a lista de documentos indexados e estatísticas da base RAG."""
        try:
            rag = RAGService()
            docs = [d.model_dump() for d in rag.list_documents()]
            stats = rag.get_stats()
            return web.json_response({"documents": docs, "stats": stats})
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=500)

    async def handle_rag_upload(self, request: web.Request) -> web.Response:
        """Recebe arquivos .txt para indexação na base vetorial RAG."""
        rag = RAGService()
        uploaded_results = []

        if request.content_type.startswith("multipart/"):
            reader = await request.multipart()
            while True:
                field = await reader.next()
                if field is None:
                    break
                if field.filename:
                    filename = field.filename
                    content_bytes = await field.read(decode=False)
                    try:
                        content_str = content_bytes.decode("utf-8")
                    except UnicodeDecodeError:
                        content_str = content_bytes.decode("latin-1", errors="ignore")

                    try:
                        meta = rag.ingest_txt(filename, content_str)
                        uploaded_results.append(meta.model_dump())
                    except Exception as e:
                        logger.error(f"Erro ao ingerir {filename}: {e}")
                        return web.json_response({"error": f"Erro em '{filename}': {e}"}, status=400)
        else:
            try:
                body = await request.json()
            except Exception:
                return web.json_response({"error": "Formato de requisição inválido."}, status=400)

            filename = body.get("filename", "documento.txt")
            content = body.get("content", "")
            if not content:
                return web.json_response({"error": "O conteúdo do documento não pode ser vazio."}, status=400)

            try:
                meta = rag.ingest_txt(filename, content)
                uploaded_results.append(meta.model_dump())
            except Exception as e:
                return web.json_response({"error": str(e)}, status=400)

        return web.json_response({
            "success": True,
            "uploaded": uploaded_results,
            "stats": rag.get_stats(),
        })

    async def handle_rag_delete(self, request: web.Request) -> web.Response:
        """Remove um documento da base RAG."""
        filename = request.match_info.get("filename", "")
        rag = RAGService()
        deleted = rag.delete_document(filename)
        return web.json_response({"success": deleted, "stats": rag.get_stats()})

    async def handle_rag_query(self, request: web.Request) -> web.Response:
        """Executa uma consulta semântica de teste na base RAG."""
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Formato JSON inválido."}, status=400)

        query = body.get("query", "").strip()
        top_k = int(body.get("top_k", 4))
        if not query:
            return web.json_response({"error": "Consulta não pode ser vazia."}, status=400)

        rag = RAGService()
        chunks, formatted_context = rag.retrieve_context(query, top_k=top_k)
        return web.json_response({
            "query": query,
            "total_found": len(chunks),
            "results": [
                {
                    "filename": c.chunk.filename,
                    "chunk_index": c.chunk.chunk_index,
                    "content": c.chunk.content,
                    "similarity": c.similarity,
                }
                for c in chunks
            ],
            "formatted_context": formatted_context,
        })


def run_server(host: str = "127.0.0.1", port: int = 8000) -> None:
    """Inicia a aplicação aiohttp em loop de eventos."""
    server = AppServer(host=host, port=port)
    web.run_app(server.app, host=host, port=port)
