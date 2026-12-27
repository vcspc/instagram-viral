"""Patches de compatibilidade para instagrapi e bibliotecas de terceiros."""
import logging
import os
import shutil
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)


def _ensure_ascii_ca_bundle() -> str | None:
    """Garante um caminho puramente ASCII para o cacert.pem no Windows (evita erro curl 77)."""
    try:
        import certifi

        src_ca = Path(certifi.where())
        if not src_ca.exists():
            return None

        src_str = str(src_ca)
        if src_str.isascii():
            return src_str

        candidates = [
            Path(os.environ.get("PROGRAMDATA", "C:/ProgramData")) / "InstagramViral" / "cacert.pem",
            Path("C:/Users/Public/InstagramViral/cacert.pem"),
            Path(tempfile.gettempdir()) / "ig_cacert.pem",
        ]

        for dest in candidates:
            dest_str = str(dest)
            if not dest_str.isascii():
                continue
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                if not dest.exists() or dest.stat().st_size != src_ca.stat().st_size:
                    shutil.copyfile(src_ca, dest)
                return dest_str
            except Exception:
                continue
    except Exception as exc:
        logger.debug(f"Aviso ao preparar bundle CA ASCII: {exc}")
    return None


def apply_patches():
    """Aplica correções em tempo de execução para instagrapi, SSL/curl_cffi e PyAV."""
    # 1. Patch de password_publickeys no instagrapi (substitui o endpoint 404 qe/sync)
    try:
        from instagrapi.mixins.password import PasswordMixin

        def safe_password_publickeys(self):
            """Obtém chaves públicas de criptografia do Instagram via endpoints ativos."""
            candidate_endpoints = [
                "https://i.instagram.com/api/v1/launcher/mobileconfig/",
                "https://i.instagram.com/api/v1/qe/sync/",
            ]
            for url in candidate_endpoints:
                for sess in [self.private, self.public]:
                    try:
                        resp = sess.get(url, timeout=10)
                        kid = resp.headers.get("ig-set-password-encryption-key-id")
                        kpub = resp.headers.get("ig-set-password-encryption-pub-key")
                        if kid and kpub:
                            return int(kid), kpub
                    except Exception:
                        pass

            # Chave pública conhecida de fallback caso a rede bloqueie os endpoints pré-login
            fallback_kid = 187
            fallback_kpub = (
                "LS0tLS1CRUdJTiBQVUJMSUMgS0VZLS0tLS0KTUlJQklqQU5CZ2txaGtpRzl3MEJBUUVGQUFPQ0FROEFNSUlCQ2dL"
                "Q0FRRUF5Q2drcllIajI5eVFrVmVxdWMxMQpMTGhMOHl4bHZNeEpqVnhMSzhvcm5SdE1MNlJTbVEwR3I2bDVIdVZ1"
                "dDlhdDVHRUFKQjBxckU4Rmt1bThza1BDCjBuVTlvOWpqMklSbXl6cXpMNGV0WEhxSGVyWjdvL0JuVzdBOWd3Wmp0"
                "amFXTVlCY25qM1BjSU93TVpvcHE4OHEKNDY0NHg4VzJwcXZHQ3dZK2hJc1ptZkIrdmpLcUEwSGxoRFB3VDB3dGhp"
                "OHdabWRJRHY2Y013MEJ6NkdvTHdRWQpVRGh3Tm40WGRobmVSL1dxMU83Q1BZektVYnYraUpQVmdZSHRaWm9PUmln"
                "T1psaHlNajNmL3lDTXEvUGh0bDQ3Cnd3SXphWGlLWWZublM1N2NSOVBycW1EWnpqQTVqRTd0OTdwcndqUE9vRFFZ"
                "dXhnUVZ3b2duM2U5ZUszU21laloKeHdJREFRQUIKLS0tLS1FTkQgUFVCTElDIEtFWS0tLS0tCg=="
            )
            logger.warning("Usando chave de criptografia de fallback para o Instagram.")
            return fallback_kid, fallback_kpub

        PasswordMixin.password_publickeys = safe_password_publickeys
        logger.debug("Patch PasswordMixin.password_publickeys aplicado com sucesso.")
    except Exception as exc:
        logger.debug(f"Aviso ao aplicar patch de password_publickeys: {exc}")

    # 2. Patch de compatibilidade para PyAV (remove argumento metadata_errors depreciado)
    try:
        import av
        if hasattr(av, "open") and not getattr(av.open, "_patched", False):
            _original_av_open = av.open

            def _safe_av_open(*args, **kwargs):
                kwargs.pop("metadata_errors", None)
                return _original_av_open(*args, **kwargs)

            _safe_av_open._patched = True
            av.open = _safe_av_open
            logger.debug("Patch av.open aplicado com sucesso.")
    except Exception as exc:
        logger.debug(f"Aviso ao aplicar patch PyAV: {exc}")

    # 3. Patch SSL para curl_cffi no Windows em caminhos com acentos (erro libcurl 77)
    try:
        ascii_ca = _ensure_ascii_ca_bundle()
        if ascii_ca:
            for env_var in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
                cur_val = os.environ.get(env_var, "")
                if not cur_val or not cur_val.isascii():
                    os.environ[env_var] = ascii_ca

        from instagrapi import transports
        import requests.exceptions

        adapter_cls = getattr(transports, "_CurlH2Adapter", None)
        if adapter_cls is not None and hasattr(adapter_cls, "send"):
            orig_send = adapter_cls.send
            if not getattr(orig_send, "_patched", False):

                def _safe_curl_send(
                    self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None
                ):
                    effective_verify = verify
                    if ascii_ca and (
                        effective_verify is True
                        or (isinstance(effective_verify, str) and not effective_verify.isascii())
                    ):
                        effective_verify = ascii_ca
                    try:
                        return orig_send(
                            self,
                            request,
                            stream=stream,
                            timeout=timeout,
                            verify=effective_verify,
                            cert=cert,
                            proxies=proxies,
                        )
                    except requests.exceptions.SSLError as ssl_err:
                        logger.warning(
                            f"Falha SSL no transporte curl_cffi ({ssl_err}); tentando fallback verify=False."
                        )
                        return orig_send(
                            self,
                            request,
                            stream=stream,
                            timeout=timeout,
                            verify=False,
                            cert=cert,
                            proxies=proxies,
                        )

                _safe_curl_send._patched = True
                adapter_cls.send = _safe_curl_send
                logger.debug("Patch _CurlH2Adapter.send (SSL ASCII/fallback) aplicado com sucesso.")
    except Exception as exc:
        logger.debug(f"Aviso ao aplicar patch SSL curl_cffi: {exc}")


# Aplica automaticamente ao importar o módulo
apply_patches()
