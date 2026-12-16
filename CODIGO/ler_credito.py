"""
Leitura dos créditos de CBS baixados da API (somente API, sem notas da contabilidade).

Lê todos os arquivos de CBS_PASTA_SAIDA_CREDITOS (padrão CODIGO/json_api_creditos),
acumula por (chave, emissao, origem) e mostra todos os campos documentados, com total por PA.
A origem entra na identidade porque um crédito normal e o cancelamento/devolução da
mesma nota podem ter a mesma chave e a mesma emissão.
Mostra só os valores da API: o programa não faz conta sobre os créditos
(além do total por PA).
"""
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

from cbs_csv import celula_identificador, celula_texto, escrever_csv, ler_opcao_csv, pasta_relatorios
from cbs_tabelas import (
    chave_ordenacao_pa,
    codigo_inteiro,
    codigo_para_celula,
    descrever_documento,
    descrever_origem,
    exibir_chave,
    exibir_identificador_ocorrencia,
    formatar_decimal_br,
    listar_codigos_desconhecidos,
    mascarar_identificador,
    mascarar_nis_no_texto,
    nome_documento,
    nome_origem,
    resumir_tiquete,
    texto_ou_ausente,
)
from ler_debito import (
    Ocorrencia,
    Severidade,
    _extrair_ni_base,
    _normalizar_valor_cbs,
    _parse_gerado_em,
    carregar_env,
    listar_arquivos_json_pasta,
    localizar_raiz_projeto,
    validar_chave,
)

PASTA_CREDITOS_PADRAO = "CODIGO/json_api_creditos"

CAMPOS_RAIZ_DOC = ("tiqueteSolicitacao", "ni", "niConsumidor", "geradoEm", "apuracao")
CAMPOS_APURACAO_DOC = ("pa", "creditos")
CAMPOS_CREDITO_DOC = ("origem", "documento", "chave", "emissao", "registro", "atualizacao", "cbs")

# Campos numéricos de cbs, pelo caminho dentro do bloco. Ausente = 0.
CAMPOS_CBS: tuple[tuple[str, ...], ...] = (
    ("apurado",),
    ("excedente",),
    ("apropriacao", "inapropriavel"),
    ("apropriacao", "suspenso"),
    ("apropriacao", "prescrito"),
    ("apropriacao", "aApropriar"),
    ("apropriacao", "apropriado"),
    ("apropriacao", "utilizacao", "inutilizavel"),
    ("apropriacao", "utilizacao", "utilizado"),
    ("apropriacao", "utilizacao", "restabelecido"),
    ("apropriacao", "utilizacao", "naoUtilizado", "saldoCredor"),
    ("apropriacao", "utilizacao", "naoUtilizado", "pedidoRessarcimento"),
)
NOMES_CBS: tuple[str, ...] = tuple("cbs." + ".".join(c) for c in CAMPOS_CBS)

# Obrigatórios pela documentação: apurado e saldoCredor (valores) e os blocos que os contêm.
BLOCOS_OBRIGATORIOS: tuple[tuple[str, ...], ...] = (
    ("apropriacao",),
    ("apropriacao", "utilizacao"),
    ("apropriacao", "utilizacao", "naoUtilizado"),
)
VALORES_OBRIGATORIOS: tuple[tuple[str, ...], ...] = (
    ("apurado",),
    ("apropriacao", "utilizacao", "naoUtilizado", "saldoCredor"),
)

# Chaves documentadas de cada bloco (o que sobrar é "campo extra").
CHAVES_DOC_POR_BLOCO: dict[tuple[str, ...], tuple[str, ...]] = {
    (): ("apurado", "excedente", "apropriacao"),
    ("apropriacao",): ("inapropriavel", "suspenso", "prescrito", "aApropriar", "apropriado", "utilizacao"),
    ("apropriacao", "utilizacao"): ("inutilizavel", "utilizado", "restabelecido", "naoUtilizado"),
    ("apropriacao", "utilizacao", "naoUtilizado"): ("saldoCredor", "pedidoRessarcimento"),
}

DATA_MINIMA = datetime.min.replace(tzinfo=timezone.utc)
ORIGEM_DESCONHECIDA = "?"

