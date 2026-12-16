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


_LOCK = Lock()
_TOKENS_ATIVOS: set[str] = set()
_SOLICITACOES: dict[str, dict[str, object]] = {}

# MOCK_CENARIO=limite: /token e /v2/situacao respondem HTTP 429 nas primeiras
# MOCK_LIMITE_N chamadas (padrão 2) de cada rota e depois funcionam.
# MOCK_LIMITE_RETRY_AFTER (opcional) envia o cabeçalho Retry-After com esse valor.
# MOCK_CENARIO=limite_post: o POST de solicitação sempre responde HTTP 429.
# MOCK_CENARIO=limite_post_n: o POST responde HTTP 429 nas primeiras MOCK_LIMITE_N chamadas
# (padrão 2, contando todos os tipos juntos) e depois funciona (teste da escada 30/240 min).
# MOCK_CENARIO=proibido_post: o POST de solicitação responde HTTP 403 (sem permissão).
# MOCK_CENARIO=vazio: o arquivo de retorno vem com "apuracao": [] (janela sem novidades; não é erro).
_CHAMADAS_LIMITADAS: dict[str, int] = {"token": 0, "situacao": 0, "post": 0}


def _cenario_atual() -> str:
    return os.getenv("MOCK_CENARIO", "sucesso").strip().lower()


def _gerar_payload_vazio_mock(cnpj_base: str, tiquete: str) -> dict[str, object]:
    """Retorno quando nada foi incluído ou atualizado na janela da consulta: apuracao vem como lista vazia."""
    agora_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "tiqueteSolicitacao": tiquete,
        "ni": cnpj_base,
        "niConsumidor": f"{cnpj_base}000100",
        "geradoEm": agora_iso,
        "apuracao": [],
    }


def _gerar_payload_debitos_mock(cnpj_base: str, tiquete: str) -> dict[str, object]:
    """
    Gera retorno de débitos com DADOS INVENTADOS, na estrutura documentada (igual à de créditos):
    raiz tiqueteSolicitacao, ni, niConsumidor, geradoEm, apuracao; apuração pa, debitos;
    débito origem, documento, chave, emissao, registro, atualizacao, cbs.
    Em cbs, apurado e saldoDevedor vêm sempre; excedente, inexigivel, suspenso,
    pgtoAntecipado e extinto são omitidos quando zero, como na API real.

    Atenção: valores inventados; não provam se pgtoAntecipado está dentro de extinto.

    As chaves e emissões são as mesmas de exemplos/notas_exemplo.json, para o resultado
    esperado do README não mudar: 1015 sem alteração, 1020 divergente (apurado e
    saldoDevedor), 1030 somente na contabilidade (não vem da API).
    """
    agora_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "tiqueteSolicitacao": tiquete,
        "ni": cnpj_base,
        "niConsumidor": f"{cnpj_base}000100",
        "geradoEm": agora_iso,
        "apuracao": [
            {
                "pa": "10/2026",
                "debitos": [
                    {
                        # Origem diferente de 0 e documento diferente de 55 (teste de "código - nome").
                        # Os campos de cbs são idênticos aos da nota 1015 de exemplo.
                        "origem": 30,
                        "documento": 91,
                        "chave": "35261012345678000199550010000001011000001015",
                        "emissao": "2026-10-15T10:30:00Z",
                        "registro": "2026-10-15T10:45:00Z",
                        "atualizacao": "2026-10-20T09:00:00Z",
                        "cbs": {
                            "apurado": 250.00,
                            "saldoDevedor": 200.00,
                            "pgtoAntecipado": 50.00,
                            "extinto": 50.00,
                        },
                    },
                    {
                        # Só apurado e saldoDevedor (teste de "ausente = 0").
                        "origem": 0,
                        "documento": 55,
                        "chave": "35261012345678000199550010000001021000001020",
                        "emissao": "2026-10-22T14:15:00Z",
                        "registro": "2026-10-22T14:30:00Z",
                        "atualizacao": "2026-10-22T14:30:00Z",
                        "cbs": {
                            "apurado": 1000.00,
                            "saldoDevedor": 1000.00,
                        },
                    },
                ],
            }
        ],
    }


