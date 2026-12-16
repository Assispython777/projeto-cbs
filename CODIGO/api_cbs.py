import base64
import calendar
import csv
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import errno
from http.client import HTTPException
import json
import math
import os
from pathlib import Path
import re
import socket
import sys
import time
import traceback
from typing import Any, Callable, TypeVar
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

from cbs_tabelas import limpar_ni

T = TypeVar("T")

# Ritmo das consultas e tratamento de HTTP 429 (limite de requisições).
INTERVALO_CONSULTA_PADRAO = 60          # segundos entre consultas de situação
INTERVALO_CONSULTA_MINIMO = 30          # piso de CBS_INTERVALO_CONSULTA
ESPERAS_APOS_429: tuple[int, ...] = (60, 120, 240, 480, 600)  # espera progressiva (teto 600 s)
ESPERA_MINIMA_APOS_429 = 60             # nunca tentar de novo antes disso
TEMPO_MAXIMO_ESPERA_SEGUNDOS = 250 * 60  # a Receita informa processamento de até 240 min
ESPERA_MAXIMA_ENTRE_CONSULTAS = 600     # teto da espera entre duas consultas, mesmo com tEASegundos alto
HOSTS_LOCAIS = ("127.0.0.1", "localhost", "::1")

# Intervalos entre solicitações (POST) e escada de espera para erro no /token e no POST.
PAUSA_ENTRE_TIPOS_MINUTOS = 15          # modo "todos": pausa entre duas solicitações (POST) seguidas
ESPERA_ERRO_1_MINUTOS = 30              # 1º erro (HTTP 429 ou falha de conexão/timeout)
ESPERA_ERRO_2_MINUTOS = 240             # 2º erro
ESPERAS_ESCADA_MINUTOS: tuple[int, ...] = (ESPERA_ERRO_1_MINUTOS, ESPERA_ERRO_2_MINUTOS)
ERROS_ATE_PARAR = len(ESPERAS_ESCADA_MINUTOS) + 1  # no 3º erro o programa para
STATUS_SEM_REPETICAO: tuple[int, ...] = (401, 403, 404)  # credencial, permissão, URL: param na hora
CAUSAS_SEM_REPETICAO: dict[int, str] = {
    401: "Credencial recusada (HTTP 401): confira CBS_CLIENT_ID e CBS_CLIENT_SECRET no .env "
         "(gerar um par novo invalida o anterior).",
    403: "Sem permissão (HTTP 403): a credencial não tem acesso a esta API ou a este CNPJ. "
         "Confira a autorização no Portal do Contribuinte.",
    404: "Endereço não encontrado (HTTP 404): confira CBS_BASE_URL e CBS_TOKEN_URL no .env.",
}
TIPO_TODOS = "todos"                    # argumento: débitos, créditos, pagamentos e recolhimentos

# Cota oficial: 4 solicitações (POST) por dia, por credencial e por API. Débitos, créditos,
# pagamentos e recolhimentos têm cotas separadas. A cota zera à meia-noite.
# A documentação não diz o fuso da meia-noite: tratamos como horário de Brasília.
COTA_DIARIA_POR_API = 4
RESULTADOS_QUE_GASTAM_COTA: tuple[str, ...] = ("aceita", "erro_incerto")
DICA_429_POST = (
    "Se a causa for a cota diária (4 solicitações por dia nesta API), ela volta à meia-noite "
    "(horário de Brasília)."
)

# Janela da consulta: traz o que mudou desde a última consulta concluída, limitado aos últimos
# 8 dias contando hoje (início = hoje - 7 dias, às 00:00). Sem consulta concluída nos últimos
# 3 meses, começa no dia 1º do mês corrente. Horário de Brasília com UTC-3 fixo: zoneinfo
# falha no Windows sem o pacote tzdata, e o Brasil não tem horário de verão desde 2019.
FUSO_BRASILIA = timezone(timedelta(hours=-3), "BRT")
DIAS_ANTES_DE_HOJE_NA_JANELA = 7
MESES_SEM_CONSULTA_ATE_REINICIAR = 3

# Tempo limite das chamadas HTTP (CBS_TIMEOUT). Sem a variável, o POST de solicitação usa 60 s,
# para não cortar uma resposta lenta que já pode ter gastado cota.
TIMEOUT_PADRAO_SEGUNDOS = 15
TIMEOUT_POST_PADRAO_SEGUNDOS = 60
# Falhas que acontecem ANTES de o POST sair da máquina (conexão recusada, rede ou host inalcançável).
ERRNOS_ANTES_DE_ENVIAR = {errno.ECONNREFUSED, errno.ENETUNREACH, errno.EHOSTUNREACH}
WINERRORS_ANTES_DE_ENVIAR = {10061, 10051, 10065}  # Windows: recusada, rede e host inalcançáveis
AVISO_RESULTADO_INCERTO = (
    "a solicitação pode ter chegado à Receita e gastado cota; confira o painel/arquivos "
    "antes de tentar de novo"
)

# Registro local das solicitações (POST): só acrescenta linhas; sem NI, CNPJ ou chave.
ARQUIVO_LOG_SOLICITACOES = "CODIGO/log_solicitacoes.csv"
CABECALHO_LOG_SOLICITACOES: tuple[str, ...] = ("data_hora", "tipo", "resultado", "tiquete")
FORMATO_DATA_HORA_LOG = "%d/%m/%Y %H:%M:%S"  # hora local desta máquina
TAMANHO_TIQUETE_LOG = 8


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


@dataclass(frozen=True)
class TipoConsulta:
    """Configuração de cada tipo de extração (débitos, créditos, pagamentos ou recolhimentos)."""

    nome: str
    rotulo: str
    arquivo_tiquete: str
    variavel_pasta: str
    pasta_padrao: str
    prefixo_arquivo: str
    nome_lista: str  # nome da lista de itens dentro de cada apuracao[] do retorno


# Cada tipo tem o seu POST (/v2/{nome}/{cnpj}). Situação e download usam os mesmos endpoints
# para todos (/v2/situacao e /v2/download); para créditos isso foi confirmado em teste real.
# A ordem abaixo é a ordem do modo "todos".
TIPOS_CONSULTA: dict[str, TipoConsulta] = {
    "debitos": TipoConsulta(
        nome="debitos",
        rotulo="débitos",
        arquivo_tiquete="tiquete_cbs.json",
        variavel_pasta="CBS_PASTA_SAIDA",
        pasta_padrao="CODIGO/json_api",
        prefixo_arquivo="debitos_cbs_",
        nome_lista="debitos",
    ),
    "creditos": TipoConsulta(
        nome="creditos",
        rotulo="créditos",
        arquivo_tiquete="tiquete_cbs_creditos.json",
        variavel_pasta="CBS_PASTA_SAIDA_CREDITOS",
        pasta_padrao="CODIGO/json_api_creditos",
        prefixo_arquivo="creditos_cbs_",
        nome_lista="creditos",
    ),
    "pagamentos": TipoConsulta(
        nome="pagamentos",
        rotulo="pagamentos",
        arquivo_tiquete="tiquete_cbs_pagamentos.json",
        variavel_pasta="CBS_PASTA_SAIDA_PAGAMENTOS",
        pasta_padrao="CODIGO/json_api_pagamentos",
        prefixo_arquivo="pagamentos_cbs_",
        nome_lista="pagamentos",
    ),
    "recolhimentos": TipoConsulta(
        nome="recolhimentos",
        rotulo="recolhimentos",
        arquivo_tiquete="tiquete_cbs_recolhimentos.json",
        variavel_pasta="CBS_PASTA_SAIDA_RECOLHIMENTOS",
        pasta_padrao="CODIGO/json_api_recolhimentos",
        prefixo_arquivo="recolhimentos_cbs_",
        nome_lista="pagamentos",  # em recolhimentos, a lista dentro de apuracao[] também se chama "pagamentos"
    ),
}
TIPO_PADRAO = "debitos"