# Identidade de um crédito: (chave, emissao, origem). Origem ausente/inválida = "?".
Identificador = tuple[str, str, str]

COLUNAS_CSV_CREDITOS: list[str] = [
    "arquivo", "pa", "tiqueteSolicitacao", "ni", "niConsumidor", "geradoEm",
    "origem", "origem_nome", "documento", "documento_nome",
    "chave", "emissao", "registro", "atualizacao",
    *NOMES_CBS,
    "pendencias", "campos_extras",
]


@dataclass
class Credito:
    identificador: Identificador
    bruto: dict[str, Any]
    pa: str | None
    arquivo: "ArquivoCreditos"
    valores: dict[str, Decimal | None]       # None = valor não numérico
    valores_brutos: dict[str, Any]
    atualizacao: datetime
    pendencias: list[str] = field(default_factory=list)
    extras: list[str] = field(default_factory=list)


@dataclass
class ArquivoCreditos:
    origem: str
    caminho: Path
    ni: str | None
    ni_consumidor: Any
    tiquete: Any
    gerado_em: datetime
    gerado_em_texto: Any
    qtd_apuracoes: int = 0
    creditos: dict[Identificador, Credito] = field(default_factory=dict)
    extras: list[str] = field(default_factory=list)


@dataclass
class BaseCreditos:
    creditos: dict[Identificador, Credito] = field(default_factory=dict)
    substituidos: int = 0
    mantidos_por_atualizacao: int = 0


def _ocorrencia(origem: str, tipo: str, detalhe: str, identificador: str | None = None,
                severidade: Severidade = Severidade.ERRO) -> Ocorrencia:
    return Ocorrencia(origem=origem, severidade=severidade, tipo=tipo,
                      identificador=identificador, detalhe=detalhe)


def _navegar(cbs: dict[str, Any], caminho: tuple[str, ...]) -> tuple[bool, Any]:
    """Devolve (presente, valor) seguindo o caminho dentro de cbs."""
    no: Any = cbs
    for parte in caminho:
        if not isinstance(no, dict) or parte not in no:
            return False, None
        no = no[parte]
    return True, no


def origem_para_identidade(valor: Any) -> str:
    """Origem como texto para a identidade: "0", "30"...; ausente ou inválida -> "?"."""
    codigo = codigo_inteiro(valor)
    return ORIGEM_DESCONHECIDA if codigo is None else str(codigo)


def texto_identificador(identificador: Identificador) -> str:
    return "|".join(identificador)


