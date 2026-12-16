from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
import json
import os
from pathlib import Path
import sys
from typing import Any, Literal

from cbs_csv import celula_identificador, celula_texto, escrever_csv, ler_opcao_csv, pasta_relatorios
from cbs_tabelas import (
    chave_ordenacao_pa,
    codigo_para_celula,
    descrever_documento,
    descrever_origem,
    exibir_chave,
    exibir_identificador_ocorrencia,
    formatar_decimal_br,
    limpar_ni,
    listar_codigos_desconhecidos,
    mascarar_identificador,
    mascarar_nis_no_texto,
    nome_documento,
    nome_origem,
    resumir_tiquete,
    texto_ou_ausente,
)


CAMPOS_CBS_OBRIGATORIOS: tuple[str, ...] = ("apurado", "saldoDevedor")
CAMPOS_CBS_OPCIONAIS: tuple[str, ...] = (
    "excedente",
    "inexigivel",
    "suspenso",
    "extinto",
    "pgtoAntecipado",
)
TODOS_CAMPOS_CBS: tuple[str, ...] = CAMPOS_CBS_OBRIGATORIOS + CAMPOS_CBS_OPCIONAIS

# Campos documentados (só para exibição, exportação e aviso de campos extras;
# a conciliação continua usando TODOS_CAMPOS_CBS como antes).
CAMPOS_RAIZ_DOC: tuple[str, ...] = ("tiqueteSolicitacao", "ni", "niConsumidor", "geradoEm", "apuracao")
CAMPOS_APURACAO_DOC: tuple[str, ...] = ("pa", "debitos")
CAMPOS_DEBITO_DOC: tuple[str, ...] = (
    "origem", "documento", "chave", "emissao", "registro", "atualizacao", "cbs",
)
CAMPOS_CBS_EXIBICAO: tuple[str, ...] = (
    "apurado", "saldoDevedor", "excedente", "inexigivel", "suspenso", "pgtoAntecipado", "extinto",
)
COLUNAS_CSV_DEBITOS: list[str] = [
    "arquivo", "pa", "tiqueteSolicitacao", "ni", "niConsumidor", "geradoEm",
    "origem", "origem_nome", "documento", "documento_nome",
    "chave", "emissao", "registro", "atualizacao",
    *(f"cbs.{campo}" for campo in CAMPOS_CBS_EXIBICAO),
    "campos_extras",
]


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


class Severidade(str, Enum):
    AVISO = "aviso"
    ERRO = "erro"


@dataclass(frozen=True)
class Ocorrencia:
    origem: str                  # Ex: "API 1 (debitos_cbs_...json)", "NOTA 1 (notas_...json)"
    severidade: Severidade
    tipo: str                    # Ex: "chave_invalida", "codificacao_invalida", "campo_ausente"
    identificador: str | None    # Chave|emissão quando houver
    detalhe: str                 # Mensagem descritiva


@dataclass(frozen=True)
class ArquivoDescartado:
    origem: str
    categoria: Literal["API", "CONTABILIDADE"]
    tipo: str
    motivo: str


@dataclass(frozen=True)
class ArquivoDados:
    origem: str
    caminho: Path
    ni: str | None
    gerado_em: datetime
    debitos: dict[tuple[str, str], dict[str, Any]]
    tiquete: Any = None
    ni_consumidor: Any = None
    gerado_em_texto: Any = None
    campos_extras: tuple[str, ...] = ()


@dataclass(frozen=True)
class DiferencaCampo:
    campo: str
    valor_api: Decimal
    valor_contabilidade: Decimal


@dataclass(frozen=True)
class ItemConciliado:
    identificador: tuple[str, str]
    nota_api: dict[str, Any]


@dataclass(frozen=True)
class ItemDivergente:
    identificador: tuple[str, str]
    nota_api: dict[str, Any]
    nota_contabilidade: dict[str, Any]
    diferencas: list[DiferencaCampo]


@dataclass(frozen=True)
class ItemPendente:
    identificador: tuple[str, str]
    nota_api: dict[str, Any]
    nota_contabilidade: dict[str, Any]
    motivos: list[str]


@dataclass
class ResultadoConciliacao:
    sem_alteracao: list[ItemConciliado] = field(default_factory=list)
    divergentes: list[ItemDivergente] = field(default_factory=list)
    pendentes: list[ItemPendente] = field(default_factory=list)
    somente_api: list[tuple[str, str]] = field(default_factory=list)
    somente_contabilidade: list[tuple[str, str]] = field(default_factory=list)


def _extrair_ni_base(ni: str | None) -> str | None:
    """Extrai os 8 primeiros caracteres (raiz do CNPJ, com ou sem letras) para comparar API e Contabilidade."""
    if not ni or not ni.strip():
        return None
    ni_limpo = limpar_ni(ni)
    if len(ni_limpo) >= 8:
        return ni_limpo[:8]
    return None


def validar_chave(
    chave: Any,
    origem: str,
    max_len: int = 100,
) -> tuple[bool, Ocorrencia | None]:
    """Valida tipo e tamanho da chave sem interromper a execução."""
    if not isinstance(chave, str):
        return False, Ocorrencia(
            origem=origem,
            severidade=Severidade.ERRO,
            tipo="chave_invalida",
            identificador=str(chave) if chave is not None else None,
            detalhe=f"Campo 'chave' ausente ou não textual (recebido: {type(chave).__name__}).",
        )

    chave_limpa = chave.strip()
    if not (1 <= len(chave_limpa) <= max_len):
        previa = chave_limpa[:44] + ("..." if len(chave_limpa) > 44 else "")
        return False, Ocorrencia(
            origem=origem,
            severidade=Severidade.ERRO,
            tipo="chave_invalida",
            identificador=previa or None,
            detalhe=f"Tamanho de 'chave' fora do intervalo 1..{max_len} ({len(chave_limpa)} caracteres).",
        )

    return True, None