def obter_tipo_consulta(tipo: str) -> TipoConsulta:
    if tipo not in TIPOS_CONSULTA:
        opcoes = ", ".join(TIPOS_CONSULTA)
        raise ValueError(f"Tipo de consulta inválido: '{tipo}'. Use um destes: {opcoes}.")
    return TIPOS_CONSULTA[tipo]


def _resumir_corpo_erro(corpo: str, limite: int = 200) -> str:
    """Resume o corpo de uma resposta de erro sem despejar dados do contribuinte."""
    try:
        dados = json.loads(corpo)
    except json.JSONDecodeError:
        dados = None

    if isinstance(dados, dict):
        campos_diagnostico = ("codigoErro", "mensagemErro", "error", "error_description", "message")
        partes = [f"{campo}={dados[campo]}" for campo in campos_diagnostico if campo in dados]
        if partes:
            return "; ".join(partes)
        return f"corpo JSON sem código de erro (campos: {', '.join(sorted(dados)) or 'nenhum'})"

    texto = " ".join(corpo.split())
    if len(texto) <= limite:
        return texto or "corpo vazio"
    return f"{texto[:limite]}... ({len(texto)} caracteres)"


def _listar_campos(resp: dict[str, Any]) -> str:
    return ", ".join(sorted(resp)) or "nenhum"


def mascarar_cnpj(cnpj: str) -> str:
    """Mostra só o início e o fim do CNPJ (ex.: 12****78)."""
    cnpj_limpo = limpar_ni(cnpj)
    if len(cnpj_limpo) < 4:
        return "****"
    return f"{cnpj_limpo[:2]}{'*' * (len(cnpj_limpo) - 4)}{cnpj_limpo[-2:]}"


def _mascarar_url(url: str) -> str:
    """
    Esconde o CNPJ das URLs de solicitação antes de exibi-las.
    Os tipos vêm de TIPOS_CONSULTA, para um tipo novo nunca ficar sem máscara.
    O CNPJ pode ter letras: nunca filtrar só os dígitos.
    """
    tipos = "|".join(re.escape(nome) for nome in TIPOS_CONSULTA)
    return re.sub(
        rf"(/v2/(?:{tipos})/)([0-9A-Za-z]+)",
        lambda m: f"{m.group(1)}{mascarar_cnpj(m.group(2))}",
        url,
    )


def ler_retry_after(cabecalhos: Any) -> float | None:
    """Lê o cabeçalho Retry-After (segundos ou data HTTP). None se ausente ou inválido."""
    if cabecalhos is None:
        return None
    valor = cabecalhos.get("Retry-After")
    if not valor:
        return None
    valor = str(valor).strip()
    try:
        return max(0.0, float(valor))
    except ValueError:
        pass
    try:
        data = parsedate_to_datetime(valor)
    except (TypeError, ValueError):
        return None
    if data is None:
        return None
    if data.tzinfo is None:
        data = data.replace(tzinfo=timezone.utc)
    return max(0.0, (data - datetime.now(timezone.utc)).total_seconds())


def calcular_espera_429(numero_do_429: int, retry_after: float | None) -> int:
    """
    Espera antes de repetir uma chamada que recebeu HTTP 429.
    Com Retry-After: respeita o valor, mas nunca menos de 60 s.
    Sem Retry-After: 60, 120, 240, 480 e depois 600 s (teto).
    """
    if retry_after is not None:
        return max(ESPERA_MINIMA_APOS_429, math.ceil(retry_after))
    indice = min(max(numero_do_429, 1), len(ESPERAS_APOS_429)) - 1
    return ESPERAS_APOS_429[indice]


def ler_intervalo_consulta() -> int:
    """Lê CBS_INTERVALO_CONSULTA (padrão 60 s, nunca abaixo de 30 s)."""
    bruto = os.getenv("CBS_INTERVALO_CONSULTA", "").strip()
    if not bruto:
        return INTERVALO_CONSULTA_PADRAO
    try:
        valor = int(bruto)
    except ValueError:
        print(
            f"[AVISO] CBS_INTERVALO_CONSULTA inválido ('{bruto}'); "
            f"usando {INTERVALO_CONSULTA_PADRAO} s."
        )
        return INTERVALO_CONSULTA_PADRAO
    if valor < INTERVALO_CONSULTA_MINIMO:
        print(
            f"[AVISO] CBS_INTERVALO_CONSULTA={valor} está abaixo do mínimo; "
            f"usando {INTERVALO_CONSULTA_MINIMO} s."
        )
        return INTERVALO_CONSULTA_MINIMO
    return valor


def ler_espera_teste(base_url: str) -> float | None:
    """
    Lê CBS_ESPERA_TESTE (segundos reais de cada espera, só para testes locais).
    É ignorada quando a API não está em 127.0.0.1/localhost, para nunca
    acelerar chamadas à Receita.
    """
    bruto = os.getenv("CBS_ESPERA_TESTE", "").strip()
    if not bruto:
        return None
    host = (urlparse(base_url).hostname or "").lower()
    if host not in HOSTS_LOCAIS:
        print("[AVISO] CBS_ESPERA_TESTE ignorada: só vale com o servidor local de teste.")
        return None
    try:
        return max(0.0, float(bruto))
    except ValueError:
        print(f"[AVISO] CBS_ESPERA_TESTE inválida ('{bruto}'); ignorada.")
        return None


def descrever_local_erro(exc: BaseException) -> list[str]:
    """Linhas curtas para ler o erro: onde ele foi levantado (arquivo, linha, função) e a causa original."""
    linhas: list[str] = []
    quadros = traceback.extract_tb(exc.__traceback__)
    if quadros:
        ultimo = quadros[-1]
        linhas.append(f"[ONDE]  {Path(ultimo.filename).name}, linha {ultimo.lineno}, em {ultimo.name}()")
    causa = exc.__cause__
    if causa is not None:
        linhas.append(f"[CAUSA] {type(causa).__name__}: {causa}")
    return linhas


def modo_depuracao() -> bool:
    return os.getenv("CBS_DEBUG", "").strip() == "1"


def formatar_duracao(segundos: float) -> str:
    total = int(max(0, segundos))
    horas, resto = divmod(total, 3600)
    minutos, seg = divmod(resto, 60)
    return f"{horas:02d}:{minutos:02d}:{seg:02d}"