def _gerar_payload_creditos_mock(cnpj_base: str, tiquete: str) -> dict[str, object]:
    """
    Gera retorno de créditos com DADOS INVENTADOS, na estrutura documentada.
    Valores zero são omitidos, exceto apurado e saldoCredor; os blocos
    apropriacao, utilizacao e naoUtilizado aparecem sempre.
    SUPOSIÇÃO A CONFIRMAR: o campo raiz do tíquete foi grafado "tiqueteSolicitacao".
    """
    agora_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "tiqueteSolicitacao": tiquete,
        "ni": cnpj_base,
        "niConsumidor": f"{cnpj_base}000100",
        "geradoEm": agora_iso,
        "apuracao": [
            {
                "pa": "10/2026",
                "creditos": [
                    {
                        # Crédito com todos os grupos opcionais preenchidos.
                        "origem": 0,
                        "documento": 55,
                        "chave": "35261098765432000188550010000002011000002015",
                        "emissao": "2026-10-05T09:00:00Z",
                        "registro": "2026-10-05T09:20:00Z",
                        "atualizacao": "2026-10-20T08:00:00Z",
                        "cbs": {
                            "apurado": 500.00,
                            "excedente": 20.00,
                            "apropriacao": {
                                "inapropriavel": 10.00,
                                "aApropriar": 100.00,
                                "apropriado": 390.00,
                                "utilizacao": {
                                    "utilizado": 300.00,
                                    "naoUtilizado": {
                                        "saldoCredor": 90.00,
                                        "pedidoRessarcimento": 40.00,
                                    },
                                },
                            },
                        },
                    },
                    {
                        # Crédito SEM campos opcionais (só os obrigatórios).
                        "origem": 0,
                        "documento": 55,
                        "chave": "35261098765432000188550010000002021000002020",
                        "emissao": "2026-10-12T15:45:00Z",
                        "registro": "2026-10-12T16:00:00Z",
                        "atualizacao": "2026-10-12T16:00:00Z",
                        "cbs": {
                            "apurado": 150.00,
                            "apropriacao": {
                                "utilizacao": {
                                    "naoUtilizado": {"saldoCredor": 150.00},
                                },
                            },
                        },
                    },
                ],
            },
            {
                "pa": "11/2026",
                "creditos": [
                    {
                        # Chave com tamanho diferente de 44 (até 100 é aceito) e saldo zerado.
                        "origem": 30,
                        "documento": 91,
                        "chave": "NFSE3526110987654320001880000000000000000000000000000031",
                        "emissao": "2026-11-03T11:10:00Z",
                        "registro": "2026-11-03T11:30:00Z",
                        "atualizacao": "2026-11-10T07:00:00Z",
                        "cbs": {
                            "apurado": 80.00,
                            "apropriacao": {
                                "suspenso": 5.00,
                                "prescrito": 2.50,
                                "apropriado": 72.50,
                                "utilizacao": {
                                    "inutilizavel": 1.00,
                                    "utilizado": 70.00,
                                    "restabelecido": 1.50,
                                    "naoUtilizado": {"saldoCredor": 0.00},
                                },
                            },
                        },
                    },
                ],
            },
        ],
    }