def _parse_gerado_em(valor: Any, origem: str) -> tuple[datetime, Ocorrencia | None]:
    """Converte 'geradoEm' ISO 8601 para datetime UTC com fallback seguro."""
    if not isinstance(valor, str) or not valor.strip():
        return datetime.min.replace(tzinfo=timezone.utc), Ocorrencia(
            origem=origem,
            severidade=Severidade.AVISO,
            tipo="gerado_em_ausente",
            identificador=None,
            detalhe="Campo 'geradoEm' ausente; assumindo prioridade mínima na ordenação.",
        )

    try:
        dt = datetime.fromisoformat(valor.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return dt, None
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc), Ocorrencia(
            origem=origem,
            severidade=Severidade.AVISO,
            tipo="gerado_em_invalido",
            identificador=None,
            detalhe=f"Formato inválido em 'geradoEm': '{valor}'. Usando prioridade mínima.",
        )


def _normalizar_valor_cbs(valor: Any) -> Decimal | None:
    """
    Converte valores numéricos do bloco 'cbs' para Decimal.
    Campo opcional ausente (None) ou vazio equivale a Decimal('0').
    Retorna None quando o valor não é um número válido (ex: 'abc' ou bool).
    """
    if valor is None:
        return Decimal("0")
    if isinstance(valor, bool):
        return None
    if isinstance(valor, Decimal):
        return valor if valor.is_finite() else None
    if isinstance(valor, (int, float)):
        try:
            dec = Decimal(str(valor))
            return dec if dec.is_finite() else None
        except InvalidOperation:
            return None
    if isinstance(valor, str):
        texto = valor.strip()
        if not texto:
            return Decimal("0")
        try:
            dec = Decimal(texto)
            return dec if dec.is_finite() else None
        except InvalidOperation:
            return None
    return None


def _campo_obrigatorio_ausente(cbs: dict[str, Any], campo: str) -> bool:
    """Verifica se um campo obrigatório está ausente, nulo ou vazio."""
    if campo not in cbs:
        return True
    valor = cbs.get(campo)
    if valor is None:
        return True
    if isinstance(valor, str) and not valor.strip():
        return True
    return False


def resolver_e_filtrar_ni(
    arquivos_api: list[ArquivoDados],
    arquivos_notas: list[ArquivoDados],
) -> tuple[
    str | None,
    list[ArquivoDados],
    list[ArquivoDados],
    list[Ocorrencia],
    list[ArquivoDescartado],
]:
    """
    Define o NI base de referência (8 primeiros caracteres) EXCLUSIVAMENTE a partir
    dos arquivos da API e descarta qualquer arquivo cujo NI base divirja.
    """
    ocorrencias: list[Ocorrencia] = []
    descartados: list[ArquivoDescartado] = []
    candidatos_ni_api = [
        base
        for arq in arquivos_api
        if (base := _extrair_ni_base(arq.ni)) is not None
    ]

    if not candidatos_ni_api:
        ocorrencias.append(
            Ocorrencia(
                origem="SISTEMA",
                severidade=Severidade.ERRO,
                tipo="ni_ausente_api",
                identificador=None,
                detalhe="Nenhum arquivo da API informou um 'ni' válido (mínimo 8 caracteres) para referência.",
            )
        )
        for arq in arquivos_api:
            descartados.append(
                ArquivoDescartado(
                    origem=arq.origem,
                    categoria="API",
                    tipo="ni_ausente_api",
                    motivo="Arquivo sem 'ni' válido de 8 caracteres para estabelecer referência.",
                )
            )
        return None, [], [], ocorrencias, descartados

    ni_referencia, _ = Counter(candidatos_ni_api).most_common(1)[0]

    api_filtrados: list[ArquivoDados] = []
    for arq in arquivos_api:
        ni_base_arq = _extrair_ni_base(arq.ni)
        if ni_base_arq != ni_referencia:
            motivo = (
                f"NI base divergente na API: esperado '{ni_referencia}', "
                f"encontrado '{ni_base_arq}' (NI bruto: '{arq.ni}')."
            )
            ocorrencias.append(
                Ocorrencia(
                    origem=arq.origem,
                    severidade=Severidade.ERRO,
                    tipo="ni_divergente",
                    identificador=None,
                    detalhe=f"{motivo} Arquivo ignorado.",
                )
            )
            descartados.append(
                ArquivoDescartado(
                    origem=arq.origem,
                    categoria="API",
                    tipo="ni_divergente",
                    motivo=motivo,
                )
            )
        else:
            api_filtrados.append(arq)

    notas_filtradas: list[ArquivoDados] = []
    for arq_nota in arquivos_notas:
        if arq_nota.ni is None:
            ocorrencias.append(
                Ocorrencia(
                    origem=arq_nota.origem,
                    severidade=Severidade.AVISO,
                    tipo="ni_ausente_nota",
                    identificador=None,
                    detalhe="Arquivo de notas sem cabeçalho 'ni'; aceito por compatibilidade.",
                )
            )
            notas_filtradas.append(arq_nota)
            continue

        ni_base_nota = _extrair_ni_base(arq_nota.ni)
        if ni_base_nota != ni_referencia:
            motivo = (
                f"NI base divergente na nota: esperado '{ni_referencia}', "
                f"encontrado '{ni_base_nota}' (NI bruto: '{arq_nota.ni}')."
            )
            ocorrencias.append(
                Ocorrencia(
                    origem=arq_nota.origem,
                    severidade=Severidade.ERRO,
                    tipo="ni_divergente",
                    identificador=None,
                    detalhe=f"{motivo} Arquivo ignorado.",
                )
            )
            descartados.append(
                ArquivoDescartado(
                    origem=arq_nota.origem,
                    categoria="CONTABILIDADE",
                    tipo="ni_divergente",
                    motivo=motivo,
                )
            )
        else:
            notas_filtradas.append(arq_nota)

    return ni_referencia, api_filtrados, notas_filtradas, ocorrencias, descartados


