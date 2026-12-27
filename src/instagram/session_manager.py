"""Gerenciamento de autenticação, persistência de sessão e 2FA do Instagram."""
import base64
import json
import logging
import re
from pathlib import Path
from instagrapi import Client
from instagrapi.exceptions import (
    BadPassword,
    ChallengeRequired,
    ClientUnauthorizedError,
    LoginRequired,
    TwoFactorRequired,
)
import src.instagram.patches  # noqa: F401

logger = logging.getLogger(__name__)

DESKTOP_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36"
)
WEB_APP_ID = "936619743392459"


class InstagramSessionManager:
    """Gerencia autenticação segura, perfil estável de dispositivo e reutilização de sessões do instagrapi."""

    def __init__(
        self,
        username: str = "",
        password: str = "",
        session_dir: Path = Path("sessions"),
        sessionid: str | None = None,
        two_factor_seed: str | None = None,
        proxy: str | None = None,
    ):
        self.username = username.strip() if username else ""
        self.password = password.strip() if password else ""
        self.session_dir = Path(session_dir)
        self.sessionid = sessionid.strip() if sessionid else None
        self.two_factor_seed = two_factor_seed
        self.proxy = proxy

        clean_name = re.sub(r"[^\w.-]", "_", self.username) if self.username else "instagram"
        self.session_file = self.session_dir / f"{clean_name}.session.json"
        self.device_file = self.session_dir / f"device_{clean_name}.json"
        self.client = Client()

        # Vincula o handler interativo de verificação de segurança (Email/SMS Challenge)
        self.client.challenge_code_handler = self._challenge_code_handler

        if self.proxy:
            self.client.set_proxy(self.proxy)

        # Fixa uma identidade estável de dispositivo para que o Instagram não detecte múltiplos aparelhos novos
        self._init_stable_device()

    def _init_stable_device(self) -> None:
        """Carrega ou salva uma identidade de dispositivo fixa para este usuário."""
        self.session_dir.mkdir(parents=True, exist_ok=True)
        if self.device_file.exists():
            try:
                device_data = json.loads(self.device_file.read_text(encoding="utf-8"))
                self.client.set_settings(device_data)
                logger.debug(f"Perfil de dispositivo estável restaurado de {self.device_file.name}")
                return
            except Exception as exc:
                logger.debug(f"Aviso ao carregar dispositivo estável: {exc}")

        # Se não existe perfil salvo ainda, grava o atual para fixá-lo
        try:
            st = self.client.get_settings()
            device_profile = {
                "device_settings": st.get("device_settings"),
                "uuids": st.get("uuids"),
                "user_agent": st.get("user_agent"),
            }
            self.device_file.write_text(json.dumps(device_profile, indent=2), encoding="utf-8")
            logger.debug(f"Perfil de dispositivo estável fixado em {self.device_file.name}")
        except Exception:
            pass

    def get_authenticated_client(self) -> Client:
        """Retorna uma instância de Client autenticada e validada."""
        src.instagram.patches.apply_patches()
        self.session_dir.mkdir(parents=True, exist_ok=True)

        # 1. Tenta carregar e validar sessão existente em disco (arquivo específico ou candidato na pasta)
        candidate_sessions = []
        if self.session_file.exists():
            candidate_sessions.append(self.session_file)
        elif self.session_dir.exists():
            for f in self.session_dir.glob("*.session.json"):
                if f.is_file() and f not in candidate_sessions:
                    candidate_sessions.append(f)

        for candidate in candidate_sessions:
            logger.info(f"Testando sessão salva em {candidate}...")
            try:
                self.client.load_settings(candidate)
                # Validação leve: tenta account_info ou get_timeline_feed
                try:
                    self.client.account_info()
                except Exception:
                    self.client.get_timeline_feed()

                logger.info(f"Sessão {candidate.name} validada com sucesso!")
                self.session_file = candidate
                return self.client
            except (LoginRequired, ClientUnauthorizedError):
                logger.warning(f"Sessão salva {candidate.name} expirada ou desautenticada no Instagram.")
                # NÃO apaga o arquivo com unlink para evitar loop de novos dispositivos!
            except Exception as exc:
                logger.warning(f"Aviso ao verificar sessão {candidate.name}: {exc}")

        # 2. Se o usuário forneceu INSTAGRAM_SESSIONID, autentica via cookies web (SEM alertas de Pixel 8 Pro)
        if self.sessionid:
            logger.info("Autenticando via cookies web configurados no INSTAGRAM_SESSIONID...")
            try:
                self._apply_session_cookies(self.sessionid)
                try:
                    self.client.account_info()
                except Exception:
                    self.client.get_timeline_feed()
                self.client.dump_settings(self.session_file)
                logger.info(f"Sessão web validada com sucesso e salva em {self.session_file}")
                return self.client
            except (LoginRequired, ClientUnauthorizedError) as exc:
                logger.warning(f"INSTAGRAM_SESSIONID inválido ou expirado ({exc}).")
                if self.username and self.password:
                    logger.info("Prosseguindo para tentativa de login nativo...")
                    return self._login_fresh()
                raise RuntimeError(
                    "O cookie `INSTAGRAM_SESSIONID` configurado no arquivo .env expirou ou é inválido.\n"
                    "Abra o Instagram no navegador, copie o novo valor de 'sessionid' e atualize no .env."
                ) from exc
            except Exception as exc:
                logger.warning(f"Aviso na validação inicial do feed ({exc}). Prosseguindo sem sobrescrever sessão...")
                if not self.session_file.exists():
                    self.client.dump_settings(self.session_file)
                return self.client

        # 3. Tenta login por usuário e senha usando o dispositivo estável
        return self._login_fresh()

    def _apply_session_cookies(self, cookie_input: str) -> None:
        """Injeta cookies web sem cabeçalhos conflitantes de Android para proteger a sessão."""
        clean_input = cookie_input.strip().strip("'\"")

        cookies_dict = {}
        if ";" in clean_input or "=" in clean_input:
            for item in clean_input.split(";"):
                item = item.strip()
                if "=" in item:
                    k, v = item.split("=", 1)
                    cookies_dict[k.strip()] = v.strip()
        else:
            cookies_dict["sessionid"] = clean_input

        sessionid = cookies_dict.get("sessionid", clean_input)

        user_id = cookies_dict.get("ds_user_id")
        if not user_id:
            user_match = re.search(r"^\d+", sessionid)
            user_id = user_match.group() if user_match else "0"
            cookies_dict["ds_user_id"] = str(user_id)

        auth_data = {
            "ds_user_id": str(user_id),
            "sessionid": sessionid,
            "should_use_header_over_cookies": True,
        }
        b64part = base64.b64encode(json.dumps(auth_data).encode()).decode()

        self.client.settings["cookies"] = cookies_dict
        self.client.settings["authorization_data"] = auth_data
        self.client.init()

        for name, value in cookies_dict.items():
            self.client.private.cookies.set(name, value, domain=".instagram.com")
            self.client.public.cookies.set(name, value, domain=".instagram.com")

        self.client.private.headers.update({"Authorization": f"Bearer IGT:2:{b64part}"})
        if self.username:
            self.client.username = self.username

        self._apply_web_anti_invalidation_headers()

    def _apply_web_anti_invalidation_headers(self) -> None:
        """Substitui o User-Agent e remove cabeçalhos de Android conflitantes."""
        self.client.set_user_agent(DESKTOP_USER_AGENT)

        android_conflict_headers = [
            "X-IG-Android-ID",
            "X-Bloks-Version-Id",
            "X-Pigeon-Session-Id",
            "X-FB-HTTP-Engine",
            "X-IG-Capabilities",
            "X-Tigon-Is-Retry",
            "X-IG-Device-ID",
            "X-IG-Family-Device-ID",
        ]
        for h in android_conflict_headers:
            self.client.private.headers.pop(h, None)

        self.client.private.headers.update({
            "User-Agent": DESKTOP_USER_AGENT,
            "X-IG-App-ID": WEB_APP_ID,
            "Referer": "https://www.instagram.com/",
        })
        self.client.public.headers.update({
            "User-Agent": DESKTOP_USER_AGENT,
            "X-IG-App-ID": WEB_APP_ID,
            "Referer": "https://www.instagram.com/",
        })

    def _login_fresh(self) -> Client:
        """Executa login nativo com tratamento aprofundado para 2FA e aprovação no celular."""
        if not self.username or not self.password:
            raise ValueError(
                "Credenciais incompletas. Preencha INSTAGRAM_USERNAME e INSTAGRAM_PASSWORD no .env."
            )

        if "@" in self.username:
            print("\n" + "!" * 70)
            print("[AVISO]: Você configurou um endereço de e-mail no INSTAGRAM_USERNAME:")
            print(f"  -> '{self.username}'")
            print("O Instagram frequentemente rejeita e-mail em logins de API.")
            print("Recomendado usar o seu nome de usuário (ex: 'meu_perfil', sem @).")
            print("!" * 70 + "\n")

        clean_user = self.username.lstrip("@").strip()
        logger.info(f"Iniciando login nativo com dispositivo estável para @{clean_user}...")

        # Assegura que o challenge_code_handler está ativo antes de logar
        self.client.challenge_code_handler = self._challenge_code_handler

        try:
            self.client.login(clean_user, self.password)
        except TwoFactorRequired:
            code = self._get_two_factor_code()
            logger.info("Enviando código 2FA...")
            self.client.two_factor_login(code)
        except ChallengeRequired as err:
            logger.info("Verificação de segurança solicitada pelo Instagram...")
            code = self._challenge_code_handler(clean_user, choice="email")
            if code and code.isdigit():
                try:
                    self.client.challenge_resolve(code)
                except Exception as chal_err:
                    raise RuntimeError(
                        f"Falha ao validar código de segurança do Instagram: {chal_err}"
                    ) from err
            else:
                # Se o usuário aprovou pelo celular (sem código de 6 dígitos)
                try:
                    self.client.account_info()
                    logger.info("Dispositivo autorizado com sucesso via confirmação no celular!")
                except Exception:
                    raise RuntimeError(
                        "O Instagram solicitou aprovação no seu celular.\n"
                        "Abra o app do Instagram no celular e toque em 'Fui eu' (This Was Me) para autorizar este acesso.\n"
                        "Em seguida, tente novamente ou use o INSTAGRAM_SESSIONID para não ter alertas de aparelho."
                    ) from err
        except BadPassword as err:
            logger.error("Usuário ou senha do Instagram incorretos.")
            raise ValueError("Credenciais do Instagram inválidas. Verifique usuário e senha no .env.") from err
        except Exception as err:
            err_msg = str(err).lower()
            if "upgrade your app" in err_msg or "out of date" in err_msg or "needs_upgrade" in err_msg:
                raise RuntimeError(
                    "O Instagram exigiu verificação de segurança ou bloqueou o login por senha.\n"
                    "SOLUÇÃO RECOMENDADA (SEM ALERTAS DE APARELHO):\n"
                    "Copie o cookie 'sessionid' do seu navegador e adicione no .env: INSTAGRAM_SESSIONID=...\n"
                    "Assim o Instagram reconhece seu navegador habitual e não envia alerta de novo dispositivo!"
                ) from err
            raise

        self.client.dump_settings(self.session_file)
        logger.info(f"Nova sessão salva com sucesso em {self.session_file}")
        return self.client

    def _challenge_code_handler(self, username: str, choice=None) -> str:
        """Handler interativo com instruções claras para códigos de e-mail ou aprovação no app móvel."""
        choice_str = (
            "E-mail"
            if "email" in str(choice).lower()
            else "SMS"
            if "sms" in str(choice).lower()
            else "E-mail ou SMS"
        )
        print("\n" + "=" * 70)
        print(f"[!] Verificação de Segurança do Instagram (@{username})")
        print("    O Instagram detectou uma tentativa de login de um novo aparelho.")
        print("\n[!] O QUE FAZER AGORA:")
        print(f"    CASO 1: Se você recebeu um código de 6 dígitos por {choice_str}:")
        print("            -> Digite os 6 dígitos numéricos abaixo.")
        print("\n    CASO 2: Se o e-mail recebido foi um alerta ('Notamos um novo login de Pixel 8 Pro...') SEM código:")
        print("            -> 1. Abra o aplicativo do Instagram no seu celular.")
        print("            -> 2. Toque no aviso: 'Foi você quem tentou entrar?' e clique em 'Fui eu' (This Was Me).")
        print("            -> 3. Digite 'ok' ou pressione ENTER aqui para prosseguir.")
        print("\n    DICA DEFINITIVA (Para nunca mais receber esse alerta de Pixel 8 Pro):")
        print("    Em vez de usuário/senha, configure o INSTAGRAM_SESSIONID do seu navegador no .env.")
        print("    Como o navegador já está autorizado, o Instagram não envia nenhum alerta!")
        print("=" * 70)

        code = input("\nDigite o código de 6 dígitos (ou pressione ENTER se aprovou no celular): ").strip()
        return code

    def _get_two_factor_code(self) -> str:
        """Obtém o código 2FA via chave TOTP do .env ou solicita entrada do usuário."""
        if self.two_factor_seed:
            try:
                import pyotp
                totp = pyotp.TOTP(self.two_factor_seed.replace(" ", ""))
                code = totp.now()
                logger.info("Código 2FA gerado automaticamente via chave TOTP.")
                return code
            except Exception as err:
                logger.warning(f"Falha ao gerar código TOTP automático: {err}. Solicitando manualmente...")

        print("\n" + "=" * 50)
        print("Autenticação de Dois Fatores (2FA) necessária para o Instagram.")
        code = input("Digite o código de 6 dígitos gerado no seu app autenticador: ").strip()
        print("=" * 50 + "\n")
        return code