def _gerar_payload_pagamentos_mock(cnpj_base: str, tiquete: str) -> dict[str, object]:
    """
    Gera retorno de pagamentos com DADOS INVENTADOS, na estrutura documentada (11/12/2026):
    apuracao[]: dataArrecadacao e pagamentos[]; pagamentos[]: numeroDARF (17 dígitos),
    tipo (1 = RAD, 2 = PCONT) e composicao[]. RAD traz niAdquirente; PCONT traz niContribuinte.
    composicao[]: sequencial, pa, vencimento, principal, multa, juros, total; em RAD,
    niContribuinte e chaveDFE são opcionais.
    Esperado: 2 apurações e 3 pagamentos.
    """
    agora_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "tiqueteSolicitacao": tiquete,
        "ni": cnpj_base,
        "niConsumidor": f"{cnpj_base}000100",
        "geradoEm": agora_iso,
        "apuracao": [
            {
                "dataArrecadacao": "2026-11-25",
                "pagamentos": [
                    {
                        # RAD com os campos opcionais da composição preenchidos.
                        "numeroDARF": "07202611250000001",
                        "tipo": 1,
                        "niAdquirente": "98765432000188",
                        "composicao": [
                            {
                                "sequencial": 1,
                                "pa": "10/2026",
                                "vencimento": "2026-11-25",
                                "principal": 120.00,
                                "multa": 0.00,
                                "juros": 0.00,
                                "total": 120.00,
                                "niContribuinte": f"{cnpj_base}000100",
                                "chaveDFE": "35261012345678000199550010000003011000003015",
                            },
                        ],
                    },
                    {
                        # PCONT com duas parcelas na composição.
                        "numeroDARF": "07202611250000002",
                        "tipo": 2,
                        "niContribuinte": f"{cnpj_base}000100",
                        "composicao": [
                            {
                                "sequencial": 1,
                                "pa": "10/2026",
                                "vencimento": "2026-11-25",
                                "principal": 300.00,
                                "multa": 0.00,
                                "juros": 0.00,
                                "total": 300.00,
                            },
                            {
                                "sequencial": 2,
                                "pa": "09/2026",
                                "vencimento": "2026-10-26",
                                "principal": 50.00,
                                "multa": 1.65,
                                "juros": 0.50,
                                "total": 52.15,
                            },
                        ],
                    },
                ],
            },
            {
                "dataArrecadacao": "2026-11-26",
                "pagamentos": [
                    {
                        # RAD sem os campos opcionais da composição.
                        "numeroDARF": "07202611260000003",
                        "tipo": 1,
                        "niAdquirente": "11222333000144",
                        "composicao": [
                            {
                                "sequencial": 1,
                                "pa": "10/2026",
                                "vencimento": "2026-11-25",
                                "principal": 75.00,
                                "multa": 0.25,
                                "juros": 0.00,
                                "total": 75.25,
                            },
                        ],
                    },
                ],
            },
        ],
    }


def _gerar_payload_recolhimentos_mock(cnpj_base: str, tiquete: str) -> dict[str, object]:
    """
    Gera retorno de recolhimentos com DADOS INVENTADOS, na estrutura documentada (11/12/2026).
    A lista dentro de apuracao[] também se chama "pagamentos". Só existe tipo 1, sem
    niAdquirente e sem niContribuinte. Na composição, niFornecedor é obrigatório e chaveDFE opcional.
    Esperado: 1 apuração e 2 pagamentos.
    """
    agora_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "tiqueteSolicitacao": tiquete,
        "ni": cnpj_base,
        "niConsumidor": f"{cnpj_base}000100",
        "geradoEm": agora_iso,
        "apuracao": [
            {
                "dataArrecadacao": "2026-11-27",
                "pagamentos": [
                    {
                        "numeroDARF": "07202611270000004",
                        "tipo": 1,
                        "composicao": [
                            {
                                "sequencial": 1,
                                "pa": "10/2026",
                                "vencimento": "2026-11-25",
                                "principal": 40.00,
                                "multa": 0.40,
                                "juros": 0.10,
                                "total": 40.50,
                                "niFornecedor": "55666777000199",
                                "chaveDFE": "35261055666777000199550010000004011000004015",
                            },
                        ],
                    },
                    {
                        # Sem chaveDFE (opcional).
                        "numeroDARF": "07202611270000005",
                        "tipo": 1,
                        "composicao": [
                            {
                                "sequencial": 1,
                                "pa": "10/2026",
                                "vencimento": "2026-11-25",
                                "principal": 90.00,
                                "multa": 0.00,
                                "juros": 0.00,
                                "total": 90.00,
                                "niFornecedor": "55666777000199",
                            },
                        ],
                    },
                ],
            },
        ],
    }