def listar_arquivos_json_pasta(
    pasta: Path,
    prefixo_rotulo: str,
    origem_sistema: str,
    severidade_vazio: Severidade = Severidade.ERRO,
) -> tuple[list[tuple[str, Path]], list[Ocorrencia]]:
    """Descobre todos os arquivos .json de um diretório em ordem determinística."""
    if not pasta.exists() or not pasta.is_dir():
        return [], [
            Ocorrencia(
                origem=origem_sistema,
                severidade=severidade_vazio,
                tipo="diretorio_nao_encontrado",
                identificador=None,
                detalhe=f"Diretório não encontrado: '{pasta}'.",
            )
        ]

    arquivos_json = sorted(
        (
            item
            for item in pasta.iterdir()
            if item.is_file() and item.suffix.lower() == ".json"
        ),
        key=lambda p: p.name.lower(),
    )

    if not arquivos_json:
        return [], [
            Ocorrencia(
                origem=origem_sistema,
                severidade=severidade_vazio,
                tipo="diretorio_sem_json",
                identificador=None,
                detalhe=f"Nenhum arquivo .json encontrado em '{pasta}'.",
            )
        ]

    rotulados = [
        (f"{prefixo_rotulo} {indice}", caminho)
        for indice, caminho in enumerate(arquivos_json, start=1)
    ]
    return rotulados, []


def ler_arquivo_json(
    caminho: Path,
    origem: str,
    exigir_ni: bool = True,
) -> tuple[ArquivoDados | None, list[Ocorrencia]]:
    """Lê e valida um arquivo JSON (aceitando UTF-8 puro e UTF-8 com BOM)."""
    ocorrencias: list[Ocorrencia] = []

    try:
        with caminho.open(encoding="utf-8-sig") as f:
            dados = json.load(f)
    except FileNotFoundError:
        ocorrencias.append(
            Ocorrencia(
                origem=origem,
                severidade=Severidade.ERRO,
                tipo="arquivo_nao_encontrado",
                identificador=None,
                detalhe=f"Arquivo não encontrado: '{caminho}'.",
            )
        )
        return None, ocorrencias
    except UnicodeDecodeError as exc:
        ocorrencias.append(
            Ocorrencia(
                origem=origem,
                severidade=Severidade.ERRO,
                tipo="codificacao_invalida",
                identificador=None,
                detalhe=f"Arquivo '{caminho}' fora do padrão UTF-8 (byte inválido na posição {exc.start}): {exc.reason}.",
            )
        )
        return None, ocorrencias
    except (json.JSONDecodeError, OSError) as exc:
        ocorrencias.append(
            Ocorrencia(
                origem=origem,
                severidade=Severidade.ERRO,
                tipo="json_invalido",
                identificador=None,
                detalhe=f"Falha ao interpretar JSON em '{caminho}': {exc}.",
            )
        )
        return None, ocorrencias

    if not isinstance(dados, dict):
        ocorrencias.append(
            Ocorrencia(
                origem=origem,
                severidade=Severidade.ERRO,
                tipo="estrutura_invalida",
                identificador=None,
                detalhe="Raiz do JSON não é um objeto válido.",
            )
        )
        return None, ocorrencias

    ni_raw = dados.get("ni")
    ni_limpo: str | None = None
    if isinstance(ni_raw, str) and ni_raw.strip():
        ni_limpo = ni_raw.strip()
    elif exigir_ni:
        ocorrencias.append(
            Ocorrencia(
                origem=origem,
                severidade=Severidade.ERRO,
                tipo="campo_ausente",
                identificador=None,
                detalhe="Campo 'ni' ausente ou inválido no cabeçalho do arquivo.",
            )
        )
        return None, ocorrencias

    gerado_em, oc_data = _parse_gerado_em(dados.get("geradoEm"), origem)
    if oc_data:
        ocorrencias.append(oc_data)

    apuracoes = dados.get("apuracao")
    if not isinstance(apuracoes, list):
        ocorrencias.append(
            Ocorrencia(
                origem=origem,
                severidade=Severidade.ERRO,
                tipo="campo_ausente",
                identificador=None,
                detalhe="Lista 'apuracao' ausente ou inválida.",
            )
        )
        return None, ocorrencias

    debitos_arquivo: dict[tuple[str, str], dict[str, Any]] = {}
    extras_arquivo: list[str] = [f"raiz.{k}" for k in dados if k not in CAMPOS_RAIZ_DOC]

    for idx_ap, apuracao in enumerate(apuracoes):
        if not isinstance(apuracao, dict):
            ocorrencias.append(
                Ocorrencia(
                    origem=origem,
                    severidade=Severidade.ERRO,
                    tipo="estrutura_invalida",
                    identificador=None,
                    detalhe=f"Item {idx_ap} de 'apuracao' não é um objeto.",
                )
            )
            continue

        extras_arquivo.extend(f"apuracao.{k}" for k in apuracao if k not in CAMPOS_APURACAO_DOC)
        pa = apuracao.get("pa")
        if not isinstance(pa, str) or not pa.strip():
            ocorrencias.append(
                Ocorrencia(
                    origem=origem,
                    severidade=Severidade.AVISO,
                    tipo="pa_vazio",
                    identificador=None,
                    detalhe=f"Período de apuração ('pa') vazio ou ausente no bloco {idx_ap}.",
                )
            )
            pa_normalizado = None
        else:
            pa_normalizado = pa.strip()

        lista_debitos = apuracao.get("debitos")
        if not isinstance(lista_debitos, list):
            ocorrencias.append(
                Ocorrencia(
                    origem=origem,
                    severidade=Severidade.ERRO,
                    tipo="campo_ausente",
                    identificador=None,
                    detalhe=f"Lista 'debitos' ausente ou inválida no PA '{pa_normalizado or 'N/A'}'.",
                )
            )
            continue

        for debito in lista_debitos:
            if not isinstance(debito, dict):
                ocorrencias.append(
                    Ocorrencia(
                        origem=origem,
                        severidade=Severidade.ERRO,
                        tipo="estrutura_invalida",
                        identificador=None,
                        detalhe="Registro dentro de 'debitos' não é um objeto.",
                    )
                )
                continue

            chave_raw = debito.get("chave")
            chave_ok, oc_chave = validar_chave(chave_raw, origem)
            if not chave_ok and oc_chave:
                ocorrencias.append(oc_chave)
                continue

            chave_limpa = chave_raw.strip()  # type: ignore[union-attr]
            emissao_raw = debito.get("emissao")
            if not isinstance(emissao_raw, str) or not emissao_raw.strip():
                ocorrencias.append(
                    Ocorrencia(
                        origem=origem,
                        severidade=Severidade.ERRO,
                        tipo="campo_ausente",
                        identificador=chave_limpa,
                        detalhe="Campo 'emissao' ausente ou inválido no débito.",
                    )
                )
                continue

            emissao_limpa = emissao_raw.strip()
            identificador = (chave_limpa, emissao_limpa)

            if identificador in debitos_arquivo:
                ocorrencias.append(
                    Ocorrencia(
                        origem=origem,
                        severidade=Severidade.ERRO,
                        tipo="duplicidade_intra_arquivo",
                        identificador=f"{chave_limpa}|{emissao_limpa}",
                        detalhe="Débito duplicado dentro do mesmo arquivo; mantendo a primeira ocorrência.",
                    )
                )
                continue

            # Código fora das tabelas vira pendência (aviso), mas o débito continua no processamento.
            for tipo_desconhecido, motivo in listar_codigos_desconhecidos(debito):
                ocorrencias.append(
                    Ocorrencia(
                        origem=origem,
                        severidade=Severidade.AVISO,
                        tipo=tipo_desconhecido,
                        identificador=f"{chave_limpa}|{emissao_limpa}",
                        detalhe=motivo,
                    )
                )

            extras_debito = [f"debito.{k}" for k in debito if k not in CAMPOS_DEBITO_DOC]
            cbs_bruto = debito.get("cbs")
            if isinstance(cbs_bruto, dict):
                extras_debito.extend(f"cbs.{k}" for k in cbs_bruto if k not in TODOS_CAMPOS_CBS)
            extras_arquivo.extend(extras_debito)

            debitos_arquivo[identificador] = {
                **debito,
                "chave": chave_limpa,
                "emissao": emissao_limpa,
                "pa": pa_normalizado,
                "_origem": origem,
                "_extras": extras_debito,
            }

    return ArquivoDados(
        origem=origem,
        caminho=caminho,
        ni=ni_limpo,
        gerado_em=gerado_em,
        debitos=debitos_arquivo,
        tiquete=dados.get("tiqueteSolicitacao"),
        ni_consumidor=dados.get("niConsumidor"),
        gerado_em_texto=dados.get("geradoEm"),
        campos_extras=tuple(dict.fromkeys(extras_arquivo)),
    ), ocorrencias


