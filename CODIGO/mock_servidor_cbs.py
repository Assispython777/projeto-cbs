import base64
from datetime import datetime, timezone
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
from threading import Lock
from urllib.parse import parse_qs, urlparse


def localizar_env() -> Path:
    candidatos = [
        Path(".env"),
        Path(__file__).resolve().parent.parent / ".env",
    ]
    for caminho in candidatos:
        if caminho.exists():
            return caminho
    return candidatos[0]


def carregar_env(caminho: Path | None = None) -> None:
    """Carrega variáveis do .env (suportando UTF-8 com ou sem BOM)."""
    alvo = caminho or localizar_env()
    if not alvo.exists():
        return
    for linha in alvo.read_text(encoding="utf-8-sig").splitlines():
        linha_limpa = linha.strip()
        if not linha_limpa or linha_limpa.startswith("#") or "=" not in linha_limpa:
            continue
        chave, valor = linha_limpa.split("=", 1)
        os.environ.setdefault(chave.strip(), valor.strip().strip('"').strip("'"))


# Estado em memória do servidor mock (protegido por Lock para ThreadingHTTPServer)
_LOCK = Lock()
_TOKENS_ATIVOS: set[str] = set()
_SOLICITACOES: dict[str, dict[str, object]] = {}


def _gerar_payload_debitos_mock(cnpj_base: str) -> dict[str, object]:
    """Gera um retorno realista da API da CBS compatível com ler_debito.py."""
    ni_completo = f"{cnpj_base.ljust(8, '0')}000199"
    agora_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "ni": ni_completo,
        "geradoEm": agora_iso,
        "apuracao": [
            {
                "pa": "2026-10",
                "debitos": [
                    {
                        "chave": "35261012345678000199550010000001011000001015",
                        "emissao": "2026-10-15T10:30:00Z",
                        "cbs": {
                            "apurado": 250.00,
                            "extinto": 50.00,
                            "suspenso": 0.00,
                            "inexigivel": 0.00,
                            "saldoDevedor": 200.00,
                            "pgtoAntecipado": 50.00,
                            "excedente": 0.00,
                        },
                    },
                    {
                        "chave": "35261012345678000199550010000001021000001020",
                        "emissao": "2026-10-22T14:15:00Z",
                        "cbs": {
                            "apurado": 1000.00,
                            "extinto": 0.00,
                            "suspenso": 100.00,
                            "inexigivel": 0.00,
                            "saldoDevedor": 900.00,
                        },
                    },
                ],
            }
        ],
    }


