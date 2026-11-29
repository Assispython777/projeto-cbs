import base64
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


def localizar_raiz_projeto() -> Path:
    raiz_candidata = Path(__file__).resolve().parent.parent
    if (raiz_candidata / ".env").exists() or (raiz_candidata / ".gitignore").exists():
        return raiz_candidata
    return Path.cwd()


def carregar_env(caminho: Path | None = None) -> None:
    """Carrega variáveis do .env (suportando UTF-8 com ou sem BOM)."""
    alvo = caminho or (localizar_raiz_projeto() / ".env")
    if not alvo.exists():
        return
    for linha in alvo.read_text(encoding="utf-8-sig").splitlines():
        linha_limpa = linha.strip()
        if not linha_limpa or linha_limpa.startswith("#") or "=" not in linha_limpa:
            continue
        chave, valor = linha_limpa.split("=", 1)
        os.environ.setdefault(chave.strip(), valor.strip().strip('"').strip("'"))


class ErroApiCBS(Exception):
    """Erro base de comunicação ou contrato com a API da CBS."""


class ErroAutenticacaoCBS(ErroApiCBS):
    """Falha na obtenção ou renovação do token OAuth2 (HTTP 400/401)."""


class ErroProcessamentoCBS(ErroApiCBS):
    """Solicitação encerrada com situação ERRO ou EXPIRADA na Receita Federal."""


class ErroTiqueteInvalidoCBS(ErroApiCBS):
    """Tíquete informado não existe ou não é mais reconhecido pela API (HTTP 404)."""


class SolicitacaoCanceladaPeloUsuarioCBS(ErroApiCBS):
    """Nova solicitação POST cancelada pelo usuário antes do consumo da cota diária."""


@dataclass(frozen=True)
class TokenAcesso:
    access_token: str
    token_type: str
    expires_in: int
    expira_em_monotonic: float

    @property
    def expirado(self) -> bool:
        return time.monotonic() >= self.expira_em_monotonic

    def mascarado(self) -> str:
        if len(self.access_token) <= 12:
            return "***"
        return f"{self.access_token[:12]}...({len(self.access_token)} chars)"


@dataclass
class EstadoTiquete:
    tiquete_solicitacao: str
    cnpj_base: str
    situacao: str
    criado_em: str
    atualizado_em: str
    tea_segundos: int = 5
    arquivo_baixado: str | None = None


class RepositorioTiquete:
    """Persiste o tíquete em disco para evitar gasto duplicado da cota diária."""

    SITUACOES_TERMINAIS: tuple[str, ...] = ("BAIXADO", "ERRO", "EXPIRADA", "INVALIDO")

    def __init__(self, caminho: Path) -> None:
        self.caminho = caminho

    def carregar_ativo(self, cnpj_base: str) -> EstadoTiquete | None:
        if not self.caminho.exists():
            return None
        try:
            dados = json.loads(self.caminho.read_text(encoding="utf-8-sig"))
        except (json.JSONDecodeError, OSError):
            return None

        if not isinstance(dados, dict):
            return None

        if dados.get("cnpj_base") != cnpj_base:
            return None
        if str(dados.get("situacao", "")).upper() in self.SITUACOES_TERMINAIS:
            return None

        tiquete = dados.get("tiquete_solicitacao")
        if not isinstance(tiquete, str) or not tiquete.strip():
            return None

        return EstadoTiquete(
            tiquete_solicitacao=tiquete.strip(),
            cnpj_base=cnpj_base,
            situacao=str(dados.get("situacao", "PENDENTE")),
            criado_em=str(dados.get("criado_em", "")),
            atualizado_em=str(dados.get("atualizado_em", "")),
            tea_segundos=int(dados.get("tea_segundos", 5)),
            arquivo_baixado=dados.get("arquivo_baixado"),
        )

    def salvar(self, estado: EstadoTiquete) -> None:
        estado.atualizado_em = datetime.now(timezone.utc).isoformat()
        conteudo = json.dumps(asdict(estado), ensure_ascii=False, indent=2)
        self.caminho.write_text(conteudo, encoding="utf-8")