def consolidar_base_api(
    arquivos_api: list[ArquivoDados],
) -> tuple[dict[tuple[str, str], dict[str, Any]], int]:
    """Ordena os arquivos da API por 'geradoEm' e aplica upsert incremental."""
    arquivos_ordenados = sorted(arquivos_api, key=lambda arq: arq.gerado_em)
    base_api: dict[tuple[str, str], dict[str, Any]] = {}
    atualizacoes_incrementais = 0

    for arq in arquivos_ordenados:
        for identificador, debito in arq.debitos.items():
            if identificador in base_api:
                atualizacoes_incrementais += 1
            base_api[identificador] = dict(debito)

    return base_api, atualizacoes_incrementais


def consolidar_notas_contabilidade(
    arquivos_notas: list[ArquivoDados],
) -> tuple[dict[tuple[str, str], dict[str, Any]], list[Ocorrencia]]:
    """Unifica múltiplos arquivos de notas da contabilidade, detectando duplicidades entre eles."""
    base_notas: dict[tuple[str, str], dict[str, Any]] = {}
    ocorrencias: list[Ocorrencia] = []

    for arq in arquivos_notas:
        for identificador, debito in arq.debitos.items():
            if identificador in base_notas:
                origem_anterior = base_notas[identificador].get("_origem", "arquivo anterior")
                ocorrencias.append(
                    Ocorrencia(
                        origem=arq.origem,
                        severidade=Severidade.ERRO,
                        tipo="duplicidade_entre_notas",
                        identificador=f"{identificador[0]}|{identificador[1]}",
                        detalhe=(
                            f"Débito já escriturado em '{origem_anterior}'; "
                            "mantendo a primeira ocorrência."
                        ),
                    )
                )
                continue
            base_notas[identificador] = dict(debito)

    return base_notas, ocorrencias