def _parse_atualizacao(valor: Any) -> datetime | None:
    if not isinstance(valor, str) or not valor.strip():
        return None
    try:
        data = datetime.fromisoformat(valor.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return data if data.tzinfo else data.replace(tzinfo=timezone.utc)


def analisar_cbs(cbs: Any) -> tuple[dict[str, Decimal | None], dict[str, Any], list[str], list[str]]:
    """Lê os 12 campos numéricos, aponta pendências (obrigatório ausente, valor inválido) e extras."""
    valores: dict[str, Decimal | None] = {}
    brutos: dict[str, Any] = {}
    pendencias: list[str] = []
    extras: list[str] = []

    if not isinstance(cbs, dict):
        for nome in NOMES_CBS:
            valores[nome] = None
            brutos[nome] = None
        return valores, brutos, ["bloco 'cbs' ausente ou inválido"], extras

    for bloco, chaves_doc in CHAVES_DOC_POR_BLOCO.items():
        presente, no = _navegar(cbs, bloco) if bloco else (True, cbs)
        if presente and isinstance(no, dict):
            prefixo = "cbs." + "".join(f"{p}." for p in bloco)
            extras.extend(f"{prefixo}{k}" for k in no if k not in chaves_doc)

    for bloco in BLOCOS_OBRIGATORIOS:
        presente, no = _navegar(cbs, bloco)
        nome = "cbs." + ".".join(bloco)
        if not presente:
            pendencias.append(f"bloco obrigatório '{nome}' ausente")
        elif not isinstance(no, dict):
            pendencias.append(f"bloco '{nome}' não é um objeto ({no!r})")

    for caminho in VALORES_OBRIGATORIOS:
        presente, valor = _navegar(cbs, caminho)
        if not presente or valor is None or (isinstance(valor, str) and not valor.strip()):
            pendencias.append(f"campo obrigatório 'cbs.{'.'.join(caminho)}' ausente")

    for caminho, nome in zip(CAMPOS_CBS, NOMES_CBS):
        presente, valor = _navegar(cbs, caminho)
        brutos[nome] = valor if presente else None
        convertido = _normalizar_valor_cbs(valor if presente else None)
        valores[nome] = convertido
        if convertido is None:
            pendencias.append(f"valor não numérico em '{nome}': {valor!r}")

    return valores, brutos, pendencias, extras


def ler_arquivo_creditos(caminho: Path, origem: str) -> tuple[ArquivoCreditos | None, list[Ocorrencia]]:
    """Lê um arquivo de créditos. Arquivo inválido devolve None e a ocorrência (não interrompe)."""
    ocorrencias: list[Ocorrencia] = []
    try:
        with caminho.open(encoding="utf-8-sig") as f:
            dados = json.load(f, parse_float=Decimal)
    except UnicodeDecodeError as exc:
        return None, [_ocorrencia(origem, "codificacao_invalida",
                                  f"Arquivo fora do padrão UTF-8 (posição {exc.start}): {exc.reason}.")]
    except (json.JSONDecodeError, OSError) as exc:
        return None, [_ocorrencia(origem, "json_invalido", f"Falha ao interpretar JSON: {exc}.")]

    if not isinstance(dados, dict):
        return None, [_ocorrencia(origem, "estrutura_invalida", "Raiz do JSON não é um objeto.")]

    ni = dados.get("ni")
    if not isinstance(ni, str) or not ni.strip():
        return None, [_ocorrencia(origem, "campo_ausente", "Campo 'ni' ausente ou inválido no cabeçalho.")]

    apuracoes = dados.get("apuracao")
    if not isinstance(apuracoes, list):
        return None, [_ocorrencia(origem, "campo_ausente", "Lista 'apuracao' ausente ou inválida.")]

    gerado_em, oc_data = _parse_gerado_em(dados.get("geradoEm"), origem)
    if oc_data:
        ocorrencias.append(oc_data)

    arquivo = ArquivoCreditos(
        origem=origem,
        caminho=caminho,
        ni=ni.strip(),
        ni_consumidor=dados.get("niConsumidor"),
        tiquete=dados.get("tiqueteSolicitacao"),
        gerado_em=gerado_em,
        gerado_em_texto=dados.get("geradoEm"),
        qtd_apuracoes=len(apuracoes),
    )
    arquivo.extras.extend(f"raiz.{k}" for k in dados if k not in CAMPOS_RAIZ_DOC)

    for idx, apuracao in enumerate(apuracoes):
        if not isinstance(apuracao, dict):
            ocorrencias.append(_ocorrencia(origem, "estrutura_invalida", f"Item {idx} de 'apuracao' não é um objeto."))
            continue
        arquivo.extras.extend(f"apuracao.{k}" for k in apuracao if k not in CAMPOS_APURACAO_DOC)

        pa = apuracao.get("pa")
        if not isinstance(pa, str) or not pa.strip():
            ocorrencias.append(_ocorrencia(origem, "pa_vazio", f"'pa' vazio ou ausente no bloco {idx}.",
                                           severidade=Severidade.AVISO))
            pa_limpo = None
        else:
            pa_limpo = pa.strip()
            if not re.fullmatch(r"(0[1-9]|1[0-2])/\d{4}", pa_limpo):
                ocorrencias.append(_ocorrencia(origem, "pa_formato", f"'pa' fora do formato mm/aaaa: '{pa_limpo}'.",
                                               severidade=Severidade.AVISO))

        lista = apuracao.get("creditos")
        if not isinstance(lista, list):
            ocorrencias.append(_ocorrencia(origem, "campo_ausente",
                                           f"Lista 'creditos' ausente ou inválida no PA '{pa_limpo or 'N/A'}'."))
            continue

        for bruto in lista:
            if not isinstance(bruto, dict):
                ocorrencias.append(_ocorrencia(origem, "estrutura_invalida", "Registro de 'creditos' não é um objeto."))
                continue

            chave = bruto.get("chave")
            chave_ok, oc_chave = validar_chave(chave, origem)
            if not chave_ok:
                if oc_chave:
                    ocorrencias.append(oc_chave)
                continue
            chave = chave.strip()

            emissao = bruto.get("emissao")
            if not isinstance(emissao, str) or not emissao.strip():
                ocorrencias.append(_ocorrencia(origem, "campo_ausente", "Campo 'emissao' ausente ou inválido.", chave))
                continue
            origem_id = origem_para_identidade(bruto.get("origem"))
            identificador: Identificador = (chave, emissao.strip(), origem_id)
            id_texto = texto_identificador(identificador)

            if origem_id == ORIGEM_DESCONHECIDA:
                ocorrencias.append(_ocorrencia(
                    origem, "origem_invalida",
                    f"Campo 'origem' ausente ou inválido ({bruto.get('origem')!r}); usado '?' na identidade.",
                    id_texto, Severidade.AVISO))

            atualizacao = _parse_atualizacao(bruto.get("atualizacao"))
            if atualizacao is None:
                ocorrencias.append(_ocorrencia(origem, "atualizacao_invalida",
                                               "Campo 'atualizacao' ausente ou inválido; usada a menor prioridade.",
                                               id_texto, Severidade.AVISO))

            valores, valores_brutos, pendencias, extras_cbs = analisar_cbs(bruto.get("cbs"))
            # Código fora das tabelas também é pendência; o programa continua.
            pendencias.extend(motivo for _, motivo in listar_codigos_desconhecidos(bruto))
            extras = [f"credito.{k}" for k in bruto if k not in CAMPOS_CREDITO_DOC] + extras_cbs
            arquivo.extras.extend(extras)

            novo = Credito(
                identificador=identificador,
                bruto=bruto,
                pa=pa_limpo,
                arquivo=arquivo,
                valores=valores,
                valores_brutos=valores_brutos,
                atualizacao=atualizacao or DATA_MINIMA,
                pendencias=pendencias,
                extras=extras,
            )

            anterior = arquivo.creditos.get(identificador)
            if anterior is not None:
                # Mesma identidade no mesmo arquivo: vale a maior atualizacao; empate, o que aparece depois.
                fica_o_novo = novo.atualizacao >= anterior.atualizacao
                texto_anterior = texto_ou_ausente(anterior.bruto.get("atualizacao"))
                texto_novo = texto_ou_ausente(bruto.get("atualizacao"))
                if fica_o_novo:
                    regra = ("empate de atualizacao: vale o que aparece depois"
                             if novo.atualizacao == anterior.atualizacao else "maior atualizacao")
                    mantido = f"mantido o que aparece depois (atualizacao={texto_novo})"
                    descartado = f"descartado o anterior (atualizacao={texto_anterior})"
                else:
                    regra = "maior atualizacao"
                    mantido = f"mantido o que aparece antes (atualizacao={texto_anterior})"
                    descartado = f"descartado o que aparece depois (atualizacao={texto_novo})"
                ocorrencias.append(_ocorrencia(
                    origem, "duplicidade_intra_arquivo",
                    f"Crédito repetido no mesmo arquivo: {mantido}; {descartado}. Regra: {regra}.",
                    id_texto, Severidade.AVISO))
                if not fica_o_novo:
                    continue

            arquivo.creditos[identificador] = novo

    # Pendências só dos créditos que ficaram (o descartado por duplicidade já foi avisado acima).
    for credito in arquivo.creditos.values():
        for motivo in credito.pendencias:
            ocorrencias.append(_ocorrencia(origem, "credito_pendente", motivo,
                                           texto_identificador(credito.identificador)))

    arquivo.extras = list(dict.fromkeys(arquivo.extras))
    return arquivo, ocorrencias


def filtrar_ni(arquivos: list[ArquivoCreditos]) -> tuple[str | None, list[ArquivoCreditos], list[Ocorrencia]]:
    """Mantém só os arquivos do NI base mais frequente; os demais vão para pendências."""
    bases = [b for arq in arquivos if (b := _extrair_ni_base(arq.ni)) is not None]
    if not bases:
        return None, [], [_ocorrencia(arq.origem, "ni_invalido", "NI sem 8 caracteres; arquivo ignorado.")
                          for arq in arquivos]
    referencia = Counter(bases).most_common(1)[0][0]
    validos: list[ArquivoCreditos] = []
    ocorrencias: list[Ocorrencia] = []
    for arq in arquivos:
        if _extrair_ni_base(arq.ni) == referencia:
            validos.append(arq)
        else:
            ocorrencias.append(_ocorrencia(arq.origem, "ni_divergente",
                                           f"NI base '{_extrair_ni_base(arq.ni)}' difere de '{referencia}'; arquivo ignorado."))
    return referencia, validos, ocorrencias


def consolidar(arquivos: list[ArquivoCreditos]) -> BaseCreditos:
    """
    Ordena por geradoEm; na mesma identidade (chave, emissao, origem) vale a maior
    'atualizacao' (empate: arquivo de geradoEm mais novo).
    """
    base = BaseCreditos()
    for arq in sorted(arquivos, key=lambda a: (a.gerado_em, a.caminho.name)):
        for identificador, credito in arq.creditos.items():
            atual = base.creditos.get(identificador)
            if atual is None:
                base.creditos[identificador] = credito
            elif credito.atualizacao >= atual.atualizacao:
                base.creditos[identificador] = credito
                base.substituidos += 1
            else:
                base.mantidos_por_atualizacao += 1
    return base


def _valor_exibicao(credito: Credito, nome: str) -> str:
    valor = credito.valores.get(nome)
    if valor is None:
        return repr(credito.valores_brutos.get(nome))
    return formatar_decimal_br(valor)


def _exibir_credito(credito: Credito) -> None:
    c = credito
    chave, emissao, origem_id = c.identificador
    marca = " [PENDENTE]" if c.pendencias else ""
    v = lambda nome: _valor_exibicao(c, nome)  # noqa: E731
    origem_txt = (
        f"? ({descrever_origem(c.bruto.get('origem'))})"
        if origem_id == ORIGEM_DESCONHECIDA
        else descrever_origem(c.bruto.get("origem"))
    )
    print(f"  [CRÉDITO]{marca} Chave: {exibir_chave(chave)} | Emissão: {emissao} | origem: {origem_txt}")
    print(
        f"       Arquivo={c.arquivo.caminho.name} | "
        f"documento={descrever_documento(c.bruto.get('documento'))} | "
        f"registro={texto_ou_ausente(c.bruto.get('registro'))} | "
        f"atualizacao={texto_ou_ausente(c.bruto.get('atualizacao'))}"
    )
    print(f"       cbs: apurado={v('cbs.apurado')} | excedente={v('cbs.excedente')}")
    print(
        "       apropriacao: "
        f"inapropriavel={v('cbs.apropriacao.inapropriavel')}, suspenso={v('cbs.apropriacao.suspenso')}, "
        f"prescrito={v('cbs.apropriacao.prescrito')}, aApropriar={v('cbs.apropriacao.aApropriar')}, "
        f"apropriado={v('cbs.apropriacao.apropriado')}"
    )
    print(
        "       utilizacao: "
        f"inutilizavel={v('cbs.apropriacao.utilizacao.inutilizavel')}, "
        f"utilizado={v('cbs.apropriacao.utilizacao.utilizado')}, "
        f"restabelecido={v('cbs.apropriacao.utilizacao.restabelecido')}"
    )
    print(
        "       naoUtilizado: "
        f"saldoCredor={v('cbs.apropriacao.utilizacao.naoUtilizado.saldoCredor')}, "
        f"pedidoRessarcimento={v('cbs.apropriacao.utilizacao.naoUtilizado.pedidoRessarcimento')}"
    )

    for motivo in c.pendencias:
        print(f"         * pendência: {motivo}")
    if c.extras:
        print(f"       campos extras encontrados: {', '.join(c.extras)}")


def exibir_relatorio_creditos(
    ni_base: str | None,
    total_encontrados: int,
    arquivos: list[ArquivoCreditos],
    base: BaseCreditos,
    ocorrencias: list[Ocorrencia],
    nis_conhecidos: set[str] | None = None,
) -> None:
    """Imprime o relatório. NI sempre mascarado na tela; chave só com CBS_MASCARAR_CHAVE=1."""
    nis = nis_conhecidos or set()
    separador = "=" * 78
    sub = "-" * 78
    print(separador)
    ni_titulo = mascarar_identificador(ni_base) if ni_base else "NÃO IDENTIFICADO"
    print(f"RELATÓRIO DE CRÉDITOS CBS (SOMENTE API) | NI BASE: {ni_titulo}")
    print(separador)
    print(f"Arquivos encontrados         : {total_encontrados}")
    print(f"Arquivos lidos               : {len(arquivos)}")
    print(f"Créditos na base consolidada : {len(base.creditos)}")
    print(f"Substituídos por versão mais nova (maior atualizacao): {base.substituidos}")
    if base.mantidos_por_atualizacao:
        print(f"Versões ignoradas por atualizacao mais antiga        : {base.mantidos_por_atualizacao}")

    print(f"\n{sub}\nARQUIVOS DA API\n{sub}")
    if not arquivos:
        print("  Nenhum arquivo válido lido.")
    for arq in sorted(arquivos, key=lambda a: (a.gerado_em, a.caminho.name)):
        print(
            f"  {arq.origem}: tiqueteSolicitacao={resumir_tiquete(arq.tiquete)} | "
            f"ni={mascarar_identificador(arq.ni)} | niConsumidor={mascarar_identificador(arq.ni_consumidor)} | "
            f"geradoEm={texto_ou_ausente(arq.gerado_em_texto)} | "
            f"apurações={arq.qtd_apuracoes} | créditos={len(arq.creditos)}"
        )
        if arq.qtd_apuracoes == 0:
            print("       'apuracao' vazia: arquivo válido, 0 créditos (não é erro).")
        if arq.extras:
            print(f"       campos extras encontrados: {', '.join(arq.extras)}")

    if not base.creditos:
        print(f"\n{sub}\nNenhum crédito encontrado (0 créditos). Isso não é erro.\n{sub}")
    else:
        por_pa: dict[Any, list[Credito]] = {}
        for credito in base.creditos.values():
            por_pa.setdefault(credito.pa, []).append(credito)
        for pa in sorted(por_pa, key=chave_ordenacao_pa):
            creditos = sorted(por_pa[pa], key=lambda c: c.identificador)
            print(f"\n{sub}\nPA {pa or 'N/A'}: {len(creditos)} crédito(s)\n{sub}")
            for credito in creditos:
                _exibir_credito(credito)
            somaveis = [c for c in creditos if not c.pendencias]
            fora = len(creditos) - len(somaveis)
            print(f"\n  TOTAL PA {pa or 'N/A'} ({len(somaveis)} crédito(s) somado(s)"
                  + (f"; {fora} pendente(s) fora da soma)" if fora else ")"))
            for nome in NOMES_CBS:
                total = sum((c.valores[nome] for c in somaveis), Decimal("0"))  # type: ignore[misc]
                print(f"       {nome} = {formatar_decimal_br(total)}")

    print(f"\n{sub}\nCADERNO DE OCORRÊNCIAS ({len(ocorrencias)})\n{sub}")
    if not ocorrencias:
        print("  Nenhuma ocorrência registrada.")
    for oc in ocorrencias:
        id_str = f" [{exibir_identificador_ocorrencia(oc.identificador)}]" if oc.identificador else ""
        linha = f"  [{oc.severidade.value.upper()}] {oc.origem} | {oc.tipo}{id_str}: {oc.detalhe}"
        print(mascarar_nis_no_texto(linha, nis))
    print(separador)


def coletar_nis(arquivos: list[ArquivoCreditos]) -> set[str]:
    """NIs lidos (completo, base de 8 caracteres e niConsumidor), para mascarar na tela."""
    nis: set[str] = set()
    for arq in arquivos:
        for valor in (arq.ni, _extrair_ni_base(arq.ni), arq.ni_consumidor):
            if isinstance(valor, str) and valor.strip():
                nis.add(valor.strip())
    return nis


def linhas_csv_creditos(base: BaseCreditos) -> list[dict[str, str]]:
    linhas: list[dict[str, str]] = []
    ordenados = sorted(base.creditos.values(), key=lambda c: (chave_ordenacao_pa(c.pa), c.identificador))
    for c in ordenados:
        arq = c.arquivo
        linha = {
            "arquivo": arq.caminho.name,
            "pa": celula_texto(c.pa),
            "tiqueteSolicitacao": resumir_tiquete(arq.tiquete),
            "ni": celula_identificador(arq.ni),
            "niConsumidor": celula_identificador(arq.ni_consumidor),
            "geradoEm": celula_texto(arq.gerado_em_texto),
            "origem": celula_texto(codigo_para_celula(c.bruto.get("origem"))),
            "origem_nome": nome_origem(c.bruto.get("origem")),
            "documento": celula_texto(codigo_para_celula(c.bruto.get("documento"))),
            "documento_nome": nome_documento(c.bruto.get("documento")),
            "chave": celula_identificador(c.identificador[0]),   # CSV: chave sempre completa
            "emissao": celula_texto(c.identificador[1]),
            "registro": celula_texto(c.bruto.get("registro")),
            "atualizacao": celula_texto(c.bruto.get("atualizacao")),
            "pendencias": celula_texto(" | ".join(c.pendencias)),
            "campos_extras": ", ".join(c.extras),
        }
        for nome in NOMES_CBS:
            linha[nome] = celula_texto(_valor_exibicao(c, nome))
        linhas.append(linha)
    return linhas


@dataclass
class DadosCreditos:
    """Resultado da leitura e consolidação (usado pela tela e pelo converter_tabela.py)."""
    ni_base: str | None
    total_encontrados: int
    lidos: list[ArquivoCreditos]
    validos: list[ArquivoCreditos]
    base: BaseCreditos
    ocorrencias: list[Ocorrencia]


def pasta_creditos(raiz: Path) -> Path:
    return raiz / (os.getenv("CBS_PASTA_SAIDA_CREDITOS", "").strip() or PASTA_CREDITOS_PADRAO)


def carregar_creditos(pasta: Path) -> DadosCreditos:
    """Lê todos os arquivos da pasta, filtra o NI e consolida."""
    ocorrencias: list[Ocorrencia] = []
    caminhos, oc_pasta = listar_arquivos_json_pasta(
        pasta=pasta, prefixo_rotulo="API", origem_sistema="SISTEMA (PASTA CRÉDITOS)",
        severidade_vazio=Severidade.ERRO,
    )
    ocorrencias.extend(oc_pasta)

    lidos: list[ArquivoCreditos] = []
    for rotulo, caminho in caminhos:
        arq, ocs = ler_arquivo_creditos(caminho, f"{rotulo} ({caminho.name})")
        ocorrencias.extend(ocs)
        if arq is not None:
            lidos.append(arq)

    ni_base, validos, oc_ni = filtrar_ni(lidos)
    ocorrencias.extend(oc_ni)
    base = consolidar(validos)
    return DadosCreditos(ni_base, len(caminhos), lidos, validos, base, ocorrencias)


def main() -> None:
    exportar_csv = ler_opcao_csv(sys.argv[1:], "ler_credito.py")
    raiz = localizar_raiz_projeto()
    carregar_env(raiz / ".env")

    d = carregar_creditos(pasta_creditos(raiz))
    exibir_relatorio_creditos(d.ni_base, d.total_encontrados, d.validos, d.base, d.ocorrencias,
                              nis_conhecidos=coletar_nis(d.lidos))

    if exportar_csv:
        destino = escrever_csv(pasta_relatorios(raiz), "creditos_api", COLUNAS_CSV_CREDITOS,
                               linhas_csv_creditos(d.base))
        print(f"[CSV] {len(d.base.creditos)} crédito(s) exportado(s) para: {destino}")


if __name__ == "__main__":
    main()