class ClienteApiCBS:
    """Cliente HTTP para integração assíncrona com a Apuração Assistida da CBS V2."""

    def __init__(
        self,
        base_url: str,
        client_id: str,
        client_secret: str,
        token_url: str | None = None,
        timeout: int = 15,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token_url = (token_url or f"{self.base_url}/token").rstrip("/")
        self.client_id = client_id
        self.client_secret = client_secret
        self.timeout = timeout
        self._token_atual: TokenAcesso | None = None

    @classmethod
    def from_env(cls, caminho_env: Path | None = None) -> "ClienteApiCBS":
        carregar_env(caminho_env)
        base_url = os.getenv("CBS_BASE_URL", "").strip()
        token_url = os.getenv("CBS_TOKEN_URL", "").strip() or None
        client_id = os.getenv("CBS_CLIENT_ID", "").strip()
        client_secret = os.getenv("CBS_CLIENT_SECRET", "").strip()
        timeout = int(os.getenv("CBS_TIMEOUT", "15"))

        faltantes = [
            nome
            for nome, valor in (
                ("CBS_BASE_URL", base_url),
                ("CBS_CLIENT_ID", client_id),
                ("CBS_CLIENT_SECRET", client_secret),
            )
            if not valor
        ]
        if faltantes:
            raise ValueError(
                f"Variáveis obrigatórias ausentes no ambiente/.env: {', '.join(faltantes)}"
            )

        return cls(
            base_url=base_url,
            client_id=client_id,
            client_secret=client_secret,
            token_url=token_url,
            timeout=timeout,
        )

    def _montar_basic_auth(self) -> str:
        credenciais = f"{self.client_id}:{self.client_secret}".encode("utf-8")
        return f"Basic {base64.b64encode(credenciais).decode('ascii')}"

    def obter_token(self, forcar_renovacao: bool = False) -> TokenAcesso:
        if not forcar_renovacao and self._token_atual and not self._token_atual.expirado:
            return self._token_atual

        corpo = urlencode({"grant_type": "client_credentials"}).encode("utf-8")
        cabecalhos = {
            "Authorization": self._montar_basic_auth(),
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        }

        requisicao = Request(self.token_url, data=corpo, headers=cabecalhos, method="POST")

        try:
            with urlopen(requisicao, timeout=self.timeout) as resposta:
                dados = json.loads(resposta.read().decode("utf-8"))
        except HTTPError as exc:
            detalhe = exc.read().decode("utf-8", errors="replace")
            if exc.code in (400, 401):
                raise ErroAutenticacaoCBS(
                    f"Autenticação recusada (HTTP {exc.code}) em {self.token_url}: {detalhe}"
                ) from exc
            raise ErroApiCBS(
                f"Erro HTTP {exc.code} ao solicitar token em {self.token_url}: {detalhe}"
            ) from exc
        except URLError as exc:
            raise ErroApiCBS(
                f"Falha de conexão com {self.token_url}: {exc.reason}"
            ) from exc
        except json.JSONDecodeError as exc:
            raise ErroApiCBS(
                f"Resposta não JSON recebida de {self.token_url}: {exc}"
            ) from exc

        access_token = dados.get("access_token")
        token_type = dados.get("token_type", "Bearer")
        expires_in = dados.get("expires_in", 3600)

        if not isinstance(access_token, str) or not access_token:
            raise ErroApiCBS("Resposta de /token não contém 'access_token' válido.")

        if not isinstance(expires_in, int) or expires_in <= 0:
            expires_in = 3600

        margem = min(60, max(1, expires_in // 10))
        self._token_atual = TokenAcesso(
            access_token=access_token,
            token_type=str(token_type),
            expires_in=expires_in,
            expira_em_monotonic=time.monotonic() + (expires_in - margem),
        )
        return self._token_atual

    def _requisicao_autenticada(
        self,
        metodo: str,
        caminho: str,
        payload_json: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Executa chamada com Bearer token e renova automaticamente 1x se receber HTTP 401."""
        url = f"{self.base_url}{caminho}"
        dados_bytes = (
            json.dumps(payload_json, ensure_ascii=False).encode("utf-8")
            if payload_json is not None
            else None
        )

        for tentativa in range(2):
            token = self.obter_token(forcar_renovacao=(tentativa == 1))
            cabecalhos = {
                "Authorization": f"Bearer {token.access_token}",
                "Accept": "application/json",
            }
            if dados_bytes is not None:
                cabecalhos["Content-Type"] = "application/json; charset=utf-8"

            req = Request(url, data=dados_bytes, headers=cabecalhos, method=metodo)
            try:
                with urlopen(req, timeout=self.timeout) as resp:
                    corpo_resp = resp.read().decode("utf-8")
                    return json.loads(corpo_resp) if corpo_resp.strip() else {}
            except HTTPError as exc:
                detalhe = exc.read().decode("utf-8", errors="replace")
                if exc.code == 401 and tentativa == 0:
                    continue
                if exc.code == 401:
                    raise ErroAutenticacaoCBS(
                        f"Acesso não autorizado (HTTP 401) em {url}: {detalhe}"
                    ) from exc
                if exc.code == 404 and (
                    caminho.startswith("/v2/situacao/") or caminho.startswith("/v2/download/")
                ):
                    raise ErroTiqueteInvalidoCBS(
                        f"Tíquete inexistente na API (HTTP 404) em {url}: {detalhe}"
                    ) from exc
                raise ErroApiCBS(
                    f"Erro HTTP {exc.code} em {metodo} {url}: {detalhe}"
                ) from exc
            except URLError as exc:
                raise ErroApiCBS(f"Falha de conexão com {url}: {exc.reason}") from exc
            except json.JSONDecodeError as exc:
                raise ErroApiCBS(f"Resposta inválida (não JSON) de {url}: {exc}") from exc

        raise ErroApiCBS(f"Falha inesperada após renovação de token em {url}.")

    def solicitar_debitos(self, cnpj_base: str) -> EstadoTiquete:
        """Etapa 4.1: Solicita a geração assíncrona dos débitos de CBS (POST /v2/debitos/{cnpj})."""
        cnpj_limpo = "".join(ch for ch in cnpj_base if ch.isdigit())
        if len(cnpj_limpo) != 8:
            raise ValueError(f"CBS_CNPJ_BASE deve ter 8 dígitos numéricos (recebido: '{cnpj_base}').")

        resp = self._requisicao_autenticada("POST", f"/v2/debitos/{cnpj_limpo}")
        tiquete = resp.get("tiqueteSolicitacao")
        if not isinstance(tiquete, str) or not tiquete.strip():
            raise ErroApiCBS(f"Resposta sem 'tiqueteSolicitacao' válido: {resp}")

        tea = resp.get("tEASegundos", 5)
        tea_int = max(1, int(tea)) if isinstance(tea, (int, float)) else 5
        agora = datetime.now(timezone.utc).isoformat()

        return EstadoTiquete(
            tiquete_solicitacao=tiquete.strip(),
            cnpj_base=cnpj_limpo,
            situacao=str(resp.get("situacao", "PENDENTE")),
            criado_em=agora,
            atualizado_em=agora,
            tea_segundos=tea_int,
        )

    def consultar_situacao(self, tiquete: str) -> dict[str, Any]:
        """Etapa 4.2: Consulta o andamento do processamento (GET /v2/situacao/{tiquete})."""
        return self._requisicao_autenticada("GET", f"/v2/situacao/{tiquete}")

    def obter_url_download(self, tiquete: str) -> str:
        """Etapa 4.3: Obtém a urlAssinada temporária (GET /v2/download/{tiquete})."""
        resp = self._requisicao_autenticada("GET", f"/v2/download/{tiquete}")
        url_assinada = resp.get("urlAssinada")
        if not isinstance(url_assinada, str) or not url_assinada.strip():
            raise ErroApiCBS(f"Endpoint /download não retornou 'urlAssinada' válida: {resp}")
        return url_assinada.strip()

    def baixar_arquivo_assinado(self, url_assinada: str, pasta_saida: Path) -> Path:
        """
        Etapa 4.4: Baixa o JSON da urlAssinada SEM cabeçalho Authorization Bearer
        (regra obrigatória da Receita Federal para URLs pré-assinadas).
        """
        pasta_saida.mkdir(parents=True, exist_ok=True)
        req = Request(
            url_assinada,
            headers={"Accept": "application/json"},
            method="GET",
        )

        try:
            with urlopen(req, timeout=self.timeout) as resp:
                conteudo_bytes = resp.read()
        except HTTPError as exc:
            detalhe = exc.read().decode("utf-8", errors="replace")
            raise ErroApiCBS(
                f"Falha ao baixar arquivo da urlAssinada (HTTP {exc.code}): {detalhe}"
            ) from exc
        except URLError as exc:
            raise ErroApiCBS(f"Falha de rede ao baixar urlAssinada: {exc.reason}") from exc

        try:
            json.loads(conteudo_bytes.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ErroApiCBS(f"Arquivo baixado da urlAssinada não é um JSON válido: {exc}") from exc

        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        destino = pasta_saida / f"debitos_cbs_{timestamp}.json"
        temporario = destino.with_suffix(".json.tmp")
        temporario.write_bytes(conteudo_bytes)
        temporario.replace(destino)
        return destino


def _confirmar_consumo_cota_post(cnpj_base: str) -> bool:
    """Solicita confirmação explícita antes de disparar um novo POST que gasta cota diária."""
    print(
        f"\n[AVISO DE COTA] Esta operação enviará um novo POST (/v2/debitos/{cnpj_base}) e "
        "gastará 1 das 4 solicitações diárias permitidas pela Receita Federal."
    )
    try:
        resposta = input("Deseja confirmar e gastar 1 solicitação agora? [s/N]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return resposta in ("s", "sim")


def executar_fluxo_extracao(
    cliente: ClienteApiCBS,
    cnpj_base: str,
    repo_tiquete: RepositorioTiquete,
    pasta_saida: Path,
    max_tentativas_polling: int = 30,
    auto_confirmar: bool = False,
) -> Path:
    """
    Orquestra o fluxo completo:
    1. Autentica e obtém Bearer token.
    2. Retoma tíquete ativo existente (sem gastar cota) OU pede confirmação antes de novo POST.
    3. Faz polling respeitando tEASegundos até CONCLUIDA (ou marca INVALIDO em HTTP 404).
    4. Obtém urlAssinada e baixa o arquivo JSON sem Bearer token.
    """
    token = cliente.obter_token()
    print(f"[1/4] Token autenticado      : {token.token_type} {token.mascarado()}")

    estado = repo_tiquete.carregar_ativo(cnpj_base)
    if estado is not None:
        print(
            f"[2/4] Tíquete retomado       : {estado.tiquete_solicitacao} "
            f"(situação anterior: {estado.situacao} — sem gasto de cota)"
        )
    else:
        if not auto_confirmar and not _confirmar_consumo_cota_post(cnpj_base):
            raise SolicitacaoCanceladaPeloUsuarioCBS(
                "Solicitação cancelada pelo usuário. Nenhuma requisição POST foi enviada e a cota foi preservada."
            )
        estado = cliente.solicitar_debitos(cnpj_base)
        repo_tiquete.salvar(estado)
        print(
            f"[2/4] Nova solicitação criada: {estado.tiquete_solicitacao} "
            f"(salvo em {repo_tiquete.caminho.name})"
        )

    try:
        for tentativa in range(1, max_tentativas_polling + 1):
            resp_sit = cliente.consultar_situacao(estado.tiquete_solicitacao)
            situacao = str(resp_sit.get("situacao", "")).upper()
            estado.situacao = situacao
            repo_tiquete.salvar(estado)

            print(f"[3/4] Polling #{tentativa:02d}           : situação = {situacao}")

            if situacao == "CONCLUIDA":
                break

            if situacao in ("ERRO", "EXPIRADA"):
                cod = resp_sit.get("codigoErro", "DESCONHECIDO")
                msg = resp_sit.get("mensagemErro", "Sem detalhes.")
                raise ErroProcessamentoCBS(
                    f"Solicitação encerrada com {situacao} ({cod}): {msg}"
                )

            espera = resp_sit.get("tEASegundos", estado.tea_segundos)
            segundos = max(1, int(espera)) if isinstance(espera, (int, float)) else estado.tea_segundos
            time.sleep(segundos)
        else:
            raise ErroApiCBS(
                f"Limite de {max_tentativas_polling} consultas atingido; "
                f"tíquete '{estado.tiquete_solicitacao}' continua salvo para retomada posterior."
            )

        url_assinada = cliente.obter_url_download(estado.tiquete_solicitacao)
    except ErroTiqueteInvalidoCBS:
        estado.situacao = "INVALIDO"
        repo_tiquete.salvar(estado)
        print(
            f"[!] Tíquete '{estado.tiquete_solicitacao}' marcado como INVALIDO em "
            f"{repo_tiquete.caminho.name}. Nenhuma nova solicitação POST foi enviada."
        )
        raise

    arquivo_salvo = cliente.baixar_arquivo_assinado(url_assinada, pasta_saida)

    estado.situacao = "BAIXADO"
    estado.arquivo_baixado = str(arquivo_salvo)
    repo_tiquete.salvar(estado)

    print(f"[4/4] Arquivo JSON baixado   : {arquivo_salvo}")
    return arquivo_salvo


def main() -> None:
    raiz = localizar_raiz_projeto()
    cliente = ClienteApiCBS.from_env(raiz / ".env")
    cnpj_base = os.getenv("CBS_CNPJ_BASE", "").strip()
    pasta_saida = raiz / os.getenv("CBS_PASTA_SAIDA", "CODIGO/json_api")
    repo_tiquete = RepositorioTiquete(raiz / "tiquete_cbs.json")

    print(f"Iniciando extração CBS | Base: {cliente.base_url} | CNPJ Base: {cnpj_base}")
    try:
        executar_fluxo_extracao(
            cliente=cliente,
            cnpj_base=cnpj_base,
            repo_tiquete=repo_tiquete,
            pasta_saida=pasta_saida,
        )
    except SolicitacaoCanceladaPeloUsuarioCBS as exc:
        print(f"[CANCELADO] {exc}")
        sys.exit(0)


if __name__ == "__main__":
    main()