def validar_campos_cbs(
    debitos: dict[tuple[str, str], dict[str, Any]],
) -> list[Ocorrencia]:
    """
    Confere a estrutura do bloco 'cbs' de cada débito: bloco presente, campos
    obrigatórios presentes e valores numéricos. Não faz conta com os valores.
    """
    ocorrencias: list[Ocorrencia] = []

    for identificador, debito in debitos.items():
        id_str = f"{identificador[0]}|{identificador[1]}"
        origem = debito.get("_origem", "DESCONHECIDA")
        cbs = debito.get("cbs")

        if not isinstance(cbs, dict):
            ocorrencias.append(
                Ocorrencia(
                    origem=origem,
                    severidade=Severidade.ERRO,
                    tipo="campo_ausente",
                    identificador=id_str,
                    detalhe="Objeto 'cbs' ausente ou inválido.",
                )
            )
            continue

        faltantes = [
            campo for campo in CAMPOS_CBS_OBRIGATORIOS
            if _campo_obrigatorio_ausente(cbs, campo)
        ]
        if faltantes:
            ocorrencias.append(
                Ocorrencia(
                    origem=origem,
                    severidade=Severidade.ERRO,
                    tipo="campo_obrigatorio_cbs_ausente",
                    identificador=id_str,
                    detalhe=f"Campo(s) obrigatório(s) ausente(s) em 'cbs': {', '.join(faltantes)}.",
                )
            )
            continue

        campos_verificar = sorted(set(TODOS_CAMPOS_CBS) | set(cbs.keys()))

        for campo in campos_verificar:
            if _normalizar_valor_cbs(cbs.get(campo)) is None:
                ocorrencias.append(
                    Ocorrencia(
                        origem=origem,
                        severidade=Severidade.ERRO,
                        tipo="valor_cbs_invalido",
                        identificador=id_str,
                        detalhe=f"Valor não numérico em 'cbs.{campo}': {cbs.get(campo)!r}.",
                    )
                )
                break

    return ocorrencias


def _diagnosticar_elegibilidade_cbs(debito: dict[str, Any], lado: str) -> list[str]:
    """
    Portão de elegibilidade: verifica se o bloco 'cbs' de um lado possui estrutura
    mínima e valores numéricos válidos antes de permitir a conciliação.
    """
    cbs = debito.get("cbs")
    if not isinstance(cbs, dict):
        return [f"{lado}: bloco 'cbs' ausente ou inválido"]

    motivos: list[str] = []
    for campo in CAMPOS_CBS_OBRIGATORIOS:
        if _campo_obrigatorio_ausente(cbs, campo):
            motivos.append(f"{lado}: campo obrigatório 'cbs.{campo}' ausente")

    campos_verificar = sorted(set(TODOS_CAMPOS_CBS) | set(cbs.keys()))
    for campo in campos_verificar:
        if _normalizar_valor_cbs(cbs.get(campo)) is None:
            motivos.append(f"{lado}: valor inválido em 'cbs.{campo}' ({cbs.get(campo)!r})")

    return motivos


def _comparar_bloco_cbs(
    deb_api: dict[str, Any],
    deb_contab: dict[str, Any],
) -> list[DiferencaCampo]:
    """
    Compara exclusivamente os campos numéricos de 'cbs' entre registros já
    aprovados pelo portão de elegibilidade. Campo opcional ausente vale 0.
    """
    diferencas: list[DiferencaCampo] = []
    cbs_api: dict[str, Any] = deb_api["cbs"]
    cbs_contab: dict[str, Any] = deb_contab["cbs"]

    campos_cbs = sorted(set(TODOS_CAMPOS_CBS) | set(cbs_api.keys()) | set(cbs_contab.keys()))

    for campo in campos_cbs:
        val_api = _normalizar_valor_cbs(cbs_api.get(campo))
        val_contab = _normalizar_valor_cbs(cbs_contab.get(campo))

        assert val_api is not None and val_contab is not None
        if val_api != val_contab:
            diferencas.append(
                DiferencaCampo(
                    campo=f"cbs.{campo}",
                    valor_api=val_api,
                    valor_contabilidade=val_contab,
                )
            )

    return diferencas


def conciliar_debitos(
    base_api: dict[tuple[str, str], dict[str, Any]],
    debitos_contabilidade: dict[tuple[str, str], dict[str, Any]],
) -> ResultadoConciliacao:
    """Cruza a base consolidada da API contra os débitos consolidados da contabilidade."""
    resultado = ResultadoConciliacao()
    todos_identificadores = sorted(set(base_api.keys()) | set(debitos_contabilidade.keys()))

    for identificador in todos_identificadores:
        na_api = identificador in base_api
        na_contab = identificador in debitos_contabilidade

        if na_api and not na_contab:
            resultado.somente_api.append(identificador)
            continue

        if na_contab and not na_api:
            resultado.somente_contabilidade.append(identificador)
            continue

        deb_api = base_api[identificador]
        deb_contab = debitos_contabilidade[identificador]

        motivos_pendencia = (
            _diagnosticar_elegibilidade_cbs(deb_api, "API")
            + _diagnosticar_elegibilidade_cbs(deb_contab, "Contabilidade")
        )
        if motivos_pendencia:
            resultado.pendentes.append(
                ItemPendente(
                    identificador=identificador,
                    nota_api=deb_api,
                    nota_contabilidade=deb_contab,
                    motivos=motivos_pendencia,
                )
            )
            continue

        diferencas = _comparar_bloco_cbs(deb_api, deb_contab)

        if diferencas:
            resultado.divergentes.append(
                ItemDivergente(
                    identificador=identificador,
                    nota_api=deb_api,
                    nota_contabilidade=deb_contab,
                    diferencas=diferencas,
                )
            )
        else:
            resultado.sem_alteracao.append(
                ItemConciliado(
                    identificador=identificador,
                    nota_api=deb_api,
                )
            )

    return resultado


def _formatar_valor_campo(valor_bruto: Any) -> str:
    """Formata com vírgula decimal (ausente = 0,00); valor não numérico aparece como veio."""
    valor_dec = _normalizar_valor_cbs(valor_bruto)
    if valor_dec is not None:
        return formatar_decimal_br(valor_dec)
    return repr(valor_bruto)


