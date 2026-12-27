"""Testes do coletor de publicações do Instagram."""
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock
from src.instagram.collector import InstagramCollector


class TestInstagramCollector(unittest.TestCase):
    def setUp(self):
        self.mock_client = MagicMock()
        self.mock_rate_limiter = MagicMock()
        self.collector = InstagramCollector(client=self.mock_client, rate_limiter=self.mock_rate_limiter)

    def test_is_reel_or_video_variations(self):
        # 1. media_type == 2 com product_type == "clips"
        m1 = SimpleNamespace(media_type=2, product_type="clips", video_duration=30.0)
        self.assertTrue(self.collector._is_reel_or_video(m1))

        # 2. media_type == 2 com product_type == "feed" (vídeo regular que no Instagram roda como Reel)
        m2 = SimpleNamespace(media_type=2, product_type="feed", video_duration=15.0)
        self.assertTrue(self.collector._is_reel_or_video(m2))

        # 3. media_type == 1 (foto) -> não é vídeo
        m3 = SimpleNamespace(media_type=1, product_type="feed", video_duration=0.0)
        self.assertFalse(self.collector._is_reel_or_video(m3))

        # 4. media com duração positiva
        m4 = SimpleNamespace(media_type=None, product_type="unknown", video_duration=45.0)
        self.assertTrue(self.collector._is_reel_or_video(m4))

    def test_search_reels_by_keyword(self):
        sample_media = SimpleNamespace(
            pk="999111",
            code="ReelCode123",
            caption_text="Vídeo viral de teste",
            video_duration=22.0,
            taken_at=None,
            media_type=2,
            product_type="clips",
            user=SimpleNamespace(username="criador_viral"),
            play_count=150000,
            like_count=12000,
            comment_count=850,
        )
        self.mock_client.media_search.return_value = [sample_media]

        reels = self.collector.search_reels_by_keyword("confeitaria caseira", amount=10)
        self.mock_client.media_search.assert_called_once_with("confeitaria caseira", amount=10)
        self.assertEqual(len(reels), 1)
        self.assertEqual(reels[0].code, "ReelCode123")
        self.assertEqual(reels[0].author_username, "criador_viral")
        self.assertEqual(reels[0].metrics.views, 150000)

    def test_search_reels_by_hashtag_fallback(self):
        # Simula hashtag_medias_reels_v1 retornando vazio e hashtag_medias_recent_v1 trazendo o reel
        self.mock_client.hashtag_medias_reels_v1.return_value = []
        sample_media = SimpleNamespace(
            pk="888222",
            code="ReelRecent456",
            caption_text="Bolo fofinho",
            video_duration=18.0,
            taken_at=None,
            media_type=2,
            product_type="clips",
            user=SimpleNamespace(username="chef_paula"),
            view_count=80000,
            like_count=5000,
            comment_count=320,
        )
        self.mock_client.hashtag_medias_recent_v1.return_value = [sample_media]

        reels = self.collector.search_reels_by_hashtag("#boloscaseiros", amount=10)
        self.mock_client.hashtag_medias_reels_v1.assert_called_once_with("boloscaseiros", amount=10)
        self.mock_client.hashtag_medias_recent_v1.assert_called_once_with("boloscaseiros", amount=10)
        self.assertEqual(len(reels), 1)
        self.assertEqual(reels[0].code, "ReelRecent456")


    def test_search_reels_filters_by_date(self):
        from datetime import datetime, timedelta, timezone

        now = datetime.now(timezone.utc)
        min_date = now - timedelta(days=7)

        # 1 mídia recente (dentro dos 7 dias)
        media_recent = SimpleNamespace(
            pk="111",
            code="RecentCode",
            caption_text="Vídeo recente",
            video_duration=20.0,
            taken_at=now - timedelta(days=2),
            media_type=2,
            product_type="clips",
            user=SimpleNamespace(username="user1"),
            play_count=1000,
            like_count=100,
            comment_count=10,
        )

        # 1 mídia antiga (de 30 dias atrás)
        media_old = SimpleNamespace(
            pk="222",
            code="OldCode",
            caption_text="Vídeo antigo",
            video_duration=25.0,
            taken_at=now - timedelta(days=30),
            media_type=2,
            product_type="clips",
            user=SimpleNamespace(username="user2"),
            play_count=5000,
            like_count=500,
            comment_count=50,
        )

        self.mock_client.media_search.return_value = [media_recent, media_old]

        reels = self.collector.search_reels_by_keyword("marketing", amount=10, min_taken_at=min_date)
        # Deve reter apenas o recente
        self.assertEqual(len(reels), 1)
        self.assertEqual(reels[0].code, "RecentCode")

    def test_extract_topic_keywords(self):
        query = "transformação em harmonização facial com preenchimento"
        keywords = InstagramCollector.extract_topic_keywords(query)
        self.assertIn("transformacao", keywords)
        self.assertIn("harmonizacao", keywords)
        self.assertIn("facial", keywords)
        self.assertIn("preenchimento", keywords)
        self.assertNotIn("em", keywords)
        self.assertNotIn("com", keywords)

    def test_is_content_relevant(self):
        query = "transformação em harmonização facial"

        # 1. Conteúdo relevante (com hashtags e termos)
        c1 = "Resultado incrível de harmonização facial e preenchimento labial #harmonizacaofacial"
        self.assertTrue(InstagramCollector.is_content_relevant(c1, query))

        # 2. Conteúdo de transformação com stem
        c2 = "Veja essa transformação do paciente antes e depois"
        self.assertTrue(InstagramCollector.is_content_relevant(c2, query))

        # 3. Conteúdo off-topic pessoal de criador (viagem / praia)
        c3 = "Curtindo o domingo de folga na praia com a família! #viagem #ferias"
        self.assertFalse(InstagramCollector.is_content_relevant(c3, query))

        # 4. Meme ou bastidor genérico sem relação
        c4 = "Quando o colega de trabalho esquece a chave do carro kkkk #humor #meme"
        self.assertFalse(InstagramCollector.is_content_relevant(c4, query))

    def test_search_reels_via_niche_creators_filters_off_topic(self):
        # Simula criador encontrado
        mock_user = SimpleNamespace(pk="101010", username="dr_especialista")
        self.mock_client.search_users.return_value = [mock_user]

        # Simula 2 reels do criador: um técnico sobre o tema e outro off-topic pessoal
        reel_on_topic = SimpleNamespace(
            pk="555111",
            code="OnTopicReel",
            caption_text="Hoje vamos falar de harmonização facial e estética #harmonizacao",
            video_duration=30.0,
            taken_at=None,
            media_type=2,
            product_type="clips",
            user=mock_user,
            view_count=50000,
            like_count=2500,
            comment_count=180,
        )
        reel_off_topic = SimpleNamespace(
            pk="555222",
            code="OffTopicReel",
            caption_text="Passeando no parque com meu cachorro! Dia lindo!",
            video_duration=20.0,
            taken_at=None,
            media_type=2,
            product_type="clips",
            user=mock_user,
            view_count=120000,  # Vídeo pessoal que viralizou mais
            like_count=9000,
            comment_count=400,
        )

        self.mock_client.user_clips_v1.return_value = [reel_on_topic, reel_off_topic]

        results = self.collector.search_reels_via_niche_creators("harmonização facial", amount=10)

        # Deve aprovar APENAS o reel temático e descartar o off-topic
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].code, "OnTopicReel")
        self.assertEqual(results[0].author_username, "dr_especialista")

    def test_search_reels_disable_creator_fallback(self):
        # Simula busca direta retornando vazio
        self.mock_client.fbsearch_reels_v2.return_value = {"reels_serp_modules": []}
        self.mock_client.media_search.return_value = []

        from unittest.mock import patch
        with patch.object(self.collector, "search_reels_via_niche_creators") as mock_niche:
            # 1. Com enable_creator_fallback = False -> NÃO deve chamar a mineração de criadores
            res_disabled = self.collector.search_reels_by_keyword(
                "harmonização facial", amount=10, enable_creator_fallback=False
            )
            mock_niche.assert_not_called()
            self.assertEqual(len(res_disabled), 0)

            # 2. Com enable_creator_fallback = True -> DEVE chamar a mineração de criadores
            mock_niche.return_value = []
            res_enabled = self.collector.search_reels_by_keyword(
                "harmonização facial", amount=10, enable_creator_fallback=True
            )
            mock_niche.assert_called_once()

    def test_extract_topic_keywords_preserves_ia_and_splits_hashtags(self):
        kw1 = InstagramCollector.extract_topic_keywords("automação de processos com IA")
        self.assertIn("ia", kw1)
        self.assertIn("automacao", kw1)
        self.assertIn("processos", kw1)

        kw2 = InstagramCollector.extract_topic_keywords("automação com Inteligência Artificial")
        self.assertIn("inteligencia", kw2)
        self.assertIn("artificial", kw2)
        self.assertIn("ia", kw2)

        kw_tag1 = InstagramCollector.extract_topic_keywords("automacaodeprocessos")
        self.assertEqual(kw_tag1, ["automacao", "processos"])

        kw_tag2 = InstagramCollector.extract_topic_keywords("iaparaempresas")
        self.assertEqual(kw_tag2, ["ia", "empresas"])

    def test_calculate_relevance_score_blocks_false_positives_and_uses_context(self):
        # 'ia' não pode casar dentro de 'dia', 'praia' ou 'familia'
        self.assertEqual(
            InstagramCollector.calculate_relevance_score(
                "Bom dia família na praia hoje! #sol", "automação com IA"
            ),
            0,
        )
        # 'tept' não pode casar dentro de 'temptation'
        self.assertEqual(
            InstagramCollector.calculate_relevance_score(
                "Férias incríveis no Temptation Cancun Resort", "estresse pós traumático tept"
            ),
            0,
        )
        # Deve casar '#ia' e somar bônus multi-pilar quando combina automação + IA
        multi_score = InstagramCollector.calculate_relevance_score(
            "Automatize processos da sua empresa com #ia e produtividade",
            "automação de processos de empresas com Inteligência Artificial",
        )
        single_score = InstagramCollector.calculate_relevance_score(
            "Use essa dica com #ia hoje",
            "automação de processos de empresas com Inteligência Artificial",
        )
        self.assertGreater(multi_score, single_score)
        self.assertGreater(single_score, 0)

        # Criador com handle do nicho mas legenda off-topic de férias deve ser rejeitado (score 0)
        off_topic_media = SimpleNamespace(
            caption_text="Curtindo o domingo na praia com a família! #ferias",
            user=SimpleNamespace(username="automacao_ia", full_name="Automação com IA"),
        )
        self.assertEqual(
            InstagramCollector.calculate_relevance_score(off_topic_media, "automação com IA"),
            0,
        )

    def test_clean_query_variations_prioritizes_short_high_density_terms(self):
        long_query = (
            "automação de processos de empresas com Inteligência Artificial para ter mais produtividade"
        )
        variations = InstagramCollector.clean_query_variations(long_query)
        self.assertNotIn(long_query, variations)
        self.assertIn("automacao ia", variations[:3])
        self.assertIn("automacao processos", variations[:6])
        self.assertTrue(all(len(v.split()) <= 3 for v in variations))


if __name__ == "__main__":
    unittest.main()