# Tipos com POST próprio (/v2/{tipo}/{cnpj}) e o gerador do retorno de cada um.
GERADORES_POR_TIPO = {
    "debitos": _gerar_payload_debitos_mock,
    "creditos": _gerar_payload_creditos_mock,
    "pagamentos": _gerar_payload_pagamentos_mock,
    "recolhimentos": _gerar_payload_recolhimentos_mock,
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

    def _enviar_429(self) -> None:
        extras: dict[str, str] = {}
        retry_after = os.getenv("MOCK_LIMITE_RETRY_AFTER", "").strip()
        if retry_after:
            extras["Retry-After"] = retry_after
        self._enviar_json(429, {"message": "API rate limit exceeded"}, cabecalhos_extras=extras)

    def _responder_limite_se_preciso(self, rota_limitada: str, cenario: str = "limite") -> bool:
        """No cenário informado (padrão 'limite'), devolve 429 nas primeiras N chamadas da rota."""
        if _cenario_atual() != cenario:
            return False
        try:
            limite_n = int(os.getenv("MOCK_LIMITE_N", "2"))
        except ValueError:
            limite_n = 2
        with _LOCK:
            if _CHAMADAS_LIMITADAS[rota_limitada] >= limite_n:
                return False
            _CHAMADAS_LIMITADAS[rota_limitada] += 1
        self._enviar_429()
        return True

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

        for tipo in GERADORES_POR_TIPO:
            prefixo = f"/v2/{tipo}/"
            if rota.startswith(prefixo):
                self._handle_solicitar(rota.removeprefix(prefixo).strip(), tipo)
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
        if self._responder_limite_se_preciso("token"):
            return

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

    def _handle_solicitar(self, cnpj_base: str, tipo: str) -> None:
        if not self._validar_bearer_token():
            self._enviar_json(
                401,
                {"codigoErro": "NAO_AUTORIZADO", "mensagemErro": "Token Bearer ausente ou inválido."},
            )
            return

        content_length = int(self.headers.get("Content-Length", "0") or "0")
        corpo_bruto = self.rfile.read(content_length) if content_length > 0 else b""
        try:
            corpo = json.loads(corpo_bruto.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            corpo = None
        if not (isinstance(corpo, dict) and isinstance(corpo.get("urlRetorno"), str)):
            self._enviar_json(
                400,
                {
                    "codigoErro": "REQUISICAO_INVALIDA",
                    "mensagemErro": "Corpo da requisição inválido: envie um JSON com 'urlRetorno' (string).",
                },
            )
            return

        if _cenario_atual() == "limite_post":
            self._enviar_429()
            return

        if self._responder_limite_se_preciso("post", "limite_post_n"):
            return

        if _cenario_atual() == "proibido_post":
            self._enviar_json(
                403,
                {"codigoErro": "SEM_PERMISSAO", "mensagemErro": "Credencial sem permissão para este CNPJ."},
            )
            return

        if not (cnpj_base.isascii() and cnpj_base.isalnum() and len(cnpj_base) == 8):
            self._enviar_json(
                400,
                {
                    "codigoErro": "CNPJ_INVALIDO",
                    "mensagemErro": "Informe o CNPJ base com exatamente 8 caracteres (letras ou números).",
                },
            )
            return

        tiquete = f"tkt-{secrets.token_hex(8)}"
        arquivo_id = f"{tipo}-{secrets.token_hex(6)}.json"
        cenario_forcado = _cenario_atual()
        if cenario_forcado in ("limite", "limite_post_n"):
            # Depois dos 429 iniciais, o processamento segue como sucesso.
            cenario_forcado = "sucesso"
        if cenario_forcado == "vazio":
            payload_retorno = _gerar_payload_vazio_mock(cnpj_base, tiquete)
            cenario_forcado = "sucesso"  # o processamento termina normalmente; só o conteúdo é vazio
        else:
            payload_retorno = GERADORES_POR_TIPO[tipo](cnpj_base, tiquete)

        with _LOCK:
            _SOLICITACOES[tiquete] = {
                "tipo": tipo,
                "cnpj_base": cnpj_base,
                "consultas": 0,
                "cenario": cenario_forcado,
                "arquivo_id": arquivo_id,
                "payload_retorno": payload_retorno,
            }

        self._enviar_json(
            201,
            {
                "tiqueteSolicitacao": tiquete,
                "situacao": "PENDENTE",
                "tEASegundos": 1,
            },
        )

    def _handle_situacao(self, tiquete: str) -> None:
        if self._responder_limite_se_preciso("situacao"):
            return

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
    print("Pressione Ctrl+C para encerrar.\n")
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        print("\nEncerrando servidor mock...")
        servidor.server_close()


if __name__ == "__main__":
    main()