def _formatar_resumo_nota(nota: dict[str, Any], completo: bool = False) -> str:
    """
    Formata uma nota de débito sem despejar dicionário cru. Mostra todos os campos
    de 'cbs' (ausente = 0,00). Com completo=True (notas da API), mostra também
    origem, documento, registro, atualização e campos extras.
    """
    identificacao = f"Origem={nota.get('_origem')} | PA={nota.get('pa') or 'N/A'}"
    if completo:
        identificacao += (
            f" | origem={descrever_origem(nota.get('origem'))}"
            f" | documento={descrever_documento(nota.get('documento'))}"
            f" | registro={texto_ou_ausente(nota.get('registro'))}"
            f" | atualizacao={texto_ou_ausente(nota.get('atualizacao'))}"
        )

    cbs = nota.get("cbs")
    if not isinstance(cbs, dict):
        texto = f"{identificacao} | CBS=<ausente/inválido>"
    else:
        campos_str = ", ".join(
            f"{campo}={_formatar_valor_campo(cbs.get(campo))}" for campo in CAMPOS_CBS_EXIBICAO
        )
        texto = f"{identificacao} | CBS({campos_str})"

    extras = nota.get("_extras")
    if completo and extras:
        texto += f" | campos extras encontrados: {', '.join(extras)}"
    return texto


def _exibir_dados_completos_api(
    arquivos_api: list[ArquivoDados],
    base_api: dict[tuple[str, str], dict[str, Any]],
    subseparador: str,
) -> None:
    """Mostra todos os campos documentados de cada arquivo e de cada débito da API."""
    print(f"\n{subseparador}")
    print("DADOS COMPLETOS DA API (TODOS OS CAMPOS; AUSENTE = 0,00)")
    print(subseparador)
    for arq in arquivos_api:
        print(
            f"  {arq.origem}: tiqueteSolicitacao={resumir_tiquete(arq.tiquete)} | "
            f"ni={mascarar_identificador(arq.ni)} | niConsumidor={mascarar_identificador(arq.ni_consumidor)} | "
            f"geradoEm={texto_ou_ausente(arq.gerado_em_texto)} | débitos={len(arq.debitos)}"
        )
        if arq.campos_extras:
            print(f"       campos extras encontrados: {', '.join(arq.campos_extras)}")

    debitos_ordenados = sorted(
        base_api.values(),
        key=lambda d: (chave_ordenacao_pa(d.get("pa")), d.get("chave", ""), d.get("emissao", "")),
    )
    pa_atual: Any = object()
    for debito in debitos_ordenados:
        if debito.get("pa") != pa_atual:
            pa_atual = debito.get("pa")
            print(f"\n  PA {pa_atual or 'N/A'}")
        print(f"  - Chave: {exibir_chave(debito.get('chave'))} | Emissão: {debito.get('emissao')}")
        print(f"       {_formatar_resumo_nota(debito, completo=True)}")


def _linhas_csv_debitos(
    arquivos_api: list[ArquivoDados],
    base_api: dict[tuple[str, str], dict[str, Any]],
) -> list[dict[str, str]]:
    """Uma linha por débito da base consolidada da API, uma coluna por campo documentado."""
    por_origem = {arq.origem: arq for arq in arquivos_api}
    linhas: list[dict[str, str]] = []
    debitos_ordenados = sorted(
        base_api.values(),
        key=lambda d: (chave_ordenacao_pa(d.get("pa")), d.get("chave", ""), d.get("emissao", "")),
    )
    for debito in debitos_ordenados:
        arq = por_origem.get(debito.get("_origem"))
        cbs = debito.get("cbs") if isinstance(debito.get("cbs"), dict) else {}
        linha = {
            "arquivo": arq.caminho.name if arq else str(debito.get("_origem", "")),
            "pa": celula_texto(debito.get("pa")),
            "tiqueteSolicitacao": resumir_tiquete(arq.tiquete) if arq else "ausente",
            "ni": celula_identificador(arq.ni if arq else None),
            "niConsumidor": celula_identificador(arq.ni_consumidor if arq else None),
            "geradoEm": celula_texto(arq.gerado_em_texto if arq else None),
            "origem": celula_texto(codigo_para_celula(debito.get("origem"))),
            "origem_nome": nome_origem(debito.get("origem")),
            "documento": celula_texto(codigo_para_celula(debito.get("documento"))),
            "documento_nome": nome_documento(debito.get("documento")),
            "chave": celula_identificador(debito.get("chave")),
            "emissao": celula_texto(debito.get("emissao")),
            "registro": celula_texto(debito.get("registro")),
            "atualizacao": celula_texto(debito.get("atualizacao")),
            "campos_extras": ", ".join(debito.get("_extras") or []),
        }
        for campo in CAMPOS_CBS_EXIBICAO:
            linha[f"cbs.{campo}"] = celula_texto(_formatar_valor_campo(cbs.get(campo)))
        linhas.append(linha)
    return linhas


