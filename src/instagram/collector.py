"""Coletor de publicações focado em Reels com múltiplos fallbacks, busca textual e análise de perfis."""
import logging
import re
import unicodedata
from datetime import datetime
from types import SimpleNamespace
from instagrapi import Client
from instagrapi.exceptions import (
    ClientUnauthorizedError,
    LoginRequired,
    RateLimitError,
    UserNotFound,
)
from instagrapi.extractors import extract_media_v1
import src.instagram.patches  # noqa: F401
from src.instagram.date_filter import is_within_timeframe
from src.instagram.engagement import calculate_metrics, sort_reels_by_viral_score
from src.instagram.rate_limiter import RateLimiter
from src.models.instagram import ReelItem, UserProfile

logger = logging.getLogger(__name__)


class InstagramCollector:
    """Coleta e filtra Reels a partir de termos de busca, hashtags e perfis no Instagram."""

    SHORT_NICHE_TERMS = frozenset({
        "ia", "ai", "ti", "rh", "bi", "ux", "ui", "3d", "vr", "ar", "pr", "js", "py", "go",
    })

    STOP_WORDS = frozenset({
        "em", "de", "da", "do", "das", "dos", "para", "com", "sem", "por",
        "a", "o", "as", "os", "e", "um", "uma", "uns", "umas", "no", "na",
        "nos", "nas", "ao", "aos", "sobre", "qual", "quais", "como", "fazer",
        "que", "se", "ou", "mais", "menos", "muito", "muita", "muitos", "muitas",
        "seu", "sua", "seus", "suas", "meu", "minha", "meus", "minhas",
        "pra", "pro", "pras", "pros", "pelo", "pela", "pelos", "pelas",
        "ter", "tem", "tendo", "usar", "usando", "utilizando", "faca",
        "pesquise", "pesquisar", "busque", "buscar", "encontre", "encontrar",
        "videos", "video", "reels", "reel", "melhores", "virais", "viral",
        "ideias", "simples", "iniciantes", "entre", "apos", "antes",
        "depois", "durante", "ate", "isso", "isto", "esse", "essa", "este", "esta",
        "todo", "toda", "todos", "todas", "outro", "outra", "onde", "quando",
        "porque", "quem",
    })

    TYPO_NORMALIZATIONS = {
        "impresas": "empresas",
        "impresa": "empresa",
    }

    COMPOUND_KNOWN_TOKENS = frozenset({
        # Conectivos para segmentação de hashtags compostas (removidos depois via STOP_WORDS)
        "para", "de", "da", "do", "das", "dos", "em", "no", "na", "nos", "nas",
        "com", "por", "e", "a", "o",
        # Termos de nichos comuns em PT/EN
        "automacao", "automatizacao", "automatizar", "processos", "processo",
        "inteligencia", "artificial", "empresas", "empresa", "empresarial",
        "negocios", "negocio", "digitais", "digital", "produtividade",
        "marketing", "gestao", "vendas", "clientes", "atendimento",
        "eficiencia", "operacional", "transformacao", "otimizacao", "inovacao",
        "estrategia", "estrategica", "fluxos", "fluxo", "robotizacao",
        "tecnologia", "sistema", "sistemas", "harmonizacao", "facial",
        "estetica", "preenchimento", "fisioterapia", "pelvica", "obstetrica",
        "psicologia", "trauma", "traumatico", "estresse", "pos",
        "confeitaria", "bolos", "decorados", "caseiros", "caseira",
        "mudas", "frutiferas", "viveiro", "cases", "sucesso",
        "automatizadas", "automatizado", "ferramentas", "ferramenta",
        "solucoes", "solucao", "consultoria", "empreendedorismo",
        "labial", "corporal", "ia", "ai", "rpa", "crm", "erp", "pme",
    })

    AI_EQUIVALENT_TERMS = frozenset({"ia", "ai", "inteligencia", "artificial"})

    def __init__(
        self,
        client: Client,
        rate_limiter: RateLimiter | None = None,
        niche_context: str = "",
    ):
        self.client = client
        self.rate_limiter = rate_limiter or RateLimiter()
        self._seen_pks: set[str] = set()
        self._creator_clips_cache: dict[str, list] = {}
        self._user_search_cache: dict[str, list] = {}
        self._serp_empty_streak: int = 0
        self._tag_sections_empty_streak: int = 0
        self.niche_context: str = niche_context

    def get_user_profile(self, username: str) -> UserProfile:
        """Obtém os dados cadastrais e estatísticas públicas de um perfil do Instagram."""
        clean_user = username.lstrip("@").strip()
        if not clean_user:
            raise ValueError("O nome de usuário não pode ser vazio.")

        logger.info(f"Buscando dados do perfil @{clean_user} no Instagram...")
        self.rate_limiter.wait()

        try:
            user = self.client.user_info_by_username(clean_user)
            self.rate_limiter.reset_errors()
        except UserNotFound as err:
            raise ValueError(f"O perfil @{clean_user} não foi encontrado no Instagram.") from err
        except (LoginRequired, ClientUnauthorizedError):
            logger.error("Sessão do Instagram expirada ao buscar perfil.")
            raise
        except Exception as exc:
            logger.error(f"Erro ao consultar perfil @{clean_user}: {exc}")
            raise

        return UserProfile(
            pk=str(getattr(user, "pk", "")),
            username=getattr(user, "username", clean_user),
            full_name=getattr(user, "full_name", "") or "",
            biography=getattr(user, "biography", "") or "",
            follower_count=getattr(user, "follower_count", 0) or 0,
            following_count=getattr(user, "following_count", 0) or 0,
            media_count=getattr(user, "media_count", 0) or 0,
            is_verified=bool(getattr(user, "is_verified", False)),
            is_business=bool(getattr(user, "is_business", False)),
            external_url=getattr(user, "external_url", "") or "",
            category=getattr(user, "category_name", "") or "",
            profile_pic_url=str(getattr(user, "profile_pic_url", "") or ""),
        )

    def get_user_reels(
        self, user_id: str, amount: int = 30, min_taken_at: datetime | None = None
    ) -> list[ReelItem]:
        """Obtém os Reels mais recentes de um perfil com suporte a paginação e filtro de período."""
        logger.info(f"Buscando até {amount} Reels do criador ID {user_id}...")
        self.rate_limiter.wait()

        results: list[ReelItem] = []
        medias = []

        try:
            # 1. Tenta método nativo de clips/reels
            medias = self.client.user_clips_v1(user_id=user_id, amount=amount)
            self.rate_limiter.reset_errors()
        except (LoginRequired, ClientUnauthorizedError):
            logger.error("Sessão do Instagram expirada ao buscar Reels do perfil.")
            raise
        except Exception as exc:
            logger.warning(f"user_clips_v1 falhou para {user_id}: {exc}. Recorrendo a user_medias_v1...")
            try:
                all_medias = self.client.user_medias_v1(user_id=user_id, amount=amount)
                medias = [m for m in all_medias if self._is_reel_or_video(m)]
            except (LoginRequired, ClientUnauthorizedError):
                raise
            except Exception as e:
                logger.error(f"Falha ao obter mídias do usuário {user_id}: {e}")
                return []

        for media in medias:
            if not self._is_reel_or_video(media):
                continue

            if not is_within_timeframe(getattr(media, "taken_at", None), min_taken_at):
                continue

            pk = str(getattr(media, "pk", ""))
            if not pk or pk in self._seen_pks:
                continue

            self._seen_pks.add(pk)
            reel_item = self._parse_media_to_reel(media, source_term=f"perfil:{user_id}")
            results.append(reel_item)

        logger.info(f"Coletados {len(results)} Reels únicos do perfil.")
        return results

    def get_reel_by_url(self, url_or_code: str) -> ReelItem:
        """Obtém os dados completos e stream de vídeo de um Reel a partir de sua URL ou código."""
        clean_input = url_or_code.strip()
        code = self.extract_code_from_url(clean_input)

        logger.info(f"Buscando informações do Reel {code}...")
        self.rate_limiter.wait()

        # Decodifica o PK numérico
        try:
            if "http://" in clean_input or "https://" in clean_input:
                pk = str(self.client.media_pk_from_url(clean_input))
            else:
                pk = str(self.client.media_pk_from_code(code))
        except Exception:
            from instagrapi.utils import InstagramIdCodec
            pk = str(InstagramIdCodec.decode(code[:11]))

        try:
            raw = self.client.private_request(f"media/{pk}/info/")
            item = raw.get("items", [{}])[0]
            media = extract_media_v1(item)
            self.rate_limiter.reset_errors()
            reel = self._parse_media_to_reel(media, source_term=f"url:{code}")
            # Extrai compartilhamentos e salvamentos presentes no payload bruto da API
            reel.metrics.shares = int(item.get("reshare_count") or item.get("share_count") or 0)
            reel.metrics.saves = int(item.get("save_count") or 0)
            reel.metrics = calculate_metrics(
                views=reel.metrics.views,
                likes=reel.metrics.likes,
                comments=reel.metrics.comments,
                shares=reel.metrics.shares,
                saves=reel.metrics.saves,
            )
            return reel
        except Exception:
            try:
                media = self.client.media_info(int(pk))
                self.rate_limiter.reset_errors()
                return self._parse_media_to_reel(media, source_term=f"url:{code}")
            except Exception as exc:
                logger.warning(f"media_info falhou para {code} (PK: {pk}): {exc}. Usando fallback...")
                return ReelItem(
                    pk=str(pk),
                    code=code,
                    url=f"https://www.instagram.com/reel/{code}/",
                    caption="",
                    duration=0.0,
                    author_username="",
                    video_url=None,
                    source_term=f"url:{code}",
                )

    @staticmethod
    def extract_code_from_url(url_or_code: str) -> str:
        """Extrai o shortcode limpo a partir de qualquer formato de link do Instagram."""
        clean = url_or_code.strip()
        match = re.search(r"/(?:reel|reels|p)/([A-Za-z0-9_-]+)", clean)
        if match:
            return match.group(1)
        return clean.strip("/?& ")

    @staticmethod
    def normalize_text(text: str) -> str:
        """Remove acentos, pontuação e normaliza para minúsculas."""
        if not text:
            return ""
        nfkd = unicodedata.normalize("NFKD", str(text).lower())
        return "".join([c for c in nfkd if not unicodedata.combining(c)])

    @classmethod
    def _split_glued_word(cls, word: str) -> list[str]:
        """Desmembra hashtags ou palavras compostas coladas (ex: 'automacaodeprocessos') em tokens conhecidos."""
        if len(word) < 6 or word in cls.COMPOUND_KNOWN_TOKENS:
            return [word]

        n = len(word)
        dp: list[list[str] | None] = [None] * (n + 1)
        dp[0] = []
        for i in range(n):
            if dp[i] is None:
                continue
            for j in range(i + 1, n + 1):
                sub = word[i:j]
                if sub in cls.COMPOUND_KNOWN_TOKENS:
                    cand = dp[i] + [sub]
                    if dp[j] is None or len(cand) < len(dp[j]):
                        dp[j] = cand

        if dp[n] is not None and len(dp[n]) >= 2:
            if any(
                t not in cls.STOP_WORDS and (len(t) >= 3 or t in cls.SHORT_NICHE_TERMS)
                for t in dp[n]
            ):
                return dp[n]
        return [word]

    @classmethod
    def extract_topic_keywords(cls, query: str) -> list[str]:
        """Extrai palavras-chave relevantes, preservando siglas (IA/AI) e desmembrando hashtags compostas."""
        clean = cls.normalize_text(query)
        raw_tokens = re.sub(r"[^\w\s]", " ", clean).split()

        expanded_tokens: list[str] = []
        for tok in raw_tokens:
            tok = cls.TYPO_NORMALIZATIONS.get(tok, tok)
            for sub in cls._split_glued_word(tok):
                sub = cls.TYPO_NORMALIZATIONS.get(sub, sub)
                if sub and sub not in cls.STOP_WORDS and (len(sub) >= 3 or sub in cls.SHORT_NICHE_TERMS):
                    expanded_tokens.append(sub)

        keywords = list(dict.fromkeys(expanded_tokens))
        if "inteligencia" in keywords and "artificial" in keywords and "ia" not in keywords:
            keywords.append("ia")
        return keywords

    @classmethod
    def _match_keyword_in_text(cls, normalized_text: str, kw: str) -> int:
        """Retorna 2 para match exato/prefixo completo, 1 para radical (5+ letras), 0 se ausente."""
        if not normalized_text or not kw:
            return 0
        if len(kw) <= 4:
            pattern = rf"(?:^|[^a-z0-9]){re.escape(kw)}(?:$|[^a-z])"
            return 2 if re.search(pattern, normalized_text) else 0

        full_pattern = rf"(?:^|[^a-z0-9]){re.escape(kw)}(?:$|[^a-z])"
        if re.search(full_pattern, normalized_text):
            return 2

        prefix_pattern = rf"(?:^|[^a-z0-9]){re.escape(kw)}"
        if re.search(prefix_pattern, normalized_text):
            return 2

        stem_pattern = rf"(?:^|[^a-z0-9]){re.escape(kw[:5])}"
        if re.search(stem_pattern, normalized_text):
            return 1
        return 0

    @classmethod
    def calculate_relevance_score(
        cls,
        media_or_caption,
        query: str,
        niche_context: str = "",
    ) -> int:
        """Calcula a pertinência temática do Reel combinando legenda e perfil do criador (0 se irrelevante)."""
        author_text = ""
        if isinstance(media_or_caption, str):
            caption = media_or_caption
        else:
            caption = getattr(media_or_caption, "caption_text", "") or ""
            if not caption and hasattr(media_or_caption, "caption") and getattr(media_or_caption, "caption"):
                caption = getattr(media_or_caption.caption, "text", "") or ""
            author_obj = getattr(media_or_caption, "user", None)
            if author_obj:
                uname = getattr(author_obj, "username", "") or ""
                fname = getattr(author_obj, "full_name", "") or ""
                author_text = cls.normalize_text(f"{uname} {fname}")

        query_keywords = cls.extract_topic_keywords(query)
        context_keywords = cls.extract_topic_keywords(niche_context) if niche_context else []
        all_keywords = list(dict.fromkeys(query_keywords + context_keywords))
        if not all_keywords:
            return 1

        normalized_caption = cls.normalize_text(caption)
        if not normalized_caption and not author_text:
            return 0

        caption_score = 0
        author_score = 0
        matched_pillars: set[str] = set()
        has_ai_intent = any(k in cls.AI_EQUIVALENT_TERMS for k in all_keywords)

        for kw in all_keywords:
            pillar = "__ai__" if kw in cls.AI_EQUIVALENT_TERMS else (kw[:5] if len(kw) >= 5 else kw)
            cap_match = cls._match_keyword_in_text(normalized_caption, kw)
            if cap_match == 2:
                caption_score += 3 if len(kw) >= 5 else 2
                matched_pillars.add(pillar)
            elif cap_match == 1:
                caption_score += 2
                matched_pillars.add(pillar)

            if author_text:
                auth_match = cls._match_keyword_in_text(author_text, kw)
                if auth_match > 0:
                    author_score += 2 if len(kw) >= 5 else 1
                    matched_pillars.add(pillar)

        if has_ai_intent and "__ai__" not in matched_pillars:
            if (
                cls._match_keyword_in_text(normalized_caption, "ai") > 0
                or "inteligencia artificial" in normalized_caption
            ):
                caption_score += 2
                matched_pillars.add("__ai__")
            elif author_text and (
                cls._match_keyword_in_text(author_text, "ai") > 0
                or cls._match_keyword_in_text(author_text, "ia") > 0
            ):
                author_score += 1
                matched_pillars.add("__ai__")

        # Se há legenda, exige pertinência mínima na própria legenda (evita férias/off-topic de criadores do nicho)
        if normalized_caption and caption_score == 0:
            return 0
        if not normalized_caption and author_score == 0:
            return 0

        total_score = caption_score + author_score
        if len(matched_pillars) >= 2:
            total_score += 4

        return total_score

    @classmethod
    def is_content_relevant(cls, media_or_caption, query: str, niche_context: str = "") -> bool:
        """Verifica se o conteúdo de um Reel é estritamente relevante para a busca informada."""
        return cls.calculate_relevance_score(media_or_caption, query, niche_context=niche_context) > 0

    @classmethod
    def _score_creator_profile(cls, user_obj, query: str, niche_context: str = "") -> int:
        """Pontua a aderência do username/full_name de um criador aos termos do nicho."""
        uname = getattr(user_obj, "username", "") or ""
        fname = getattr(user_obj, "full_name", "") or ""
        profile_text = cls.normalize_text(f"{uname} {fname}")
        if not profile_text:
            return 0

        keywords = list(
            dict.fromkeys(
                cls.extract_topic_keywords(query)
                + (cls.extract_topic_keywords(niche_context) if niche_context else [])
            )
        )
        score = 0
        matched_pillars: set[str] = set()
        for kw in keywords:
            if cls._match_keyword_in_text(profile_text, kw) > 0:
                score += 2 if len(kw) >= 5 else 1
                matched_pillars.add("__ai__" if kw in cls.AI_EQUIVALENT_TERMS else kw[:5])

        if any(k in cls.AI_EQUIVALENT_TERMS for k in keywords) and "__ai__" not in matched_pillars:
            if (
                cls._match_keyword_in_text(profile_text, "ia") > 0
                or cls._match_keyword_in_text(profile_text, "ai") > 0
            ):
                score += 1
                matched_pillars.add("__ai__")

        if len(matched_pillars) >= 2:
            score += 3
        return score

    @classmethod
    def clean_query_variations(cls, query: str) -> list[str]:
        """Gera variações curtas de alta densidade para busca no Instagram."""
        clean = query.strip()
        if not clean:
            return []

        norm_clean = cls.normalize_text(clean)
        raw_words = [
            cls.TYPO_NORMALIZATIONS.get(w, w)
            for w in re.sub(r"[^\w\s]", " ", norm_clean).split()
            if w
        ]
        keywords = cls.extract_topic_keywords(clean)

        variations: list[str] = []
        # Preserva a query original primeiro quando curta (<= 3 palavras) para assertividade na SERP/testes
        if len(raw_words) <= 3 and " " in clean:
            variations.append(clean)

        non_ai_keywords = [k for k in keywords if k not in cls.AI_EQUIVALENT_TERMS]
        has_ai = any(k in cls.AI_EQUIVALENT_TERMS for k in keywords)

        if has_ai:
            if non_ai_keywords:
                variations.append(f"{non_ai_keywords[0]} ia")
                if len(non_ai_keywords) >= 2:
                    variations.append(f"{non_ai_keywords[1]} ia")
            variations.append("inteligencia artificial")
            if len(non_ai_keywords) >= 3:
                variations.append(f"{non_ai_keywords[-1]} ia")

        if len(non_ai_keywords) >= 2:
            variations.append(f"{non_ai_keywords[0]} {non_ai_keywords[1]}")
        if len(non_ai_keywords) >= 3:
            variations.append(f"{non_ai_keywords[0]} {non_ai_keywords[2]}")
            variations.append(f"{non_ai_keywords[0]} {non_ai_keywords[1]} {non_ai_keywords[2]}")
        if len(keywords) >= 2 and not has_ai:
            variations.append(f"{keywords[0]} {keywords[1]}")
            variations.append(" ".join(keywords[:3]))

        for kw in non_ai_keywords[:3]:
            variations.append(kw)
        if not non_ai_keywords:
            for kw in keywords[:3]:
                variations.append(kw)

        if clean not in variations and len(raw_words) <= 4:
            variations.append(clean)

        return list(dict.fromkeys(v for v in variations if v))

    def _discover_users_for_variation(self, variation: str) -> list:
        """Busca usuários combinando search_users e fbsearch_topsearch_flat com cache por termo."""
        if variation in self._user_search_cache:
            return self._user_search_cache[variation]

        discovered: list = []
        seen_pks: set[str] = set()

        def _add_user(u_obj) -> None:
            pk = str(getattr(u_obj, "pk", "") or "")
            if pk and pk not in seen_pks:
                seen_pks.add(pk)
                discovered.append(u_obj)

        self.rate_limiter.wait()
        try:
            users = self.client.search_users(variation)
            if isinstance(users, list):
                for u in users:
                    _add_user(u)
        except (LoginRequired, ClientUnauthorizedError):
            raise
        except RateLimitError:
            self.rate_limiter.handle_rate_limit()
        except Exception as e:
            logger.debug(f"search_users para '{variation}' falhou: {e}")

        # Enriquece com fbsearch_topsearch_flat (costuma retornar criadores mais relevantes)
        try:
            flat_items = self.client.fbsearch_topsearch_flat(variation)
            if isinstance(flat_items, list):
                for entry in flat_items:
                    if isinstance(entry, dict) and isinstance(entry.get("user"), dict):
                        ud = entry["user"]
                        pk = str(ud.get("pk") or ud.get("id") or "")
                        uname = ud.get("username") or ""
                        if pk and uname:
                            _add_user(
                                SimpleNamespace(
                                    pk=pk,
                                    username=uname,
                                    full_name=ud.get("full_name") or "",
                                )
                            )
        except (LoginRequired, ClientUnauthorizedError):
            raise
        except Exception as e:
            logger.debug(f"fbsearch_topsearch_flat para '{variation}' falhou: {e}")

        self._user_search_cache[variation] = discovered
        return discovered

    def _fetch_creator_clips(self, user_pk: str) -> list:
        """Obtém os Reels recentes de um criador em chamada única com cache na sessão."""
        if user_pk in self._creator_clips_cache:
            return self._creator_clips_cache[user_pk]

        self.rate_limiter.wait()
        clips: list = []
        try:
            res = self.client.user_clips_paginated_v1(user_pk, amount=15)
            if isinstance(res, tuple) and len(res) == 2 and isinstance(res[0], list):
                clips = res[0]
            else:
                # Fallback para instâncias/mocks que implementam apenas user_clips_v1
                fallback_res = self.client.user_clips_v1(user_pk, amount=20)
                if isinstance(fallback_res, list):
                    clips = fallback_res
        except (LoginRequired, ClientUnauthorizedError):
            raise
        except RateLimitError:
            self.rate_limiter.handle_rate_limit()
        except Exception as e:
            logger.debug(f"Falha ao obter clips do criador PK {user_pk}: {e}")
            try:
                fallback_res = self.client.user_clips_v1(user_pk, amount=20)
                if isinstance(fallback_res, list):
                    clips = fallback_res
            except (LoginRequired, ClientUnauthorizedError):
                raise
            except Exception:
                pass

        self._creator_clips_cache[user_pk] = clips
        return clips

    def search_reels_via_niche_creators(
        self, query: str, amount: int = 15, min_taken_at: datetime | None = None
    ) -> list[ReelItem]:
        """Descobre Reels de alto engajamento através dos criadores de autoridade do nicho,
        filtrando rigorosamente por pertinência temática para evitar conteúdos pessoais ou off-topic."""
        variations = self.clean_query_variations(query)
        if self.niche_context and (
            len(variations) <= 1 or len(self.extract_topic_keywords(query)) <= 1
        ):
            for ctx_var in self.clean_query_variations(self.niche_context)[:3]:
                if ctx_var not in variations:
                    variations.append(ctx_var)

        logger.info(f"Minerando criadores de autoridade do nicho para variações: {variations[:4]}...")

        creators: list = []
        seen_creator_pks: set[str] = set()
        for var in variations[:4]:
            users = self._discover_users_for_variation(var)
            for u in users:
                u_pk = str(getattr(u, "pk", "") or "")
                if u_pk and u_pk not in seen_creator_pks:
                    seen_creator_pks.add(u_pk)
                    creators.append(u)

        if not creators:
            return []

        def _creator_priority(u_obj) -> tuple[int, int]:
            u_pk = str(getattr(u_obj, "pk", "") or "")
            cached = self._creator_clips_cache.get(u_pk)
            has_unseen = 1
            if cached is not None:
                has_unseen = 1 if any(str(getattr(c, "pk", "")) not in self._seen_pks for c in cached) else 0
            prof_score = self._score_creator_profile(u_obj, query, niche_context=self.niche_context)
            return (has_unseen, prof_score)

        creators.sort(key=_creator_priority, reverse=True)

        candidates: list[ReelItem] = []

        # Analisa os criadores melhor ranqueados do nicho
        for u in creators[:12]:
            if len(candidates) >= amount * 3:
                break

            u_pk = str(getattr(u, "pk", "") or "")
            if not u_pk:
                continue

            cached = self._creator_clips_cache.get(u_pk)
            if cached is not None and not any(
                str(getattr(c, "pk", "")) not in self._seen_pks for c in cached
            ):
                continue

            clips = self._fetch_creator_clips(u_pk)
            for c in clips:
                if not self._is_reel_or_video(c):
                    continue
                if not is_within_timeframe(getattr(c, "taken_at", None), min_taken_at):
                    continue
                pk = str(getattr(c, "pk", ""))
                if not pk or pk in self._seen_pks:
                    continue

                relevance = self.calculate_relevance_score(c, query, niche_context=self.niche_context)
                if relevance <= 0:
                    continue

                self._seen_pks.add(pk)
                item = self._parse_media_to_reel(c, source_term=f"criador:@{getattr(u, 'username', '')}")
                if not item.author_username:
                    item.author_username = getattr(u, "username", "")
                candidates.append(item)

        # Ordena os Reels estritamente temáticos pelo Viral Score (os mais virais do nicho primeiro)
        sorted_candidates = sort_reels_by_viral_score(candidates)
        results = sorted_candidates[:amount]

        logger.info(
            f"Minerados {len(results)} Reels estritamente temáticos sobre '{query}' "
            f"(de {len(candidates)} candidatos aprovados no filtro)."
        )
        return results

    def search_reels_by_keyword(
        self,
        keyword: str,
        amount: int = 20,
        min_taken_at: datetime | None = None,
        enable_creator_fallback: bool = True,
    ) -> list[ReelItem]:
        """Pesquisa Reels diretamente por termo ou palavra-chave na busca oficial do Instagram."""
        clean_kw = keyword.strip()
        if not clean_kw:
            return []

        logger.info(f"Buscando Reels por palavra-chave: '{clean_kw}' (limite: {amount})...")

        results: list[ReelItem] = []
        medias: list = []
        queries_to_try = self.clean_query_variations(clean_kw)

        if self._serp_empty_streak < 2:
            self.rate_limiter.wait()

            # Estratégia 1 (Prioritária): fbsearch_reels_v2 oficial da aba Reels com paginação
            for q_try in queries_to_try[:2]:
                try:
                    reels_max_id = None
                    rank_token = None
                    while len(medias) < amount:
                        kwargs = {}
                        if reels_max_id:
                            kwargs["reels_max_id"] = reels_max_id
                        if rank_token:
                            kwargs["rank_token"] = rank_token

                        resp = self.client.fbsearch_reels_v2(q_try, **kwargs)
                        self.rate_limiter.reset_errors()

                        batch = self._extract_medias_from_serp(resp)
                        if not batch:
                            break

                        medias.extend(batch)
                        if len(medias) >= amount or not resp.get("has_more"):
                            break

                        reels_max_id = resp.get("reels_max_id")
                        rank_token = resp.get("rank_token")
                        if not reels_max_id:
                            break
                        self.rate_limiter.wait()
                except (LoginRequired, ClientUnauthorizedError):
                    logger.error("Sessão do Instagram expirada durante fbsearch_reels_v2.")
                    raise
                except RateLimitError:
                    self.rate_limiter.handle_rate_limit()
                    break
                except Exception as err:
                    logger.warning(f"fbsearch_reels_v2 para '{q_try}' encontrou instabilidade: {err}")

                if medias:
                    break

            # Estratégia 2 (Fallback): media_search clássico
            if not medias:
                for q_try in queries_to_try[:2]:
                    try:
                        logger.info(f"Tentando fallback com media_search para '{q_try}'...")
                        medias = self.client.media_search(q_try, amount=amount)
                        if medias:
                            break
                    except (LoginRequired, ClientUnauthorizedError):
                        raise
                    except Exception as err:
                        logger.debug(f"media_search falhou para '{q_try}': {err}")

            if medias:
                self._serp_empty_streak = 0
            else:
                self._serp_empty_streak += 1
        else:
            logger.debug(
                f"Circuit breaker SERP ativo para '{clean_kw}' — pulando endpoints diretos bloqueados/vazios."
            )

        for media in medias:
            if not self._is_reel_or_video(media):
                continue

            if not is_within_timeframe(getattr(media, "taken_at", None), min_taken_at):
                continue

            pk = str(getattr(media, "pk", ""))
            if not pk or pk in self._seen_pks:
                continue

            self._seen_pks.add(pk)
            reel_item = self._parse_media_to_reel(media, source_term=f"busca:'{clean_kw}'")
            results.append(reel_item)
            if len(results) >= amount:
                break

        # Estratégia 3 (Resiliente e Temática): Se a busca direta SERP retornou menos que o desejado
        # e o Método 2 (fallback via criadores de autoridade do nicho) estiver ativo:
        if enable_creator_fallback and len(results) < amount:
            needed = amount - len(results)
            logger.info(
                f"Busca direta de Reels para '{clean_kw}' retornou {len(results)}/{amount}. "
                "Ativando Método 2 (mineração temática via criadores de autoridade do nicho)..."
            )
            niche_reels = self.search_reels_via_niche_creators(
                clean_kw, amount=needed, min_taken_at=min_taken_at
            )
            results.extend(niche_reels)
        elif not enable_creator_fallback and len(results) < amount:
            logger.info(
                f"Método 2 (fallback de criadores) desativado pelo usuário para '{clean_kw}'. "
                f"Retornando apenas {len(results)} Reels encontrados via busca direta."
            )

        # Ordena os resultados finais pelo Viral Score
        results = sort_reels_by_viral_score(results)
        logger.info(f"Encontrados {len(results)} Reels únicos e estritamente temáticos para '{clean_kw}'")
        return results

    def search_reels_by_hashtag(
        self,
        hashtag: str,
        amount: int = 20,
        min_taken_at: datetime | None = None,
        enable_creator_fallback: bool = True,
    ) -> list[ReelItem]:
        """Pesquisa Reels associados a uma hashtag com estratégia em cascata."""
        clean_tag = hashtag.lstrip("#").strip().lower()
        if not clean_tag:
            return []

        logger.info(f"Buscando Reels na hashtag #{clean_tag} (limite: {amount})...")

        results: list[ReelItem] = []
        medias: list = []

        if self._serp_empty_streak < 2 or self._tag_sections_empty_streak < 2:
            self.rate_limiter.wait()

        # Estratégia 1 (Prioritária): busca nativa via fbsearch_reels_v2 com '#tag'
        if self._serp_empty_streak < 2:
            try:
                reels_max_id = None
                rank_token = None
                tag_query = f"#{clean_tag}"
                while len(medias) < amount:
                    kwargs = {}
                    if reels_max_id:
                        kwargs["reels_max_id"] = reels_max_id
                    if rank_token:
                        kwargs["rank_token"] = rank_token

                    resp = self.client.fbsearch_reels_v2(tag_query, **kwargs)
                    self.rate_limiter.reset_errors()

                    batch = self._extract_medias_from_serp(resp)
                    if not batch:
                        break

                    medias.extend(batch)
                    if len(medias) >= amount or not resp.get("has_more"):
                        break

                    reels_max_id = resp.get("reels_max_id")
                    rank_token = resp.get("rank_token")
                    if not reels_max_id:
                        break
                    self.rate_limiter.wait()
            except (LoginRequired, ClientUnauthorizedError):
                logger.error(f"Sessão do Instagram expirada ao buscar hashtag #{clean_tag}.")
                raise
            except RateLimitError:
                self.rate_limiter.handle_rate_limit()
                return []
            except Exception as err:
                logger.debug(f"fbsearch_reels_v2 falhou para #{clean_tag}: {err}")

        # Estratégia 2 (Fallback): hashtag_medias_reels_v1 (aba clips da tag)
        tag_sections_tried = False
        if not medias and self._tag_sections_empty_streak < 2:
            tag_sections_tried = True
            try:
                logger.info(f"Recorrendo à aba clips de hashtag para #{clean_tag}...")
                medias = self.client.hashtag_medias_reels_v1(clean_tag, amount=amount)
            except (LoginRequired, ClientUnauthorizedError):
                raise
            except Exception as err:
                logger.debug(f"hashtag_medias_reels_v1 falhou para #{clean_tag}: {err}")

        # Estratégia 3 (Fallback): hashtag_medias_recent_v1
        if not medias and self._tag_sections_empty_streak < 2:
            tag_sections_tried = True
            try:
                logger.info(f"Recorrendo à aba recentes para #{clean_tag}...")
                medias = self.client.hashtag_medias_recent_v1(clean_tag, amount=amount)
            except (LoginRequired, ClientUnauthorizedError):
                raise
            except Exception as err:
                logger.debug(f"hashtag_medias_recent_v1 falhou para #{clean_tag}: {err}")

        # Estratégia 4 (Fallback): media_search textual
        if not medias and self._serp_empty_streak < 2:
            try:
                logger.info(f"Recorrendo à busca geral para #{clean_tag}...")
                medias = self.client.media_search(f"#{clean_tag}", amount=amount)
            except Exception as err:
                logger.debug(f"media_search com #{clean_tag} falhou: {err}")

        if medias:
            self._serp_empty_streak = 0
            self._tag_sections_empty_streak = 0
        else:
            if tag_sections_tried:
                self._tag_sections_empty_streak += 1
            if self._serp_empty_streak < 2:
                self._serp_empty_streak += 1

        for media in medias:
            if not self._is_reel_or_video(media):
                continue

            if not is_within_timeframe(getattr(media, "taken_at", None), min_taken_at):
                continue

            pk = str(getattr(media, "pk", ""))
            if not pk or pk in self._seen_pks:
                continue

            self._seen_pks.add(pk)
            reel_item = self._parse_media_to_reel(media, source_term=f"#{clean_tag}")
            results.append(reel_item)
            if len(results) >= amount:
                break

        # Fallback de Criadores: se a hashtag não retornou o volume desejado e o Método 2 estiver ativo:
        if enable_creator_fallback and len(results) < amount:
            needed = amount - len(results)
            logger.info(
                f"Hashtag #{clean_tag} retornou {len(results)}/{amount}. "
                "Ativando Método 2 (mineração via criadores relacionados à hashtag)..."
            )
            niche_reels = self.search_reels_via_niche_creators(
                clean_tag, amount=needed, min_taken_at=min_taken_at
            )
            results.extend(niche_reels)
        elif not enable_creator_fallback and len(results) < amount:
            logger.info(
                f"Método 2 (fallback de criadores) desativado pelo usuário para #{clean_tag}. "
                f"Retornando apenas {len(results)} Reels encontrados diretamente."
            )

        logger.info(f"Encontrados {len(results)} Reels únicos na hashtag #{clean_tag}")
        return results

    def discover_related_tags(self, keyword: str) -> list[str]:
        """Pesquisa hashtags relacionadas a um termo textual."""
        clean_keyword = keyword.lstrip("#").strip()
        self.rate_limiter.wait()

        try:
            tags = self.client.search_hashtags(clean_keyword)
            return [getattr(t, "name", "") for t in tags if getattr(t, "name", None)]
        except Exception as err:
            logger.warning(f"Erro ao pesquisar tags para '{clean_keyword}': {err}")
            return []

    def _is_reel_or_video(self, media) -> bool:
        """Verifica de forma ampla se uma mídia é um Reel/Vídeo do Instagram."""
        if getattr(media, "media_type", None) == 2:
            return True

        product_type = getattr(media, "product_type", None)
        if product_type in ("clips", "igtv"):
            return True

        duration = getattr(media, "video_duration", 0.0)
        if duration and float(duration) > 0:
            return True

        return False

    def _extract_medias_from_serp(self, serp_dict: dict) -> list:
        """Extrai nós de mídia a partir da resposta bruta de busca SERP do Instagram."""
        medias = []
        if not isinstance(serp_dict, dict):
            return medias

        # 1. Suporte prioritário a reels_serp_modules (formato oficial da aba Reels no Instagram)
        for mod in serp_dict.get("reels_serp_modules") or []:
            for item in mod.get("clips") or []:
                media_dict = item.get("media") if isinstance(item, dict) else item
                if media_dict and isinstance(media_dict, dict):
                    try:
                        medias.append(extract_media_v1(media_dict))
                    except Exception:
                        pass

        # 2. Suporte a seções e grids de layout (top_serp / media_grid)
        sections = serp_dict.get("sections") or serp_dict.get("media_grid", {}).get("sections") or []
        for section in sections:
            layout_content = section.get("layout_content") or {}
            one_by_two = layout_content.get("one_by_two_item") or {}
            clips = one_by_two.get("clips") or {}
            for item in clips.get("items") or []:
                node = item.get("media") if isinstance(item, dict) else None
                if node and isinstance(node, dict):
                    try:
                        medias.append(extract_media_v1(node))
                    except Exception:
                        pass
            for key in ("fill_items", "medias"):
                for item in layout_content.get(key) or []:
                    node = item.get("media") if isinstance(item, dict) else None
                    if node and isinstance(node, dict):
                        try:
                            medias.append(extract_media_v1(node))
                        except Exception:
                            pass

        return medias

    def _parse_media_to_reel(self, media, source_term: str) -> ReelItem:
        """Extrai os campos de interesse de uma mídia do instagrapi e calcula métricas."""
        code = getattr(media, "code", "")
        url = f"https://www.instagram.com/reel/{code}/" if code else ""
        caption = getattr(media, "caption_text", "") or ""
        duration = float(getattr(media, "video_duration", 0.0) or 0.0)
        taken_at = getattr(media, "taken_at", None)

        author_obj = getattr(media, "user", None)
        author_username = getattr(author_obj, "username", "") if author_obj else ""

        # Preserva URL direta de vídeo CDN
        video_url = getattr(media, "video_url", None)
        if not video_url and getattr(media, "video_versions", None):
            try:
                video_url = sorted(
                    media.video_versions,
                    key=lambda o: getattr(o, "height", 0) * getattr(o, "width", 0),
                )[-1].url
            except Exception:
                pass

        views = (
            getattr(media, "play_count", None)
            or getattr(media, "view_count", None)
            or getattr(media, "video_play_count", None)
            or 0
        )
        likes = getattr(media, "like_count", 0) or 0
        comments = getattr(media, "comment_count", 0) or 0
        shares = int(
            getattr(media, "reshare_count", 0)
            or getattr(media, "share_count", 0)
            or 0
        )
        saves = int(getattr(media, "save_count", 0) or 0)

        if views == 0 and likes > 0:
            views = max(likes * 5, 1)

        metrics = calculate_metrics(
            views=views,
            likes=likes,
            comments=comments,
            shares=shares,
            saves=saves,
        )

        return ReelItem(
            pk=str(getattr(media, "pk", "")),
            code=code,
            url=url,
            caption=caption,
            duration=duration,
            taken_at=taken_at,
            author_username=author_username,
            video_url=str(video_url) if video_url else None,
            metrics=metrics,
            source_term=source_term,
        )