def resumir_retorno(arquivo: Path, nome_lista: str) -> tuple[int, int] | None:
    """
    Conta apurações e itens do arquivo de retorno; None se o formato for inesperado.
    nome_lista é a lista dentro de cada apuracao[] (TipoConsulta.nome_lista): em recolhimentos
    ela se chama "pagamentos", não "recolhimentos".
    """
    try:
        dados = json.loads(arquivo.read_bytes().decode("utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    apuracoes = dados.get("apuracao") if isinstance(dados, dict) else None
    if not isinstance(apuracoes, list):
        return None
    total = 0
    for apuracao in apuracoes:
        itens = apuracao.get(nome_lista) if isinstance(apuracao, dict) else None
        if not isinstance(itens, list):
            return None
        total += len(itens)
    return len(apuracoes), total


def informar_conteudo_retorno(painel: "Painel", arquivo: Path, config: "TipoConsulta") -> None:
    """Mostra o que veio no arquivo e avisa, sem tratar como erro, quando o retorno está vazio."""
    resumo = resumir_retorno(arquivo, config.nome_lista)
    if resumo is None:
        painel.mensagem(
            "      [AVISO] Não foi possível contar o conteúdo: o formato é diferente do documentado. "
            "Confira o arquivo."
        )
        return
    qtd_apuracoes, qtd_itens = resumo
    painel.mensagem(f"      Conteúdo: {qtd_apuracoes} apuração(ões) e {qtd_itens} item(ns) de {config.rotulo}.")
    if qtd_itens == 0:
        painel.mensagem(
            f"      [AVISO] RETORNO VAZIO: nenhum item de {config.rotulo} foi incluído ou atualizado na janela desta consulta.\n"
            "      Isso NÃO é erro. Sem consulta concluída nos últimos 3 meses, a janela começa no 1º dia do mês\n"
            "      corrente; nas consultas seguintes, vai da última consulta concluída, limitada aos últimos\n"
            "      8 dias contando hoje.\n"
            "      Guarde o arquivo: as próximas consultas trazem só as novidades."
        )


class Relogio:
    """
    Mede o tempo decorrido e faz as esperas.
    No modo de teste (CBS_ESPERA_TESTE), cada espera real dura no máximo o valor
    configurado, mas o tempo é contado como se a espera completa tivesse ocorrido.
    """

    def __init__(self, espera_teste: float | None = None) -> None:
        self.espera_teste = espera_teste
        self._deslocamento = 0.0

    def agora(self) -> float:
        return time.monotonic() + self._deslocamento

    def dormir(self, segundos: float, ao_tique: Callable[[float], None] | None = None) -> None:
        """Espera; com ao_tique, chama a função a cada segundo com o tempo que falta."""
        if segundos <= 0:
            return
        real = segundos if self.espera_teste is None else min(segundos, self.espera_teste)
        if ao_tique is None or real <= 0:
            time.sleep(real)
        else:
            fator = segundos / real  # no modo de teste, mostra a espera completa encurtada
            fim = time.monotonic() + real
            while (restante := fim - time.monotonic()) > 0:
                ao_tique(restante * fator)
                time.sleep(min(1.0, restante))
        if self.espera_teste is not None:
            self._deslocamento += segundos - real


class Painel:
    """Escreve as etapas no terminal; a linha da etapa 4 é atualizada no lugar."""

    def __init__(self) -> None:
        self.dinamico = sys.stdout.isatty()
        self._linha_aberta = False
        self._largura = 0

    def atualizar(self, texto: str) -> None:
        if not self.dinamico:
            print(texto, flush=True)
            return
        print("\r" + texto.ljust(self._largura), end="", flush=True)
        self._largura = len(texto)
        self._linha_aberta = True

    def mensagem(self, texto: str) -> None:
        self.fechar()
        print(texto, flush=True)

    def fechar(self) -> None:
        if self._linha_aberta:
            print(flush=True)
            self._linha_aberta = False
            self._largura = 0


class ErroApiCBS(Exception):
    """Erro base de comunicação ou contrato com a API da CBS."""

    def __init__(self, mensagem: str = "", status_http: int | None = None) -> None:
        super().__init__(mensagem)
        self.status_http = status_http


class ErroConexaoCBS(ErroApiCBS):
    """Falha de conexão ou tempo esgotado na rede (conta como erro na escada de espera)."""


class ErroResultadoIncertoCBS(ErroApiCBS):
    """POST falhou depois de enviado (ou sem como saber): não repete, pode ter gastado cota."""


class ErroSemRepeticaoCBS(ErroApiCBS):
    """HTTP 401, 403 ou 404 no /token ou no POST: não repete, para na hora explicando a causa."""


class ErroEscadaEsgotadaCBS(ErroApiCBS):
    """3º erro seguido (HTTP 429 ou conexão) no /token ou no POST: o programa para."""


class ErroAutenticacaoCBS(ErroApiCBS):
    """Falha na obtenção ou renovação do token OAuth2 (HTTP 400/401)."""


class ErroProcessamentoCBS(ErroApiCBS):
    """Solicitação encerrada com situação ERRO ou EXPIRADA na Receita Federal."""


class ErroTiqueteInvalidoCBS(ErroApiCBS):
    """Tíquete informado não existe ou não é mais reconhecido pela API (HTTP 404)."""


class SolicitacaoCanceladaPeloUsuarioCBS(ErroApiCBS):
    """Nova solicitação POST cancelada pelo usuário antes do consumo da cota."""


class ErroLimiteRequisicoesCBS(ErroApiCBS):
    """A API respondeu HTTP 429 (limite de requisições excedido)."""

    def __init__(self, mensagem: str, retry_after: float | None = None) -> None:
        super().__init__(mensagem)
        self.retry_after = retry_after


class ErroTempoEsgotadoCBS(ErroApiCBS):
    """Tempo máximo de espera atingido; o tíquete continua salvo para retomada."""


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
    tipo: str = TIPO_PADRAO


class RepositorioTiquete:
    """Persiste o tíquete em disco para evitar gasto duplicado da cota."""

    SITUACOES_TERMINAIS: tuple[str, ...] = ("BAIXADO", "ERRO", "EXPIRADA", "INVALIDO")

    def __init__(self, caminho: Path, tipo: str = TIPO_PADRAO) -> None:
        obter_tipo_consulta(tipo)
        self.caminho = caminho
        self.tipo = tipo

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
        # Arquivos antigos (sem o campo "tipo") só podem ser de débitos.
        if str(dados.get("tipo", TIPO_PADRAO)) != self.tipo:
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
            tipo=self.tipo,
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
        timeout: int = TIMEOUT_PADRAO_SEGUNDOS,
        timeout_post: int | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token_url = (token_url or f"{self.base_url}/token").rstrip("/")
        self.client_id = client_id
        self.client_secret = client_secret
        self.timeout = timeout
        self.timeout_post = timeout_post or timeout
        self._token_atual: TokenAcesso | None = None

    @classmethod
    def from_env(cls, caminho_env: Path | None = None) -> "ClienteApiCBS":
        carregar_env(caminho_env)
        base_url = os.getenv("CBS_BASE_URL", "").strip()
        token_url = os.getenv("CBS_TOKEN_URL", "").strip() or None
        client_id = os.getenv("CBS_CLIENT_ID", "").strip()
        client_secret = os.getenv("CBS_CLIENT_SECRET", "").strip()
        timeout_bruto = os.getenv("CBS_TIMEOUT", "").strip()
        timeout = int(timeout_bruto) if timeout_bruto else TIMEOUT_PADRAO_SEGUNDOS
        timeout_post = int(timeout_bruto) if timeout_bruto else TIMEOUT_POST_PADRAO_SEGUNDOS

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
            timeout_post=timeout_post,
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
            detalhe = _resumir_corpo_erro(exc.read().decode("utf-8", errors="replace"))
            if exc.code == 429:
                raise ErroLimiteRequisicoesCBS(
                    f"Limite de requisições (HTTP 429) em POST {self.token_url}: {detalhe}",
                    retry_after=ler_retry_after(exc.headers),
                ) from exc
            if exc.code in (400, 401):
                raise ErroAutenticacaoCBS(
                    f"Autenticação recusada (HTTP {exc.code}) em {self.token_url}: {detalhe}",
                    status_http=exc.code,
                ) from exc
            raise ErroApiCBS(
                f"Erro HTTP {exc.code} ao solicitar token em {self.token_url}: {detalhe}",
                status_http=exc.code,
            ) from exc
        except (URLError, TimeoutError, ConnectionError) as exc:
            raise ErroConexaoCBS(
                f"Falha de conexão com {self.token_url}: {getattr(exc, 'reason', exc)}"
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
        """
        Executa chamada com Bearer token. Reutiliza o token em cache e só pede outro
        se ele estiver perto de expirar ou se vier HTTP 401 (renova 1x).
        """
        url = f"{self.base_url}{caminho}"
        url_exibicao = _mascarar_url(url)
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
            tempo_limite = self.timeout_post if metodo == "POST" else self.timeout
            try:
                with urlopen(req, timeout=tempo_limite) as resp:
                    corpo_resp = resp.read().decode("utf-8")
                    return json.loads(corpo_resp) if corpo_resp.strip() else {}
            except HTTPError as exc:
                # A resposta de erro pode repetir a rota com o CNPJ: mascara também o detalhe.
                detalhe = _mascarar_url(_resumir_corpo_erro(exc.read().decode("utf-8", errors="replace")))
                if exc.code == 429:
                    dica = f". {DICA_429_POST}" if metodo == "POST" else ""
                    raise ErroLimiteRequisicoesCBS(
                        f"Limite de requisições (HTTP 429) em {metodo} {url_exibicao}: {detalhe}{dica}",
                        retry_after=ler_retry_after(exc.headers),
                    ) from exc
                if exc.code == 401 and tentativa == 0:
                    continue
                if exc.code == 401:
                    raise ErroAutenticacaoCBS(
                        f"Acesso não autorizado (HTTP 401) em {url_exibicao}: {detalhe}",
                        status_http=401,
                    ) from exc
                if exc.code == 404 and (
                    caminho.startswith("/v2/situacao/") or caminho.startswith("/v2/download/")
                ):
                    raise ErroTiqueteInvalidoCBS(
                        f"Tíquete inexistente na API (HTTP 404) em {url_exibicao}: {detalhe}"
                    ) from exc
                raise ErroApiCBS(
                    f"Erro HTTP {exc.code} em {metodo} {url_exibicao}: {detalhe}",
                    status_http=exc.code,
                ) from exc
            except (URLError, TimeoutError, ConnectionError) as exc:
                if metodo == "POST" and not _falhou_antes_de_enviar(exc):
                    raise ErroResultadoIncertoCBS(
                        f"Falha depois de enviar o POST para {url_exibicao} "
                        f"({getattr(exc, 'reason', exc)!r}): {AVISO_RESULTADO_INCERTO}."
                    ) from exc
                raise ErroConexaoCBS(
                    f"Falha de conexão com {url_exibicao}: {getattr(exc, 'reason', exc)}"
                ) from exc
            except HTTPException as exc:
                if metodo == "POST":
                    raise ErroResultadoIncertoCBS(
                        f"Resposta incompleta do POST para {url_exibicao} ({exc!r}): {AVISO_RESULTADO_INCERTO}."
                    ) from exc
                raise
            except json.JSONDecodeError as exc:
                raise ErroApiCBS(f"Resposta inválida (não JSON) de {url_exibicao}: {exc}") from exc

        raise ErroApiCBS(f"Falha inesperada após renovação de token em {url_exibicao}.")

    def solicitar_debitos(self, cnpj_base: str) -> EstadoTiquete:
        """Etapa 4.1: Solicita a geração assíncrona dos débitos de CBS (POST /v2/debitos/{cnpj})."""
        return self.solicitar(cnpj_base, "debitos")

    def solicitar(self, cnpj_base: str, tipo: str = TIPO_PADRAO) -> EstadoTiquete:
        """Etapa 4.1: Solicita a geração assíncrona (POST /v2/{tipo}/{cnpj})."""
        obter_tipo_consulta(tipo)
        cnpj_limpo = limpar_ni(cnpj_base)
        if len(cnpj_limpo) != 8:
            raise ValueError(
                f"CBS_CNPJ_BASE deve ter 8 caracteres, letras ou números (recebido: {len(cnpj_limpo)} caractere(s))."
            )

        # A documentação exige o corpo {"urlRetorno": ""} (string vazia quando não há webhook).
        resp = self._requisicao_autenticada(
            "POST", f"/v2/{tipo}/{cnpj_limpo}", payload_json={"urlRetorno": ""}
        )
        tiquete = resp.get("tiqueteSolicitacao")
        if not isinstance(tiquete, str) or not tiquete.strip():
            raise ErroApiCBS(
                f"Resposta de POST /v2/{tipo} sem 'tiqueteSolicitacao' válido "
                f"(campos recebidos: {_listar_campos(resp)})."
            )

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
            tipo=tipo,
        )

    def consultar_situacao(self, tiquete: str) -> dict[str, Any]:
        """Etapa 4.2: Consulta o andamento do processamento (GET /v2/situacao/{tiquete})."""
        return self._requisicao_autenticada("GET", f"/v2/situacao/{tiquete}")

    def obter_url_download(self, tiquete: str) -> str:
        """Etapa 4.3: Obtém a urlAssinada temporária (GET /v2/download/{tiquete})."""
        resp = self._requisicao_autenticada("GET", f"/v2/download/{tiquete}")
        url_assinada = resp.get("urlAssinada")
        if not isinstance(url_assinada, str) or not url_assinada.strip():
            raise ErroApiCBS(
                "Endpoint /download não retornou 'urlAssinada' válida "
                f"(campos recebidos: {_listar_campos(resp)})."
            )
        return url_assinada.strip()

    def baixar_arquivo_assinado(
        self,
        url_assinada: str,
        pasta_saida: Path,
        prefixo_arquivo: str = "debitos_cbs_",
    ) -> Path:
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
            detalhe = _resumir_corpo_erro(exc.read().decode("utf-8", errors="replace"))
            if exc.code == 429:
                raise ErroLimiteRequisicoesCBS(
                    f"Limite de requisições (HTTP 429) ao baixar a urlAssinada: {detalhe}",
                    retry_after=ler_retry_after(exc.headers),
                ) from exc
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
        destino = pasta_saida / f"{prefixo_arquivo}{timestamp}.json"
        temporario = destino.with_suffix(".json.tmp")
        temporario.write_bytes(conteudo_bytes)
        temporario.replace(destino)

        # Confere o arquivo gravado antes de o tíquete poder ser marcado como BAIXADO.
        try:
            json.loads(destino.read_bytes().decode("utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ErroApiCBS(f"Arquivo gravado em '{destino}' não pôde ser relido como JSON: {exc}") from exc
        return destino


def contar_solicitacoes_hoje(caminho: Path, tipo: str, hoje: date) -> int | None:
    """
    Conta no registro local as solicitações de `tipo` feitas em `hoje` que podem ter gastado cota
    (resultados "aceita" e "erro_incerto"). Registro ausente ou vazio: 0. Ilegível: None.
    Linhas fora do formato são puladas. Só enxerga o que foi feito nesta máquina.
    """
    if not caminho.exists():
        return 0
    total = 0
    try:
        with caminho.open(encoding="utf-8-sig", newline="") as arquivo:
            for linha in csv.reader(arquivo, delimiter=";"):
                if len(linha) < 3 or linha[1].strip() != tipo:
                    continue
                if linha[2].strip() not in RESULTADOS_QUE_GASTAM_COTA:
                    continue
                try:
                    quando = datetime.strptime(linha[0].strip(), FORMATO_DATA_HORA_LOG)
                except ValueError:
                    continue
                if quando.date() == hoje:
                    total += 1
    except (OSError, UnicodeDecodeError, csv.Error):
        return None
    return total


def informar_cota_do_dia(caminho_log: Path | None, config: TipoConsulta) -> None:
    """Mostra quantas solicitações do tipo o registro desta máquina tem hoje. Nunca bloqueia."""
    if caminho_log is None:
        return
    # O registro grava a hora local desta máquina; numa máquina no horário de Brasília,
    # o dia do registro é o mesmo dia da cota.
    quantidade = contar_solicitacoes_hoje(caminho_log, config.nome, datetime.now().date())
    if quantidade is None:
        print(
            f"[AVISO] Não foi possível ler {caminho_log.name}; a contagem de hoje não está disponível. "
            "O programa continua."
        )
        return
    origem = caminho_log.name if caminho_log.exists() else f"{caminho_log.name}, ainda não criado"
    print(
        f"[COTA] Registro desta máquina ({origem}): {quantidade} solicitação(ões) de {config.rotulo} "
        "hoje (resultados aceita ou erro_incerto).\n"
        "       É só o registro desta máquina: solicitações com a mesma credencial em outro "
        "computador ou programa não aparecem aqui."
    )
    if quantidade >= COTA_DIARIA_POR_API:
        faixa = "!" * 78
        print(
            f"{faixa}\n"
            f"[ATENÇÃO] Este registro já mostra {quantidade} solicitações de {config.rotulo} hoje. A cota de "
            f"{COTA_DIARIA_POR_API} por dia\n"
            "desta API provavelmente acabou: a Receita deve responder HTTP 429 até a meia-noite "
            "(horário de Brasília).\n"
            "Enviar mesmo assim é decisão sua.\n"
            f"{faixa}"
        )


def _meia_noite(dia: date) -> datetime:
    return datetime(dia.year, dia.month, dia.day, tzinfo=FUSO_BRASILIA)


def _subtrair_meses(dia: date, meses: int) -> date:
    """Mesmo dia, `meses` meses antes; se o dia não existir no mês de destino, o último dia dele."""
    indice = dia.year * 12 + (dia.month - 1) - meses
    ano, mes = indice // 12, indice % 12 + 1
    return date(ano, mes, min(dia.day, calendar.monthrange(ano, mes)[1]))


@dataclass(frozen=True)
class JanelaConsulta:
    """Resultado de calcular_janela_consulta. Datas no horário de Brasília."""

    hoje: date
    ultima_consulta: datetime | None
    inicio_janela: datetime
    regra: str  # "primeira", "sem_consulta_3_meses" ou "ultimos_8_dias"
    intervalo_sem_cobertura: tuple[datetime, datetime] | None  # pode não vir nesta consulta


def calcular_janela_consulta(agora: datetime, ultima_consulta: datetime | None) -> JanelaConsulta:
    """
    Função pura (sem relógio e sem disco). `agora` e `ultima_consulta` precisam ter fuso.
    - Sem última consulta: primeira consulta, a janela começa no dia 1º do mês corrente.
    - Última consulta antes de (hoje - 3 meses) às 00:00: também começa no dia 1º do mês.
    - Senão: a janela começa em (hoje - 7 dias) às 00:00 (8 dias contando hoje).
    Se a última consulta for anterior ao início da janela, o intervalo entre as duas pode não vir.
    """
    agora_br = agora.astimezone(FUSO_BRASILIA)
    hoje = agora_br.date()
    ultima_br = ultima_consulta.astimezone(FUSO_BRASILIA) if ultima_consulta is not None else None
    primeiro_do_mes = _meia_noite(hoje.replace(day=1))
    if ultima_br is None:
        regra, inicio = "primeira", primeiro_do_mes
    elif ultima_br < _meia_noite(_subtrair_meses(hoje, MESES_SEM_CONSULTA_ATE_REINICIAR)):
        regra, inicio = "sem_consulta_3_meses", primeiro_do_mes
    else:
        regra = "ultimos_8_dias"
        inicio = _meia_noite(hoje - timedelta(days=DIAS_ANTES_DE_HOJE_NA_JANELA))
    intervalo = (ultima_br, inicio) if ultima_br is not None and ultima_br < inicio else None
    return JanelaConsulta(hoje, ultima_br, inicio, regra, intervalo)


def data_proxima_consulta(data_consulta: datetime) -> date:
    """Último dia em que a próxima consulta ainda alcança esta: data da consulta (Brasília) + 7 dias."""
    return data_consulta.astimezone(FUSO_BRASILIA).date() + timedelta(days=DIAS_ANTES_DE_HOJE_NA_JANELA)


def _ler_gerado_em(valor: Any) -> datetime | None:
    """geradoEm ISO 8601 com fuso; sem fuso vale como UTC (mesma regra do ler_debito.py)."""
    if not isinstance(valor, str) or not valor.strip():
        return None
    try:
        data = datetime.fromisoformat(valor.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return data if data.tzinfo is not None else data.replace(tzinfo=timezone.utc)


def _gerado_em_do_arquivo(arquivo: Path) -> datetime | None:
    try:
        dados = json.loads(arquivo.read_bytes().decode("utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return _ler_gerado_em(dados.get("geradoEm")) if isinstance(dados, dict) else None


def ultima_consulta_na_pasta(pasta: Path) -> tuple[datetime | None, list[str]]:
    """
    Maior geradoEm entre os .json da pasta (arquivo com "apuracao": [] também conta).
    Devolve também os nomes dos arquivos ignorados (ilegíveis ou sem geradoEm válido).
    Pasta inexistente: (None, []). Erro ao listar a pasta: OSError.
    """
    if not pasta.is_dir():
        return None, []
    maior: datetime | None = None
    ignorados: list[str] = []
    for arquivo in sorted(pasta.glob("*.json")):
        gerado_em = _gerado_em_do_arquivo(arquivo)
        if gerado_em is None:
            ignorados.append(arquivo.name)
        elif maior is None or gerado_em > maior:
            maior = gerado_em
    return maior, ignorados


def informar_janela_consulta(pasta: Path, config: TipoConsulta, agora: datetime | None = None) -> None:
    """Antes da confirmação do POST: última consulta e início da janela de hoje. Nunca impede a consulta."""
    try:
        ultima, ignorados = ultima_consulta_na_pasta(pasta)
    except OSError as exc:
        print(
            f"[AVISO] Não foi possível ler a pasta {pasta.name} ({exc.strerror or exc}); "
            "a janela da consulta não foi calculada. O programa continua."
        )
        return
    for nome in ignorados:
        print(f"[AVISO] {nome} ignorado no cálculo da janela: JSON ilegível ou sem 'geradoEm' válido.")
    janela = calcular_janela_consulta(agora or datetime.now(timezone.utc), ultima)
    inicio = f"{janela.inicio_janela:%d/%m/%Y %H:%M}"
    if janela.regra == "primeira":
        print(
            f"[JANELA] Nenhuma consulta anterior de {config.rotulo} na pasta {pasta.name}: é a primeira "
            f"consulta. A janela começa no dia 1º do mês ({inicio}, horário de Brasília)."
        )
        return
    print(
        f"[JANELA] Última consulta de {config.rotulo}: {janela.ultima_consulta:%d/%m/%Y %H:%M} "
        "(horário de Brasília, pelo maior geradoEm da pasta)."
    )
    if janela.regra == "sem_consulta_3_meses":
        print(
            f"         Mais de {MESES_SEM_CONSULTA_ATE_REINICIAR} meses sem consulta: a janela de hoje "
            f"({janela.hoje:%d/%m/%Y}) começa no dia 1º do mês ({inicio})."
        )
    else:
        print(f"         A janela de hoje ({janela.hoje:%d/%m/%Y}) começa em {inicio}.")
    if janela.intervalo_sem_cobertura is not None:
        de, ate = janela.intervalo_sem_cobertura
        print(
            f"[AVISO DE JANELA] A última consulta é anterior ao início da janela. O que mudou de "
            f"{de:%d/%m/%Y %H:%M} até {ate:%d/%m/%Y %H:%M} pode não vir nesta consulta."
        )


def informar_proxima_consulta(painel: "Painel", arquivo: Path, config: TipoConsulta) -> None:
    """Depois do download: até quando fazer a próxima consulta sem deixar buraco na janela."""
    data_consulta = _gerado_em_do_arquivo(arquivo) or datetime.now(timezone.utc)
    painel.mensagem(
        f"      Próxima consulta de {config.rotulo}: até {data_proxima_consulta(data_consulta):%d/%m/%Y}"
    )


def _confirmar_consumo_cota_post(
    cnpj_base: str,
    tipo: str = TIPO_PADRAO,
    pasta_saida: Path | None = None,
    caminho_log: Path | None = None,
) -> bool:
    """
    Solicita confirmação explícita antes de disparar um novo POST que gasta cota.
    Antes da pergunta, mostra a contagem do dia (registro local) e a janela da consulta.
    """
    config = obter_tipo_consulta(tipo)
    print(
        f"\n[AVISO DE COTA] Esta operação enviará um novo POST de {config.rotulo.upper()} "
        f"(/v2/{tipo}/{mascarar_cnpj(cnpj_base)}) e gastará 1 das {COTA_DIARIA_POR_API} solicitações "
        f"por dia permitidas pela Receita Federal para a API de {config.rotulo} (cota por credencial "
        "e por API; zera à meia-noite, horário de Brasília)."
    )
    informar_cota_do_dia(caminho_log, config)
    if pasta_saida is not None:
        informar_janela_consulta(pasta_saida, config)
    try:
        resposta = input("Deseja confirmar e gastar 1 solicitação agora? [s/N]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return resposta in ("s", "sim")


def _executar_com_espera_429(
    acao: Callable[[], T],
    descricao: str,
    relogio: Relogio,
    prazo_final: float,
    painel: Painel,
) -> T:
    """
    Executa a chamada; em HTTP 429 espera (Retry-After ou 60/120/240/480/600 s)
    e tenta de novo, sem encerrar o programa. Respeita o tempo máximo total.
    Não deve ser usada no POST de solicitação.
    """
    numero_do_429 = 0
    while True:
        try:
            return acao()
        except ErroLimiteRequisicoesCBS as exc:
            numero_do_429 += 1
            espera = calcular_espera_429(numero_do_429, exc.retry_after)
            if relogio.agora() + espera > prazo_final:
                raise ErroTempoEsgotadoCBS(
                    f"Tempo máximo de espera atingido durante {descricao} "
                    f"(último erro: {exc})."
                ) from exc
            origem_espera = "Retry-After" if exc.retry_after is not None else "espera progressiva"
            painel.mensagem(
                f"      [LIMITE DA API] HTTP 429 em {descricao}. "
                f"Nova tentativa em {espera} s ({origem_espera}, aviso nº {numero_do_429})."
            )
            relogio.dormir(espera)


def esperar_com_contagem(relogio: Relogio, painel: Painel, segundos: float, motivo: str) -> None:
    """Espera mostrando a contagem regressiva no painel. Ctrl+C interrompe (KeyboardInterrupt)."""
    previsto = datetime.now() + timedelta(seconds=segundos)
    painel.mensagem(
        f"      Aguardando {formatar_duracao(segundos)} para {motivo} "
        f"(previsto para {previsto:%d/%m/%Y %H:%M:%S}, hora local). Ctrl+C encerra."
    )
    ao_tique = None
    if painel.dinamico:
        def ao_tique(restante: float) -> None:
            painel.atualizar(f"      Faltam {formatar_duracao(restante)} para {motivo}")
    relogio.dormir(segundos, ao_tique)
    painel.fechar()


def _falhou_antes_de_enviar(exc: BaseException) -> bool:
    """
    True só quando a falha foi na conexão, antes de o pedido sair da máquina:
    conexão recusada, DNS ou rede/host inalcançável. Timeout, conexão cortada ou
    resposta perdida contam como "depois de enviar" (ou sem como ter certeza).
    """
    if not isinstance(exc, URLError) or isinstance(exc, HTTPError):
        return False
    causa = exc.reason
    if isinstance(causa, (ConnectionRefusedError, socket.gaierror)):
        return True
    if isinstance(causa, OSError) and not isinstance(causa, TimeoutError):
        return causa.errno in ERRNOS_ANTES_DE_ENVIAR or getattr(causa, "winerror", None) in WINERRORS_ANTES_DE_ENVIAR
    return False


def classificar_resultado(exc: BaseException) -> str:
    """Resultado para o registro: 429, erro_conexao, erro_incerto, 401/403/404 ou erro_outro."""
    if isinstance(exc, ErroLimiteRequisicoesCBS):
        return "429"
    if isinstance(exc, ErroResultadoIncertoCBS):
        return "erro_incerto"
    if isinstance(exc, ErroConexaoCBS):
        return "erro_conexao"
    status = getattr(exc, "status_http", None)
    if status in STATUS_SEM_REPETICAO:
        return str(status)
    return "erro_outro"


def _executar_com_escada(
    acao: Callable[[], T],
    descricao: str,
    relogio: Relogio,
    painel: Painel,
    registrar: Callable[[str], None] | None = None,
    dica_429: str | None = None,
) -> T:
    """
    Usada no /token e no POST de solicitação. dica_429 (só no POST) é acrescentada ao aviso de HTTP 429.
    HTTP 429 ou falha de conexão: 1º erro espera 30 min, 2º espera 240 min,
    3º para com mensagem dizendo quando tentar de novo. No POST, só repete a falha de
    conexão de antes do envio; depois do envio (ou na dúvida) para com "erro_incerto".
    HTTP 401, 403 e 404 param na hora, explicando a causa. Outros erros também param (sem repetir).
    """
    erros = 0
    while True:
        try:
            return acao()
        except ErroApiCBS as exc:
            resultado = classificar_resultado(exc)
            if registrar is not None:
                registrar(resultado)
            status = exc.status_http
            if status in STATUS_SEM_REPETICAO:
                raise ErroSemRepeticaoCBS(
                    f"{CAUSAS_SEM_REPETICAO[status]} Não foi repetido. Detalhe: {exc}",
                    status_http=status,
                ) from exc
            if resultado not in ("429", "erro_conexao"):
                raise
            erros += 1
            if erros >= ERROS_ATE_PARAR:
                quando = datetime.now() + timedelta(minutes=ESPERA_ERRO_2_MINUTOS)
                raise ErroEscadaEsgotadaCBS(
                    f"{descricao}: {erros} erros seguidos (último: {exc}). O programa parou para não "
                    f"insistir. Tente de novo a partir de {quando:%d/%m/%Y} às {quando:%H:%M} "
                    "(hora local), rodando o mesmo comando."
                ) from exc
            minutos = ESPERAS_ESCADA_MINUTOS[erros - 1]
            segundos = minutos * 60
            retry_after = getattr(exc, "retry_after", None)
            if retry_after is not None:
                segundos = max(segundos, math.ceil(retry_after))
            motivo = "HTTP 429 (limite de requisições)" if resultado == "429" else "falha de conexão"
            painel.mensagem(
                f"      [ESPERA] Erro {erros} de {ERROS_ATE_PARAR} em {descricao}: {motivo}. "
                f"Nova tentativa em {minutos} min."
            )
            if resultado == "429" and dica_429:
                painel.mensagem(f"      {dica_429}")
            esperar_com_contagem(relogio, painel, segundos, f"tentar de novo: {descricao}")


def caminho_log_solicitacoes(raiz: Path) -> Path:
    return raiz / (os.getenv("CBS_LOG_SOLICITACOES", "").strip() or ARQUIVO_LOG_SOLICITACOES)


def registrar_solicitacao(
    caminho: Path | None, tipo: str, resultado: str, tiquete: str, painel: Painel
) -> None:
    """Acrescenta uma linha ao registro local. Falha ao gravar só gera aviso: o programa segue."""
    if caminho is None:
        return
    resumo = (tiquete or "").strip()[:TAMANHO_TIQUETE_LOG]
    if resumo[:1] in ("=", "+", "-", "@"):
        resumo = "'" + resumo  # não deixa o Excel ler o texto como fórmula
    try:
        novo = not caminho.exists() or caminho.stat().st_size == 0
        caminho.parent.mkdir(parents=True, exist_ok=True)
        with caminho.open("a", encoding="utf-8-sig", newline="") as arquivo:
            escritor = csv.writer(arquivo, delimiter=";", lineterminator="\r\n")
            if novo:
                escritor.writerow(CABECALHO_LOG_SOLICITACOES)
            escritor.writerow([datetime.now().strftime(FORMATO_DATA_HORA_LOG), tipo, resultado, resumo])
    except OSError as exc:
        painel.mensagem(
            f"      [AVISO] Não foi possível gravar o registro em {caminho.name} "
            f"({exc.strerror or exc}). O programa continua."
        )


def executar_fluxo_extracao(
    cliente: ClienteApiCBS,
    cnpj_base: str,
    repo_tiquete: RepositorioTiquete,
    pasta_saida: Path,
    max_tentativas_polling: int | None = None,
    auto_confirmar: bool = False,
    tipo: str = TIPO_PADRAO,
    intervalo_consulta: int = INTERVALO_CONSULTA_PADRAO,
    tempo_maximo_segundos: int = TEMPO_MAXIMO_ESPERA_SEGUNDOS,
    relogio: Relogio | None = None,
    caminho_log: Path | None = None,
) -> Path:
    """
    Orquestra o fluxo completo em 5 etapas:
    1. Autentica (token reutilizado; renova só perto de expirar ou em HTTP 401).
    2. Retoma o tíquete salvo (sem gastar cota) OU pede confirmação e faz o POST.
    3. Consulta a situação.
    4. Aguarda o processamento, consultando no intervalo mínimo configurado.
    5. Obtém a urlAssinada, baixa e grava o JSON.
    /token e POST: HTTP 429 ou falha de conexão seguem a escada (30 min, 240 min, para).
    HTTP 401/403/404 no /token ou no POST: para na hora, explicando a causa.
    HTTP 429 na situação ou no download: espera progressiva (60 s em diante), como antes.
    O tempo máximo de espera conta a partir do tíquete recebido.
    """
    config = obter_tipo_consulta(tipo)
    if repo_tiquete.tipo != tipo:
        raise ValueError(
            f"Repositório de tíquete de '{repo_tiquete.tipo}' não pode ser usado para '{tipo}'."
        )

    relogio = relogio or Relogio()
    painel = Painel()

    painel.mensagem("[1/5] Autenticando")
    token = _executar_com_escada(cliente.obter_token, "autenticação (/token)", relogio, painel)
    painel.mensagem(f"      Autenticado (token {token.token_type}, válido por {token.expires_in} s).")

    estado = repo_tiquete.carregar_ativo(cnpj_base)
    if estado is not None:
        painel.mensagem(
            f"[2/5] Retomando tíquete salvo: {estado.tiquete_solicitacao} "
            f"(situação anterior: {estado.situacao}; sem gastar cota)"
        )
    else:
        if not auto_confirmar and not _confirmar_consumo_cota_post(cnpj_base, tipo, pasta_saida, caminho_log):
            raise SolicitacaoCanceladaPeloUsuarioCBS(
                "Solicitação cancelada pelo usuário. Nenhuma requisição POST foi enviada e a cota foi preservada."
            )
        painel.mensagem(f"[2/5] Solicitando {config.rotulo}")

        def registrar(resultado: str, tiquete: str = "") -> None:
            registrar_solicitacao(caminho_log, tipo, resultado, tiquete, painel)

        estado = _executar_com_escada(
            lambda: cliente.solicitar(cnpj_base, tipo),
            f"solicitação de {config.rotulo} (POST)",
            relogio,
            painel,
            registrar,
            dica_429=DICA_429_POST,
        )
        # O tíquete vai para o disco ANTES de qualquer espera ou consulta de situação.
        repo_tiquete.salvar(estado)
        painel.mensagem(
            f"      Tíquete {estado.tiquete_solicitacao} salvo em {repo_tiquete.caminho.name}."
        )
        registrar("aceita", estado.tiquete_solicitacao)

    inicio = relogio.agora()
    prazo_final = inicio + tempo_maximo_segundos

    painel.mensagem(
        f"[3/5] Consultando situação (intervalo mínimo {intervalo_consulta} s; "
        f"espera máxima {tempo_maximo_segundos // 60} min)"
    )

    try:
        tentativa = 0
        while True:
            tentativa += 1
            resp_sit = _executar_com_espera_429(
                lambda: cliente.consultar_situacao(estado.tiquete_solicitacao),
                "consulta de situação",
                relogio,
                prazo_final,
                painel,
            )
            situacao = str(resp_sit.get("situacao", "")).upper()
            estado.situacao = situacao
            tea = resp_sit.get("tEASegundos")
            if isinstance(tea, (int, float)) and not isinstance(tea, bool) and tea > 0:
                estado.tea_segundos = int(tea)
            repo_tiquete.salvar(estado)
            decorrido = formatar_duracao(relogio.agora() - inicio)

            if situacao == "CONCLUIDA":
                painel.atualizar(
                    f"[4/5] Aguardando processamento | tentativa {tentativa} | "
                    f"decorrido {decorrido} | situação CONCLUIDA"
                )
                painel.fechar()
                break

            if situacao in ("ERRO", "EXPIRADA"):
                painel.fechar()
                cod = resp_sit.get("codigoErro", "DESCONHECIDO")
                msg = resp_sit.get("mensagemErro") or resp_sit.get("message") or "Sem detalhes."
                raise ErroProcessamentoCBS(
                    f"Solicitação encerrada com {situacao} ({cod}): {msg}"
                )

            if situacao not in ("PENDENTE", "EM_PROCESSAMENTO"):
                painel.mensagem(
                    f"      [AVISO] Situação não documentada '{situacao or 'vazia'}'; "
                    "continuando a aguardar."
                )

            if max_tentativas_polling is not None and tentativa >= max_tentativas_polling:
                painel.fechar()
                raise ErroApiCBS(
                    f"Limite de {max_tentativas_polling} consultas atingido; "
                    f"tíquete '{estado.tiquete_solicitacao}' continua salvo para retomada posterior."
                )

            espera = min(max(intervalo_consulta, estado.tea_segundos), ESPERA_MAXIMA_ENTRE_CONSULTAS)
            if relogio.agora() + espera > prazo_final:
                painel.fechar()
                raise ErroTempoEsgotadoCBS(
                    f"Tempo máximo de espera ({tempo_maximo_segundos // 60} min) atingido "
                    f"com a situação {situacao or 'desconhecida'}."
                )

            painel.atualizar(
                f"[4/5] Aguardando processamento | tentativa {tentativa} | "
                f"decorrido {decorrido} | situação {situacao or '?'} | "
                f"próxima consulta em {espera} s"
            )
            relogio.dormir(espera)

        def baixar() -> Path:
            url_assinada = cliente.obter_url_download(estado.tiquete_solicitacao)
            return cliente.baixar_arquivo_assinado(url_assinada, pasta_saida, config.prefixo_arquivo)

        arquivo_salvo = _executar_com_espera_429(baixar, "download", relogio, prazo_final, painel)
    except ErroTiqueteInvalidoCBS:
        painel.fechar()
        estado.situacao = "INVALIDO"
        repo_tiquete.salvar(estado)
        print(
            f"[!] Tíquete '{estado.tiquete_solicitacao}' marcado como INVALIDO em "
            f"{repo_tiquete.caminho.name}. Nenhuma nova solicitação POST foi enviada."
        )
        raise

    # Só chega aqui com o arquivo gravado e relido como JSON válido.
    estado.situacao = "BAIXADO"
    estado.arquivo_baixado = str(arquivo_salvo)
    repo_tiquete.salvar(estado)

    painel.mensagem(f"[5/5] Arquivo baixado e salvo com sucesso: {arquivo_salvo}")
    informar_conteudo_retorno(painel, arquivo_salvo, config)
    informar_proxima_consulta(painel, arquivo_salvo, config)
    return arquivo_salvo


def ler_tipo_consulta(argumentos: list[str]) -> str:
    """Lê o tipo da linha de comando: nenhum argumento = débitos."""
    if not argumentos:
        return TIPO_PADRAO
    if len(argumentos) > 1:
        raise ValueError(f"Informe no máximo um tipo de consulta. Recebido: {' '.join(argumentos)}")
    return obter_tipo_consulta(argumentos[0]).nome


def ler_tipos_consulta(argumentos: list[str]) -> list[str]:
    """Nenhum argumento = débitos; "todos" = os quatro tipos, na ordem de TIPOS_CONSULTA."""
    if len(argumentos) == 1 and argumentos[0] == TIPO_TODOS:
        return list(TIPOS_CONSULTA)
    return [ler_tipo_consulta(argumentos)]


def _pasta_configurada(raiz: Path, config: TipoConsulta) -> Path:
    valor = os.getenv(config.variavel_pasta, "").strip()
    return raiz / (valor or config.pasta_padrao)


def _resumo_modo_todos(tipos: list[str], concluidos: list[str], falhou: str | None) -> None:
    """No modo todos, diz o que rodou e o que faltou."""
    if len(tipos) < 2:
        return
    feitos = ", ".join(TIPOS_CONSULTA[t].rotulo for t in concluidos) or "nenhum"
    faltaram = [TIPOS_CONSULTA[t].rotulo for t in tipos if t not in concluidos]
    texto = f"[RESUMO] Concluído: {feitos} | Faltou: {', '.join(faltaram) or 'nada'}"
    if falhou is not None:
        seguintes = [TIPOS_CONSULTA[t].rotulo for t in tipos[tipos.index(falhou) + 1:]]
        texto += f" ({TIPOS_CONSULTA[falhou].rotulo} falhou"
        if len(seguintes) > 1:
            texto += f"; {', '.join(seguintes)} não foram solicitados)"
        elif seguintes:
            texto += f"; {seguintes[0]} não foi solicitado)"
        else:
            texto += ")"
    print(texto, file=sys.stderr if falhou else sys.stdout)


def main() -> None:
    try:
        tipos = ler_tipos_consulta(sys.argv[1:])
    except ValueError as exc:
        print(f"[ERRO DE USO] {exc}", file=sys.stderr)
        opcoes = "|".join([*TIPOS_CONSULTA, TIPO_TODOS])
        print(f"Uso: python CODIGO/api_cbs.py [{opcoes}]  (padrão: {TIPO_PADRAO})", file=sys.stderr)
        sys.exit(2)
    modo_todos = len(tipos) > 1

    raiz = localizar_raiz_projeto()
    cliente = ClienteApiCBS.from_env(raiz / ".env")
    # Maiúsculas como no tíquete salvo: senão "12abc345" não retomaria o tíquete e gastaria cota.
    cnpj_base = os.getenv("CBS_CNPJ_BASE", "").strip().upper()

    # Cada tipo precisa da sua pasta: os leitores juntam todos os .json da pasta.
    # Compara todos os tipos entre si, não só os que vão rodar agora.
    pastas = {t: _pasta_configurada(raiz, c).resolve() for t, c in TIPOS_CONSULTA.items()}
    nomes = list(pastas)
    for i, tipo_a in enumerate(nomes):
        for tipo_b in nomes[i + 1:]:
            if pastas[tipo_a] == pastas[tipo_b]:
                config_a, config_b = TIPOS_CONSULTA[tipo_a], TIPOS_CONSULTA[tipo_b]
                print(
                    f"[ERRO DE CONFIGURAÇÃO] {config_a.variavel_pasta} ({config_a.rotulo}) e "
                    f"{config_b.variavel_pasta} ({config_b.rotulo}) apontam para a mesma pasta "
                    f"({pastas[tipo_a]}). Use uma pasta separada para cada tipo.",
                    file=sys.stderr,
                )
                sys.exit(2)

    rotulos = ", depois ".join(TIPOS_CONSULTA[t].rotulo for t in tipos)
    print(
        f"Iniciando extração CBS ({rotulos}) | Base: {cliente.base_url} | "
        f"CNPJ Base: {mascarar_cnpj(cnpj_base)}"
    )
    intervalo = ler_intervalo_consulta()
    espera_teste = ler_espera_teste(cliente.base_url)
    if espera_teste is not None:
        print(f"[MODO TESTE] Esperas reais limitadas a {espera_teste} s (servidor local).")
    relogio = Relogio(espera_teste)
    caminho_log = caminho_log_solicitacoes(raiz)

    repos = {t: RepositorioTiquete(raiz / TIPOS_CONSULTA[t].arquivo_tiquete, t) for t in tipos}
    vai_solicitar = {t: repos[t].carregar_ativo(cnpj_base) is None for t in tipos}
    if modo_todos:
        # Todas as confirmações vêm antes de começar, para a pausa não parar esperando resposta.
        for tipo in tipos:
            if vai_solicitar[tipo] and not _confirmar_consumo_cota_post(
                cnpj_base, tipo, _pasta_configurada(raiz, TIPOS_CONSULTA[tipo]), caminho_log
            ):
                print(
                    "[CANCELADO] Solicitação cancelada pelo usuário. Nenhuma requisição POST "
                    "foi enviada e a cota foi preservada."
                )
                sys.exit(0)

    concluidos: list[str] = []
    for indice, tipo in enumerate(tipos):
        config = TIPOS_CONSULTA[tipo]
        repo_tiquete = repos[tipo]
        # Pausa antes de cada nova solicitação que vem depois de outra nesta execução,
        # mesmo que entre as duas haja um tipo que só retomou tíquete.
        anteriores_com_post = [t for t in tipos[:indice] if vai_solicitar[t]]
        if anteriores_com_post and vai_solicitar[tipo]:
            try:
                painel_pausa = Painel()
                painel_pausa.mensagem(
                    f"\n[PAUSA] {PAUSA_ENTRE_TIPOS_MINUTOS} min entre a solicitação de "
                    f"{TIPOS_CONSULTA[anteriores_com_post[-1]].rotulo} e a de {config.rotulo}."
                )
                esperar_com_contagem(
                    relogio, painel_pausa, PAUSA_ENTRE_TIPOS_MINUTOS * 60, f"solicitar {config.rotulo}"
                )
            except KeyboardInterrupt:
                print()
                print(f"[INTERROMPIDO] Programa encerrado durante a pausa; {config.rotulo} não foi solicitado.")
                _resumo_modo_todos(tipos, concluidos, None)
                sys.exit(130)
        if modo_todos:
            print(f"\n=== {config.rotulo.upper()} ===")

        try:
            executar_fluxo_extracao(
                cliente=cliente,
                cnpj_base=cnpj_base,
                repo_tiquete=repo_tiquete,
                pasta_saida=_pasta_configurada(raiz, config),
                auto_confirmar=modo_todos,
                tipo=tipo,
                intervalo_consulta=intervalo,
                relogio=relogio,
                caminho_log=caminho_log,
            )
        except SolicitacaoCanceladaPeloUsuarioCBS as exc:
            print(f"[CANCELADO] {exc}")
            sys.exit(0)
        except KeyboardInterrupt:
            print()
            if repo_tiquete.carregar_ativo(cnpj_base) is not None:
                print(
                    f"[INTERROMPIDO] Programa encerrado pelo usuário. O tíquete está salvo em "
                    f"{repo_tiquete.caminho.name}. Rode o mesmo comando para retomar de onde parou, "
                    "sem gastar cota."
                )
            else:
                print("[INTERROMPIDO] Programa encerrado pelo usuário. Não havia tíquete pendente salvo.")
            _resumo_modo_todos(tipos, concluidos, None)
            sys.exit(130)
        except ErroApiCBS as exc:
            print(f"\n[ERRO]  {type(exc).__name__}: {exc}", file=sys.stderr)
            for linha in descrever_local_erro(exc):
                print(linha, file=sys.stderr)
            if modo_depuracao():
                print(
                    "[DEBUG] CBS_DEBUG=1: traceback completo abaixo. Pode conter dados do contribuinte; "
                    "não envie a terceiros sem conferir.",
                    file=sys.stderr,
                )
                traceback.print_exception(exc, file=sys.stderr)
            else:
                print("[DICA]  Para ver o traceback completo, rode com CBS_DEBUG=1.", file=sys.stderr)
            # ERRO, EXPIRADA e INVALIDO já marcaram o tíquete como encerrado; os demais casos o mantêm.
            if repo_tiquete.carregar_ativo(cnpj_base) is not None:
                print(
                    f"[INFO] O tíquete continua salvo em {repo_tiquete.caminho.name}. "
                    "Rode o mesmo comando para retomar sem gastar cota.",
                    file=sys.stderr,
                )
            _resumo_modo_todos(tipos, concluidos, tipo)
            sys.exit(1)
        concluidos.append(tipo)

    _resumo_modo_todos(tipos, concluidos, None)


if __name__ == "__main__":
    main()