def exibir_relatorio(
    ni_empresa: str | None,
    arquivos_api: list[ArquivoDados],
    total_api_esperados: int,
    arquivos_notas: list[ArquivoDados],
    total_notas_esperados: int,
    arquivos_descartados: list[ArquivoDescartado],
    atualizacoes_api: int,
    resultado: ResultadoConciliacao,
    ocorrencias: list[Ocorrencia],
    base_api: dict[tuple[str, str], dict[str, Any]] | None = None,
    nis_conhecidos: set[str] | None = None,
) -> None:
    # Máscara só na tela: NI sempre; chave só com CBS_MASCARAR_CHAVE=1. CSV e cálculos usam o valor completo.
    nis = nis_conhecidos or set()
    separador = "=" * 78
    subseparador = "-" * 78

    print(separador)
    ni_titulo = mascarar_identificador(ni_empresa) if ni_empresa else "NÃO IDENTIFICADO"
    print(f"RELATÓRIO DE CONCILIAÇÃO CBS | NI BASE EMPRESA (API): {ni_titulo}")
    print(separador)

    if arquivos_descartados:
        print(
            f"[!] ATENÇÃO: RESULTADO INCOMPLETO — {len(arquivos_descartados)} arquivo(s) "
            "descartado(s) antes da conciliação:"
        )
        for desc in arquivos_descartados:
            print(mascarar_nis_no_texto(f"    * [{desc.categoria}] {desc.origem} ({desc.tipo}): {desc.motivo}", nis))
        print(subseparador)

    print(
        f"Arquivos API consolidados    : {len(arquivos_api)}/{total_api_esperados} "
        f"(atualizações incrementais: {atualizacoes_api})"
    )
    print(f"Arquivos Notas consolidados  : {len(arquivos_notas)}/{total_notas_esperados}")
    print(f"Sem alteração                : {len(resultado.sem_alteracao)}")
    print(f"Com divergência (CBS)        : {len(resultado.divergentes)}")
    print(f"Pendentes de saneamento      : {len(resultado.pendentes)}")
    print(f"Somente na API               : {len(resultado.somente_api)}")
    print(f"Somente na Contabilidade     : {len(resultado.somente_contabilidade)}")

    if resultado.sem_alteracao:
        print(f"\n{subseparador}")
        print("DÉBITOS SEM ALTERAÇÃO (DADOS DA NOTA NA API)")
        print(subseparador)
        for item in resultado.sem_alteracao:
            chave, emissao = item.identificador
            print(f"  [OK] Chave: {exibir_chave(chave)} | Emissão: {emissao}")
            print(f"       API -> {_formatar_resumo_nota(item.nota_api, completo=True)}")

    if resultado.divergentes:
        print(f"\n{subseparador}")
        print("DETALHAMENTO DE DIVERGÊNCIAS (API vs. CONTABILIDADE)")
        print(subseparador)
        for item in resultado.divergentes:
            chave, emissao = item.identificador
            print(f"  [DIVERGENTE] Chave: {exibir_chave(chave)} | Emissão: {emissao}")
            print(f"       Nota API          -> {_formatar_resumo_nota(item.nota_api, completo=True)}")
            print(f"       Nota Contabilidade-> {_formatar_resumo_nota(item.nota_contabilidade)}")
            print("       Campos divergentes:")
            for diff in item.diferencas:
                print(
                    f"         * {diff.campo}: API={_formatar_valor_campo(diff.valor_api)} "
                    f"| Contabilidade={_formatar_valor_campo(diff.valor_contabilidade)}"
                )

    if resultado.pendentes:
        print(f"\n{subseparador}")
        print("DÉBITOS PENDENTES DE SANEAMENTO (NÃO CONCILIADOS)")
        print(subseparador)
        for item in resultado.pendentes:
            chave, emissao = item.identificador
            print(f"  [PENDENTE] Chave: {exibir_chave(chave)} | Emissão: {emissao}")
            print(f"       Nota API          -> {_formatar_resumo_nota(item.nota_api, completo=True)}")
            print(f"       Nota Contabilidade-> {_formatar_resumo_nota(item.nota_contabilidade)}")
            for motivo in item.motivos:
                print(f"         * {motivo}")

    if resultado.somente_api:
        notas_descartadas = any(d.categoria == "CONTABILIDADE" for d in arquivos_descartados)
        aviso_notas = (
            " [!] SUJEITO A FALSOS POSITIVOS (ARQUIVO DE NOTAS DESCARTADO)"
            if notas_descartadas
            else ""
        )
        print(f"\n{subseparador}")
        print(f"DÉBITOS SOMENTE NA API (AUSENTES NA CONTABILIDADE){aviso_notas}")
        print(subseparador)
        for chave, emissao in resultado.somente_api:
            print(f"  - {exibir_chave(chave)} | Emissão: {emissao}")

    if resultado.somente_contabilidade:
        api_descartada = any(d.categoria == "API" for d in arquivos_descartados)
        aviso_api = (
            " [!] SUJEITO A FALSOS POSITIVOS (ARQUIVO DA API DESCARTADO)"
            if api_descartada
            else ""
        )
        print(f"\n{subseparador}")
        print(f"DÉBITOS SOMENTE NA CONTABILIDADE (AUSENTES NA API){aviso_api}")
        print(subseparador)
        for chave, emissao in resultado.somente_contabilidade:
            print(f"  - {exibir_chave(chave)} | Emissão: {emissao}")

    if base_api is not None:
        _exibir_dados_completos_api(arquivos_api, base_api, subseparador)

    print(f"\n{subseparador}")
    print(f"CADERNO DE OCORRÊNCIAS ({len(ocorrencias)})")
    print(subseparador)
    if not ocorrencias:
        print("  Nenhuma ocorrência registrada.")
    else:
        for oc in ocorrencias:
            id_str = f" [{exibir_identificador_ocorrencia(oc.identificador)}]" if oc.identificador else ""
            linha = f"  [{oc.severidade.value.upper()}] {oc.origem} | {oc.tipo}{id_str}: {oc.detalhe}"
            print(mascarar_nis_no_texto(linha, nis))
    print(separador)


@dataclass
class DadosDebitos:
    """Tudo o que a leitura e a conciliação produzem (usado pela tela e pelo converter_tabela.py)."""
    ni_empresa: str | None
    arquivos_api: list[ArquivoDados]
    total_api_esperados: int
    arquivos_notas: list[ArquivoDados]
    total_notas_esperados: int
    arquivos_descartados: list[ArquivoDescartado]
    ocorrencias: list[Ocorrencia]
    nis_conhecidos: set[str]
    atualizacoes_api: int = 0
    resultado: ResultadoConciliacao = field(default_factory=ResultadoConciliacao)
    base_api: dict[tuple[str, str], dict[str, Any]] | None = None
    debitos_contabilidade: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)


def pastas_debitos(raiz: Path) -> tuple[Path, Path]:
    """Pasta dos JSON da API e pasta das notas da contabilidade (variáveis do .env)."""
    pasta_api = raiz / os.getenv("CBS_PASTA_SAIDA", "CODIGO/json_api")
    pasta_notas = raiz / os.getenv("CBS_PASTA_NOTAS", "CODIGO/notas_contabilidade")
    return pasta_api, pasta_notas