class MockCBSHandler(BaseHTTPRequestHandler):
    """Simulador local da API V2 da Apuração Assistida da CBS (Receita Federal)."""

    server_version = "MockReceitaCBS/2.0"

    def _enviar_json(
        self,
        status: int,
        payload: dict[str, object],
        cabecalhos_extras: dict[str, str] | None = None,
    ) -> None:
        corpo = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(corpo)))
        if cabecalhos_extras:
            for nome, valor in cabecalhos_extras.items():
                self.send_header(nome, valor)
        self.end_headers()
        self.wfile.write(corpo)

    def _validar_basic_auth(self) -> tuple[bool, str]:
        auth_header = self.headers.get("Authorization", "")
        if not auth_header.lower().startswith("basic "):
            return False, "Cabeçalho Authorization Basic ausente."

        token_b64 = auth_header[6:].strip()
        try:
            decodificado = base64.b64decode(token_b64).decode("utf-8")
        except Exception:
            return False, "Credenciais Basic Auth em Base64 inválido."

        if ":" not in decodificado:
            return False, "Formato esperado: client_id:client_secret."

        client_id_recebido, client_secret_recebido = decodificado.split(":", 1)
        client_id_esperado = os.getenv("CBS_CLIENT_ID", "")
        client_secret_esperado = os.getenv("CBS_CLIENT_SECRET", "")

        if not client_id_esperado or not client_secret_esperado:
            return False, "Credenciais não configuradas no .env do servidor mock."

        id_valido = hmac.compare_digest(client_id_recebido, client_id_esperado)
        secret_valido = hmac.compare_digest(client_secret_recebido, client_secret_esperado)

        if not (id_valido and secret_valido):
            return False, "client_id ou client_secret inválidos."

        return True, "OK"

    def _validar_bearer_token(self) -> bool:
        auth_header = self.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            return False
        token = auth_header[7:].strip()
        with _LOCK:
            return token in _TOKENS_ATIVOS

    def do_POST(self) -> None:
        rota = urlparse(self.path).path.rstrip("/")

        if rota == "/token":
            self._handle_token()
            return

        if rota.startswith("/v2/debitos/"):
            cnpj_base = rota.removeprefix("/v2/debitos/").strip()
            self._handle_solicitar_debitos(cnpj_base)
            return

        self._enviar_json(
            404,
            {"codigoErro": "NAO_ENCONTRADO", "mensagemErro": f"Rota POST '{rota}' não encontrada."},
        )

    def do_GET(self) -> None:
        rota = urlparse(self.path).path.rstrip("/")

        if rota.startswith("/v2/situacao/"):
            tiquete = rota.removeprefix("/v2/situacao/").strip()
            self._handle_situacao(tiquete)
            return

        if rota.startswith("/v2/download/"):
            tiquete = rota.removeprefix("/v2/download/").strip()
            self._handle_download(tiquete)
            return

        if rota.startswith("/storage/"):
            arquivo_id = rota.removeprefix("/storage/").strip()
            self._handle_storage_assinado(arquivo_id)
            return

        self._enviar_json(
            404,
            {"codigoErro": "NAO_ENCONTRADO", "mensagemErro": f"Rota GET '{rota}' não encontrada."},
        )

    def _handle_token(self) -> None:
        auth_ok, motivo_auth = self._validar_basic_auth()
        if not auth_ok:
            self._enviar_json(
                401,
                {"error": "invalid_client", "error_description": motivo_auth},
                cabecalhos_extras={"WWW-Authenticate": 'Basic realm="PilotoCBS"'},
            )
            return

        content_length = int(self.headers.get("Content-Length", "0"))
        corpo_bruto = self.rfile.read(content_length).decode("utf-8", errors="replace")
        params = parse_qs(corpo_bruto)

        if params.get("grant_type", []) != ["client_credentials"]:
            self._enviar_json(
                400,
                {
                    "error": "unsupported_grant_type",
                    "error_description": "Esperado grant_type=client_credentials no corpo form-urlencoded.",
                },
            )
            return

        token_gerado = f"mock_cbs_{secrets.token_urlsafe(24)}"
        with _LOCK:
            _TOKENS_ATIVOS.add(token_gerado)

        self._enviar_json(
            200,
            {
                "access_token": token_gerado,
                "token_type": "Bearer",
                "expires_in": 3600,
            },
        )

    def _handle_solicitar_debitos(self, cnpj_base: str) -> None:
        if not self._validar_bearer_token():
            self._enviar_json(
                401,
                {"codigoErro": "NAO_AUTORIZADO", "mensagemErro": "Token Bearer ausente ou inválido."},
            )
            return

        if not (cnpj_base.isdigit() and len(cnpj_base) == 8):
            self._enviar_json(
                400,
                {
                    "codigoErro": "CNPJ_INVALIDO",
                    "mensagemErro": "Informe o CNPJ base com exatamente 8 dígitos numéricos.",
                },
            )
            return

        tiquete = f"tkt-{secrets.token_hex(8)}"
        arquivo_id = f"debitos-{secrets.token_hex(6)}.json"
        cenario_forcado = os.getenv("MOCK_CENARIO", "sucesso").strip().lower()

        with _LOCK:
            _SOLICITACOES[tiquete] = {
                "cnpj_base": cnpj_base,
                "consultas": 0,
                "cenario": cenario_forcado,
                "arquivo_id": arquivo_id,
                "payload_retorno": _gerar_payload_debitos_mock(cnpj_base),
            }

        self._enviar_json(
            202,
            {
                "tiqueteSolicitacao": tiquete,
                "situacao": "PENDENTE",
                "tEASegundos": 1,
            },
        )

    def _handle_situacao(self, tiquete: str) -> None:
        if not self._validar_bearer_token():
            self._enviar_json(
                401,
                {"codigoErro": "NAO_AUTORIZADO", "mensagemErro": "Token Bearer ausente ou inválido."},
            )
            return

        with _LOCK:
            registro = _SOLICITACOES.get(tiquete)
            if registro is None:
                self._enviar_json(
                    404,
                    {"codigoErro": "TIQUETE_INEXISTENTE", "mensagemErro": f"Tíquete '{tiquete}' não encontrado."},
                )
                return

            registro["consultas"] = int(registro["consultas"]) + 1
            consulta_num = int(registro["consultas"])
            cenario = str(registro["cenario"])

        if consulta_num == 1:
            self._enviar_json(200, {"situacao": "PENDENTE", "tEASegundos": 1})
            return

        if consulta_num == 2:
            self._enviar_json(200, {"situacao": "EM_PROCESSAMENTO", "tEASegundos": 1})
            return

        if cenario == "erro":
            self._enviar_json(
                200,
                {
                    "situacao": "ERRO",
                    "codigoErro": "ERRO_INTERNO",
                    "mensagemErro": "Falha simulada no processamento da apuração CBS.",
                },
            )
            return

        if cenario == "expirada":
            self._enviar_json(
                200,
                {
                    "situacao": "EXPIRADA",
                    "codigoErro": "EXPIRADA",
                    "mensagemErro": "Tempo limite de processamento excedido (240 minutos).",
                },
            )
            return

        self._enviar_json(200, {"situacao": "CONCLUIDA"})

    def _handle_download(self, tiquete: str) -> None:
        if not self._validar_bearer_token():
            self._enviar_json(
                401,
                {"codigoErro": "NAO_AUTORIZADO", "mensagemErro": "Token Bearer ausente ou inválido."},
            )
            return

        with _LOCK:
            registro = _SOLICITACOES.get(tiquete)
            if registro is None:
                self._enviar_json(
                    404,
                    {"codigoErro": "TIQUETE_INEXISTENTE", "mensagemErro": f"Tíquete '{tiquete}' não encontrado."},
                )
                return

            if int(registro["consultas"]) < 3 or str(registro["cenario"]) != "sucesso":
                self._enviar_json(
                    409,
                    {
                        "codigoErro": "ARQUIVO_INDISPONIVEL",
                        "mensagemErro": "A solicitação ainda não está com situação CONCLUIDA.",
                    },
                )
                return

            arquivo_id = str(registro["arquivo_id"])

        host = self.headers.get("Host", "127.0.0.1:8000")
        url_assinada = f"http://{host}/storage/{arquivo_id}?X-Amz-Signature={secrets.token_hex(16)}"
        self._enviar_json(
            200,
            {
                "urlAssinada": url_assinada,
                "urlAssinadaExpiraEm": "2026-12-31T23:59:59Z",
            },
        )

    def _handle_storage_assinado(self, arquivo_id: str) -> None:
        # Regra oficial RFB: URL assinada NÃO aceita cabeçalho Authorization Bearer
        if "Authorization" in self.headers:
            self._enviar_json(
                400,
                {
                    "codigoErro": "CABECALHO_PROIBIDO",
                    "mensagemErro": "Não envie cabeçalho Authorization ao consumir a urlAssinada.",
                },
            )
            return

        with _LOCK:
            alvo = next(
                (reg for reg in _SOLICITACOES.values() if reg.get("arquivo_id") == arquivo_id),
                None,
            )

        if alvo is None:
            self._enviar_json(
                404,
                {"codigoErro": "ARQUIVO_EXPIRADO", "mensagemErro": "URL assinada inválida ou expirada."},
            )
            return

        payload = alvo["payload_retorno"]
        assert isinstance(payload, dict)
        self._enviar_json(200, payload)

    def log_message(self, format: str, *args: object) -> None:
        print(f"[MOCK CBS] {self.address_string()} - {format % args}")


def main() -> None:
    carregar_env()
    host = "127.0.0.1"
    porta = 8000
    servidor = ThreadingHTTPServer((host, porta), MockCBSHandler)
    print(f"Servidor Mock CBS ativo em http://{host}:{porta}")
    print("Rotas disponíveis:")
    print("  POST /token")
    print("  POST /v2/debitos/{cnpj_base}")
    print("  GET  /v2/situacao/{tiqueteSolicitacao}")
    print("  GET  /v2/download/{tiqueteSolicitacao}")
    print("  GET  /storage/{arquivo} (URL assinada sem Bearer)")
    print("Pressione Ctrl+C para encerrar.\n")
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        print("\nEncerrando servidor mock...")
        servidor.server_close()


if __name__ == "__main__":
    main()