def carregar_e_conciliar_debitos(pasta_api: Path, pasta_notas: Path) -> DadosDebitos:
    """Lê as duas pastas, filtra o NI, consolida a API e concilia com as notas."""
    todas_ocorrencias: list[Ocorrencia] = []
    arquivos_descartados: list[ArquivoDescartado] = []
    arquivos_api_brutos: list[ArquivoDados] = []
    arquivos_notas_brutos: list[ArquivoDados] = []

    caminhos_api, oc_pasta_api = listar_arquivos_json_pasta(
        pasta=pasta_api,
        prefixo_rotulo="API",
        origem_sistema="SISTEMA (PASTA API)",
        severidade_vazio=Severidade.ERRO,
    )
    todas_ocorrencias.extend(oc_pasta_api)

    caminhos_notas, oc_pasta_notas = listar_arquivos_json_pasta(
        pasta=pasta_notas,
        prefixo_rotulo="NOTA",
        origem_sistema="SISTEMA (PASTA NOTAS)",
        severidade_vazio=Severidade.AVISO,
    )
    todas_ocorrencias.extend(oc_pasta_notas)

    for rotulo, caminho in caminhos_api:
        origem = f"{rotulo} ({caminho.name})"
        arq, ocorrencias = ler_arquivo_json(caminho, origem, exigir_ni=True)
        todas_ocorrencias.extend(ocorrencias)
        if arq is not None:
            arquivos_api_brutos.append(arq)
        else:
            oc_principal = ocorrencias[-1] if ocorrencias else None
            arquivos_descartados.append(
                ArquivoDescartado(
                    origem=origem,
                    categoria="API",
                    tipo=oc_principal.tipo if oc_principal else "erro_leitura",
                    motivo=oc_principal.detalhe if oc_principal else "Falha na leitura do arquivo.",
                )
            )

    for rotulo, caminho in caminhos_notas:
        origem = f"{rotulo} ({caminho.name})"
        arq, ocorrencias = ler_arquivo_json(caminho, origem, exigir_ni=False)
        todas_ocorrencias.extend(ocorrencias)
        if arq is not None:
            arquivos_notas_brutos.append(arq)
        else:
            oc_principal = ocorrencias[-1] if ocorrencias else None
            arquivos_descartados.append(
                ArquivoDescartado(
                    origem=origem,
                    categoria="CONTABILIDADE",
                    tipo=oc_principal.tipo if oc_principal else "erro_leitura",
                    motivo=oc_principal.detalhe if oc_principal else "Falha na leitura do arquivo.",
                )
            )

    ni_empresa, arquivos_api, arquivos_notas, ocorrencias_ni, descartados_ni = (
        resolver_e_filtrar_ni(arquivos_api_brutos, arquivos_notas_brutos)
    )
    todas_ocorrencias.extend(ocorrencias_ni)
    arquivos_descartados.extend(descartados_ni)

    # NIs lidos (completo, base e niConsumidor): usados só para mascarar textos na tela.
    nis_conhecidos: set[str] = set()
    for arq_lido in arquivos_api_brutos + arquivos_notas_brutos:
        for valor in (arq_lido.ni, _extrair_ni_base(arq_lido.ni), arq_lido.ni_consumidor):
            if isinstance(valor, str) and valor.strip():
                nis_conhecidos.add(valor.strip())

    dados = DadosDebitos(
        ni_empresa=ni_empresa,
        arquivos_api=arquivos_api,
        total_api_esperados=len(caminhos_api),
        arquivos_notas=arquivos_notas,
        total_notas_esperados=len(caminhos_notas),
        arquivos_descartados=arquivos_descartados,
        ocorrencias=todas_ocorrencias,
        nis_conhecidos=nis_conhecidos,
    )
    if not arquivos_api:
        return dados

    base_api, atualizacoes_api = consolidar_base_api(arquivos_api)
    debitos_contabilidade, ocorrencias_notas_dup = consolidar_notas_contabilidade(arquivos_notas)
    todas_ocorrencias.extend(ocorrencias_notas_dup)

    todas_ocorrencias.extend(validar_campos_cbs(base_api))
    todas_ocorrencias.extend(validar_campos_cbs(debitos_contabilidade))

    resultado = conciliar_debitos(
        base_api=base_api,
        debitos_contabilidade=debitos_contabilidade,
    )
    dados.atualizacoes_api = atualizacoes_api
    dados.resultado = resultado
    dados.base_api = base_api
    dados.debitos_contabilidade = debitos_contabilidade
    return dados


def main() -> None:
    exportar_csv = ler_opcao_csv(sys.argv[1:], "ler_debito.py")
    raiz = localizar_raiz_projeto()
    carregar_env(raiz / ".env")

    dados = carregar_e_conciliar_debitos(*pastas_debitos(raiz))

    exibir_relatorio(
        ni_empresa=dados.ni_empresa,
        arquivos_api=dados.arquivos_api,
        total_api_esperados=dados.total_api_esperados,
        arquivos_notas=dados.arquivos_notas,
        total_notas_esperados=dados.total_notas_esperados,
        arquivos_descartados=dados.arquivos_descartados,
        atualizacoes_api=dados.atualizacoes_api,
        resultado=dados.resultado,
        ocorrencias=dados.ocorrencias,
        base_api=dados.base_api,
        nis_conhecidos=dados.nis_conhecidos,
    )

    if dados.base_api is None:
        print("[PARADA CRÍTICA] Nenhum arquivo válido da API disponível para servir de base.")
        if exportar_csv:
            print("[CSV] Nada exportado: não há débitos válidos da API.")
        return

    if exportar_csv:
        destino = escrever_csv(
            pasta_relatorios(raiz),
            "debitos_api",
            COLUNAS_CSV_DEBITOS,
            _linhas_csv_debitos(dados.arquivos_api, dados.base_api),
        )
        print(f"[CSV] {len(dados.base_api)} débito(s) exportado(s) para: {destino}")


if __name__ == "__main__":
    main()