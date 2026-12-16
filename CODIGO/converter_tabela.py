"""
Converte os JSON da API (débitos e créditos) em planilhas Excel trabalhadas.

Uso: python CODIGO/converter_tabela.py [debitos|creditos|todos]
Sem argumento, mostra um menu numerado.

Os JSON continuam sendo a base: este programa só lê (nenhum arquivo de entrada é
alterado). A leitura, a consolidação e a conciliação são as mesmas do
ler_debito.py e do ler_credito.py (importadas, não copiadas). O Excel é só uma
visão para o contador; o banco (MySQL) guarda apenas os JSON.
"""
from datetime import datetime, timezone
from decimal import Decimal
import os
from pathlib import Path
import sys
import traceback
from typing import Any, Callable

from api_cbs import modo_depuracao
from cbs_tabelas import chave_ordenacao_pa, codigo_para_celula, nome_documento, nome_origem, resumir_tiquete
from ler_credito import (
    COLUNAS_CSV_CREDITOS,
    NOMES_CBS,
    Credito,
    DadosCreditos,
    _parse_atualizacao,
    carregar_creditos,
    pasta_creditos,
)
from ler_debito import (
    CAMPOS_CBS_EXIBICAO,
    COLUNAS_CSV_DEBITOS,
    DadosDebitos,
    Ocorrencia,
    _normalizar_valor_cbs,
    carregar_e_conciliar_debitos,
    carregar_env,
    localizar_raiz_projeto,
    pastas_debitos,
)

try:
    from openpyxl import Workbook
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.worksheet import Worksheet
except ImportError:  # tratado em main(), com mensagem de instalação
    Workbook = None  # type: ignore[assignment,misc]

PASTA_EXCEL_DEBITOS_PADRAO = "CODIGO/excel_debitos"
PASTA_EXCEL_CREDITOS_PADRAO = "CODIGO/excel_creditos"

# Código de formato do Excel. Com o Windows em português, aparece como 1.234,56.
FORMATO_MOEDA = "#,##0.00"
FORMATO_DATA = "dd/mm/yyyy hh:mm:ss"
FORMATO_TEXTO = "@"
FONTE_CABECALHO = Font(bold=True) if Workbook else None
FUNDO_CABECALHO = PatternFill("solid", start_color="D9E1F2") if Workbook else None
LARGURA_MINIMA = 8
LARGURA_MAXIMA = 60

NOTA_PENDENTES = (
    "Nota: créditos pendentes (sem cbs.apurado ou sem saldoCredor, com valor que não é número "
    "ou com código de origem/documento desconhecido) "
    "ficam fora da soma, igual ao ler_credito.py."
)
NOTA_FORMULAS = "Valores calculados por fórmula a partir da aba Dados."

TIPOS_VALIDOS = ("debitos", "creditos", "todos")
OPCOES_MENU: dict[str, str | None] = {"1": "debitos", "2": "creditos", "3": "todos", "0": None}

COLUNAS_CONCILIACAO_FIXAS = ["status", "chave", "emissao", "pa"]
COLUNAS_OCORRENCIAS = ["severidade", "arquivo", "tipo", "identificador", "detalhe"]

STATUS_SEM_ALTERACAO = "sem alteração"
STATUS_DIVERGENTE = "divergente"
STATUS_PENDENTE = "pendente"
STATUS_SOMENTE_API = "somente API"
STATUS_SOMENTE_CONTAB = "somente contabilidade"


# ---------------------------------------------------------------------------
# Escrita segura de células
# ---------------------------------------------------------------------------

def escrever_valor(ws: "Worksheet", linha: int, coluna: int, valor: Any, formato: str | None = None) -> None:
    """
    Grava um DADO (nunca fórmula). Todo texto vai como texto (data_type "s"):
    assim um valor vindo da API que comece com =, +, - ou @ não vira fórmula.
    """
    cel = ws.cell(row=linha, column=coluna)
    if isinstance(valor, str):
        texto = ILLEGAL_CHARACTERS_RE.sub("", valor)
        cel.value = texto
        cel.data_type = "s"
        cel.number_format = FORMATO_TEXTO
        return
    cel.value = valor
    if isinstance(valor, datetime):
        cel.number_format = FORMATO_DATA
    elif formato and isinstance(valor, (int, float, Decimal)) and not isinstance(valor, bool):
        cel.number_format = formato


def escrever_formula(ws: "Worksheet", linha: int, coluna: int, formula: str, formato: str | None = None) -> None:
    """Única função que grava fórmula. Só recebe fórmulas montadas por este programa."""
    cel = ws.cell(row=linha, column=coluna)
    cel.value = formula
    if formato:
        cel.number_format = formato


def estilizar_cabecalho(ws: "Worksheet", linha: int, quantidade: int) -> None:
    for coluna in range(1, quantidade + 1):
        cel = ws.cell(row=linha, column=coluna)
        cel.font = FONTE_CABECALHO
        cel.fill = FUNDO_CABECALHO


def ajustar_larguras(ws: "Worksheet") -> None:
    larguras: dict[int, int] = {}
    for linha in ws.iter_rows():
        for cel in linha:
            if cel.value is None:
                continue
            if isinstance(cel.value, datetime):
                tamanho = 19
            elif isinstance(cel.value, str) and cel.data_type == "f":
                tamanho = 14
            else:
                tamanho = len(str(cel.value)) + 2
            larguras[cel.column] = max(larguras.get(cel.column, 0), tamanho)
    for coluna, tamanho in larguras.items():
        ws.column_dimensions[get_column_letter(coluna)].width = min(max(tamanho, LARGURA_MINIMA), LARGURA_MAXIMA)


def escrever_tabela(
    ws: "Worksheet",
    cabecalho: list[str],
    linhas: list[list[Any]],
    colunas_moeda: set[str],
    linha_cabecalho: int = 1,
) -> None:
    """Cabeçalho em negrito com fundo, linha congelada e autofiltro."""
    for coluna, nome in enumerate(cabecalho, start=1):
        escrever_valor(ws, linha_cabecalho, coluna, nome)
    estilizar_cabecalho(ws, linha_cabecalho, len(cabecalho))
    for deslocamento, valores in enumerate(linhas, start=1):
        for coluna, (nome, valor) in enumerate(zip(cabecalho, valores), start=1):
            formato = FORMATO_MOEDA if nome in colunas_moeda else None
            escrever_valor(ws, linha_cabecalho + deslocamento, coluna, valor, formato)
    ws.freeze_panes = ws.cell(row=linha_cabecalho + 1, column=1)
    ultima_coluna = get_column_letter(len(cabecalho))
    ws.auto_filter.ref = f"A{linha_cabecalho}:{ultima_coluna}{linha_cabecalho + max(len(linhas), 1)}"


# ---------------------------------------------------------------------------
# Conversão de valores (o JSON é lido como está; aqui só muda o tipo da célula)
# ---------------------------------------------------------------------------

def para_data(valor: Any) -> Any:
    """Texto ISO 8601 vira data/hora em UTC (o Excel não guarda fuso). Inválido fica como texto."""
    if valor is None:
        return None
    data = _parse_atualizacao(valor)
    if data is None:
        return str(valor)
    return data.astimezone(timezone.utc).replace(tzinfo=None)


def para_texto(valor: Any) -> str | None:
    """ni, niConsumidor e chave: sempre texto (sem notação científica nem perda de zeros)."""
    if valor is None:
        return None
    return str(valor)


def valor_numerico(bruto: Any) -> Decimal | str:
    """Ausente = 0; número vira Decimal; valor que não é número fica como texto (como veio)."""
    convertido = _normalizar_valor_cbs(bruto)
    return convertido if convertido is not None else repr(bruto)


# ---------------------------------------------------------------------------
# Abas
# ---------------------------------------------------------------------------

def aba_resumo(
    ws: "Worksheet",
    tipo: str,
    ni_base: str | None,
    arquivos_encontrados: int,
    arquivos_lidos: int,
    registros: int,
    pendencias: int,
    ocorrencias: int,
    origens: list[tuple[str, str, Any, str]],
    linhas_extras: list[tuple[str, Any]] = (),  # type: ignore[assignment]
) -> None:
    ws.title = "Resumo"
    itens: list[tuple[str, Any]] = [
        ("Tipo", tipo),
        ("NI base", para_texto(ni_base) or "não identificado"),
        ("Data de geração", datetime.now().replace(microsecond=0)),
        ("Arquivos encontrados", arquivos_encontrados),
        ("Arquivos lidos", arquivos_lidos),
        ("Registros", registros),
        ("Pendências", pendencias),
        ("Ocorrências", ocorrencias),
        *linhas_extras,
        ("Datas e horas", "convertidas para UTC"),
    ]
    for linha, (rotulo, valor) in enumerate(itens, start=1):
        escrever_valor(ws, linha, 1, rotulo)
        ws.cell(row=linha, column=1).font = FONTE_CABECALHO
        escrever_valor(ws, linha, 2, valor)

    inicio = len(itens) + 2
    escrever_valor(ws, inicio, 1, "Arquivos de origem")
    ws.cell(row=inicio, column=1).font = FONTE_CABECALHO
    cabecalho = ["arquivo", "tipo", "tiqueteSolicitacao", "geradoEm"]
    for coluna, nome in enumerate(cabecalho, start=1):
        escrever_valor(ws, inicio + 1, coluna, nome)
    estilizar_cabecalho(ws, inicio + 1, len(cabecalho))
    for deslocamento, (nome, origem, gerado_em, tiquete) in enumerate(origens, start=2):
        escrever_valor(ws, inicio + deslocamento, 1, nome)
        escrever_valor(ws, inicio + deslocamento, 2, origem)
        escrever_valor(ws, inicio + deslocamento, 3, tiquete)
        escrever_valor(ws, inicio + deslocamento, 4, para_data(gerado_em))
    ajustar_larguras(ws)


def aba_totais_por_pa(
    ws: "Worksheet",
    cabecalho_dados: list[str],
    linhas_dados: list[list[Any]],
    campos_valor: list[str],
    notas: list[str],
    coluna_pendencias: str | None = None,
) -> None:
    """
    Uma linha por PA com SUMIFS/COUNTIFS que leem a aba Dados, e o total geral com SUM.
    Com coluna_pendencias, só entram as linhas em que essa coluna está vazia (critério "=").
    """
    ws.title = "Totais por PA"
    for linha, texto in enumerate(notas, start=1):
        escrever_valor(ws, linha, 1, texto)
    linha_cabecalho = len(notas) + 2
    rotulo_qtd = "registros somados" if coluna_pendencias else "registros"
    cabecalho = ["pa", rotulo_qtd, *campos_valor]
    for coluna, nome in enumerate(cabecalho, start=1):
        escrever_valor(ws, linha_cabecalho, coluna, nome)
    estilizar_cabecalho(ws, linha_cabecalho, len(cabecalho))
    ws.freeze_panes = ws.cell(row=linha_cabecalho + 1, column=1)

    if not linhas_dados:
        ajustar_larguras(ws)
        return

    ultima = len(linhas_dados) + 1

    def intervalo(nome_coluna: str) -> str:
        letra = get_column_letter(cabecalho_dados.index(nome_coluna) + 1)
        return f"Dados!${letra}$2:${letra}${ultima}"

    indice_pa = cabecalho_dados.index("pa")
    pas = sorted({linha[indice_pa] for linha in linhas_dados}, key=chave_ordenacao_pa)
    filtro_extra = f',{intervalo(coluna_pendencias)},"="' if coluna_pendencias else ""

    linha = linha_cabecalho
    for pa in pas:
        linha += 1
        if pa is None:
            escrever_valor(ws, linha, 1, "(sem PA)")
            criterio_pa = '"="'
        else:
            escrever_valor(ws, linha, 1, pa)
            criterio_pa = f"$A{linha}"
        escrever_formula(ws, linha, 2, f"=COUNTIFS({intervalo('pa')},{criterio_pa}{filtro_extra})")
        for coluna, campo in enumerate(campos_valor, start=3):
            formula = f"=SUMIFS({intervalo(campo)},{intervalo('pa')},{criterio_pa}{filtro_extra})"
            escrever_formula(ws, linha, coluna, formula, FORMATO_MOEDA)

    linha_total = linha + 1
    escrever_valor(ws, linha_total, 1, "TOTAL GERAL")
    for coluna in range(1, len(cabecalho) + 1):
        ws.cell(row=linha_total, column=coluna).font = FONTE_CABECALHO
    for coluna in range(2, len(cabecalho) + 1):
        letra = get_column_letter(coluna)
        formato = None if coluna == 2 else FORMATO_MOEDA
        escrever_formula(ws, linha_total, coluna, f"=SUM({letra}{linha_cabecalho + 1}:{letra}{linha})", formato)
    ajustar_larguras(ws)


def aba_ocorrencias(ws: "Worksheet", ocorrencias: list[Ocorrencia]) -> None:
    linhas = [
        [oc.severidade.value, oc.origem, oc.tipo, oc.identificador, oc.detalhe]
        for oc in ocorrencias
    ]
    escrever_tabela(ws, COLUNAS_OCORRENCIAS, linhas, set())
    ajustar_larguras(ws)


# ---------------------------------------------------------------------------
# Débitos
# ---------------------------------------------------------------------------

def linhas_dados_debitos(dados: DadosDebitos) -> list[list[Any]]:
    """Mesmas colunas do CSV de débitos, com números e datas tipados. Ordem: PA, emissão."""
    por_origem = {arq.origem: arq for arq in dados.arquivos_api}
    debitos = sorted(
        (dados.base_api or {}).values(),
        key=lambda d: (chave_ordenacao_pa(d.get("pa")), str(d.get("emissao", "")), str(d.get("chave", ""))),
    )
    linhas: list[list[Any]] = []
    for debito in debitos:
        arq = por_origem.get(debito.get("_origem"))
        cbs = debito.get("cbs") if isinstance(debito.get("cbs"), dict) else {}
        valores: dict[str, Any] = {
            "arquivo": arq.caminho.name if arq else str(debito.get("_origem", "")),
            "pa": debito.get("pa"),
            "tiqueteSolicitacao": resumir_tiquete(arq.tiquete) if arq else "ausente",
            "ni": para_texto(arq.ni if arq else None),
            "niConsumidor": para_texto(arq.ni_consumidor if arq else None),
            "geradoEm": para_data(arq.gerado_em_texto if arq else None),
            "origem": codigo_para_celula(debito.get("origem")),
            "origem_nome": nome_origem(debito.get("origem")),
            "documento": codigo_para_celula(debito.get("documento")),
            "documento_nome": nome_documento(debito.get("documento")),
            "chave": para_texto(debito.get("chave")),
            "emissao": para_data(debito.get("emissao")),
            "registro": para_data(debito.get("registro")),
            "atualizacao": para_data(debito.get("atualizacao")),
            "campos_extras": ", ".join(debito.get("_extras") or []) or None,
        }
        for campo in CAMPOS_CBS_EXIBICAO:
            valores[f"cbs.{campo}"] = valor_numerico(cbs.get(campo))
        linhas.append([valores[coluna] for coluna in COLUNAS_CSV_DEBITOS])
    return linhas


def _valor_cbs_nota(nota: dict[str, Any] | None, campo: str) -> Any:
    if nota is None:
        return None
    cbs = nota.get("cbs")
    if not isinstance(cbs, dict):
        return "cbs ausente"
    return valor_numerico(cbs.get(campo))


def linhas_conciliacao(dados: DadosDebitos, notas_contab: dict[tuple[str, str], dict[str, Any]]) -> list[list[Any]]:
    """Uma linha por débito (chave + emissão), com o status já decidido pela conciliação do ler_debito.py."""
    base_api = dados.base_api or {}
    r = dados.resultado
    itens: list[tuple[tuple[str, str], str, dict | None, dict | None, str, str]] = []
    for item in r.sem_alteracao:
        itens.append((item.identificador, STATUS_SEM_ALTERACAO, item.nota_api,
                      notas_contab.get(item.identificador), "", ""))
    for item in r.divergentes:
        divergentes = ", ".join(d.campo for d in item.diferencas)
        itens.append((item.identificador, STATUS_DIVERGENTE, item.nota_api, item.nota_contabilidade,
                      divergentes, ""))
    for item in r.pendentes:
        itens.append((item.identificador, STATUS_PENDENTE, item.nota_api, item.nota_contabilidade,
                      "", " | ".join(item.motivos)))
    for identificador in r.somente_api:
        itens.append((identificador, STATUS_SOMENTE_API, base_api.get(identificador), None, "", ""))
    for identificador in r.somente_contabilidade:
        itens.append((identificador, STATUS_SOMENTE_CONTAB, None, notas_contab.get(identificador), "", ""))

    linhas: list[list[Any]] = []
    for identificador, status, api, contab, divergentes, motivos in sorted(itens, key=lambda i: i[0]):
        pa = (api or contab or {}).get("pa")
        linha: list[Any] = [status, identificador[0], para_data(identificador[1]), pa]
        for campo in CAMPOS_CBS_EXIBICAO:
            linha.append(_valor_cbs_nota(api, campo))
            linha.append(_valor_cbs_nota(contab, campo))
        linha.append(divergentes or None)
        linha.append(motivos or None)
        linhas.append(linha)
    return linhas


def montar_excel_debitos(dados: DadosDebitos, com_conciliacao: bool) -> "Workbook":
    wb = Workbook()
    linhas = linhas_dados_debitos(dados)
    colunas_moeda = {f"cbs.{c}" for c in CAMPOS_CBS_EXIBICAO}

    origens = [(a.caminho.name, "API", a.gerado_em_texto, resumir_tiquete(a.tiquete)) for a in dados.arquivos_api]
    origens += [(a.caminho.name, "Contabilidade", a.gerado_em_texto, "-") for a in dados.arquivos_notas]
    extras = [("Notas da contabilidade (arquivos)", len(dados.arquivos_notas))]
    aba_resumo(
        wb.active, "Débitos", dados.ni_empresa, dados.total_api_esperados, len(dados.arquivos_api),
        len(linhas), len(dados.resultado.pendentes), len(dados.ocorrencias), origens, extras,
    )

    ws_dados = wb.create_sheet("Dados")
    escrever_tabela(ws_dados, COLUNAS_CSV_DEBITOS, linhas, colunas_moeda)
    ajustar_larguras(ws_dados)

    campos = [f"cbs.{c}" for c in CAMPOS_CBS_EXIBICAO]
    aba_totais_por_pa(wb.create_sheet("Totais por PA"), COLUNAS_CSV_DEBITOS, linhas, campos, [NOTA_FORMULAS])

    if com_conciliacao:
        notas_contab = dados.debitos_contabilidade
        cabecalho = list(COLUNAS_CONCILIACAO_FIXAS)
        for campo in CAMPOS_CBS_EXIBICAO:
            cabecalho += [f"api.{campo}", f"contabilidade.{campo}"]
        cabecalho += ["campos_divergentes", "motivos_pendencia"]
        moeda = {c for c in cabecalho if c.startswith(("api.", "contabilidade."))}
        ws_conc = wb.create_sheet("Conciliação")
        escrever_tabela(ws_conc, cabecalho, linhas_conciliacao(dados, notas_contab), moeda)
        ajustar_larguras(ws_conc)

    aba_ocorrencias(wb.create_sheet("Ocorrências"), dados.ocorrencias)
    return wb


# ---------------------------------------------------------------------------
# Créditos
# ---------------------------------------------------------------------------

def linhas_dados_creditos(d: DadosCreditos) -> list[list[Any]]:
    """Mesmas colunas do CSV de créditos, com números e datas tipados. Ordem: PA, emissão."""
    def ordem(c: Credito) -> tuple:
        return (chave_ordenacao_pa(c.pa), c.identificador[1], c.identificador[0], c.identificador[2])

    linhas: list[list[Any]] = []
    for c in sorted(d.base.creditos.values(), key=ordem):
        arq = c.arquivo
        valores: dict[str, Any] = {
            "arquivo": arq.caminho.name,
            "pa": c.pa,
            "tiqueteSolicitacao": resumir_tiquete(arq.tiquete),
            "ni": para_texto(arq.ni),
            "niConsumidor": para_texto(arq.ni_consumidor),
            "geradoEm": para_data(arq.gerado_em_texto),
            "origem": codigo_para_celula(c.bruto.get("origem")),
            "origem_nome": nome_origem(c.bruto.get("origem")),
            "documento": codigo_para_celula(c.bruto.get("documento")),
            "documento_nome": nome_documento(c.bruto.get("documento")),
            "chave": para_texto(c.identificador[0]),
            "emissao": para_data(c.identificador[1]),
            "registro": para_data(c.bruto.get("registro")),
            "atualizacao": para_data(c.bruto.get("atualizacao")),
            "pendencias": " | ".join(c.pendencias) or None,
            "campos_extras": ", ".join(c.extras) or None,
        }
        for nome in NOMES_CBS:
            numero = c.valores.get(nome)
            valores[nome] = numero if numero is not None else repr(c.valores_brutos.get(nome))
        linhas.append([valores[coluna] for coluna in COLUNAS_CSV_CREDITOS])
    return linhas


def montar_excel_creditos(d: DadosCreditos) -> "Workbook":
    wb = Workbook()
    linhas = linhas_dados_creditos(d)
    pendentes = sum(1 for c in d.base.creditos.values() if c.pendencias)
    origens = [(a.caminho.name, "API", a.gerado_em_texto, resumir_tiquete(a.tiquete)) for a in d.validos]
    aba_resumo(wb.active, "Créditos", d.ni_base, d.total_encontrados, len(d.validos),
               len(linhas), pendentes, len(d.ocorrencias), origens)

    ws_dados = wb.create_sheet("Dados")
    escrever_tabela(ws_dados, COLUNAS_CSV_CREDITOS, linhas, set(NOMES_CBS))
    ajustar_larguras(ws_dados)

    aba_totais_por_pa(wb.create_sheet("Totais por PA"), COLUNAS_CSV_CREDITOS, linhas, list(NOMES_CBS),
                      [NOTA_PENDENTES, NOTA_FORMULAS], coluna_pendencias="pendencias")
    aba_ocorrencias(wb.create_sheet("Ocorrências"), d.ocorrencias)
    return wb


# ---------------------------------------------------------------------------
# Gravação e fluxo
# ---------------------------------------------------------------------------

def pasta_excel(raiz: Path, variavel: str, padrao: str) -> Path:
    return raiz / (os.getenv(variavel, "").strip() or padrao)


def salvar_planilha(wb: "Workbook", pasta: Path, prefixo: str) -> Path:
    """Grava num temporário e renomeia no fim: nunca fica um .xlsx pela metade."""
    pasta.mkdir(parents=True, exist_ok=True)
    carimbo = datetime.now().strftime("%Y%m%d_%H%M%S")
    destino = pasta / f"{prefixo}_{carimbo}.xlsx"
    contador = 2
    while destino.exists():
        destino = pasta / f"{prefixo}_{carimbo}_{contador}.xlsx"
        contador += 1
    temporario = destino.with_name(destino.name + ".tmp")
    try:
        wb.save(temporario)
        temporario.replace(destino)
    finally:
        if temporario.exists():
            try:
                temporario.unlink()
            except OSError:
                pass
    return destino


def gravar_com_mensagem(wb: "Workbook", pasta: Path, prefixo: str) -> Path | None:
    try:
        return salvar_planilha(wb, pasta, prefixo)
    except PermissionError as exc:
        print(f"[ERRO] Sem permissão para gravar o Excel em '{pasta}'.", file=sys.stderr)
        print("       Se uma planilha desta pasta estiver aberta no Excel, feche-a e rode de novo.", file=sys.stderr)
        print("       Confira também se a pasta não está como somente leitura.", file=sys.stderr)
        if modo_depuracao():
            traceback.print_exception(exc)
        else:
            print("       (Para ver o detalhe técnico, defina CBS_DEBUG=1.)", file=sys.stderr)
    except OSError as exc:
        print(f"[ERRO] Não foi possível gravar o Excel em '{pasta}': {exc.strerror or exc}.", file=sys.stderr)
        if modo_depuracao():
            traceback.print_exception(exc)
    return None


def converter_debitos(raiz: Path) -> bool:
    pasta_api, pasta_notas = pastas_debitos(raiz)
    dados = carregar_e_conciliar_debitos(pasta_api, pasta_notas)
    if dados.base_api is None:
        print(f"[DÉBITOS] Nenhum arquivo válido da API em '{pasta_api}'. Excel não gerado.", file=sys.stderr)
        return False
    com_conciliacao = bool(dados.arquivos_notas)
    if not com_conciliacao:
        print(f"[AVISO] Nenhuma nota da contabilidade em '{pasta_notas}': "
              "o Excel sai sem a aba Conciliação (não é erro).")
    if not dados.base_api:
        print("[AVISO] Os JSON de débitos não trazem nenhum débito (apuracao vazia). "
              "O Excel sai só com os cabeçalhos.")
    wb = montar_excel_debitos(dados, com_conciliacao)
    destino = gravar_com_mensagem(wb, pasta_excel(raiz, "CBS_PASTA_EXCEL_DEBITOS", PASTA_EXCEL_DEBITOS_PADRAO),
                                  "debitos")
    if destino is None:
        return False
    print(f"[EXCEL] {len(dados.base_api)} débito(s) de {len(dados.arquivos_api)} arquivo(s) -> {destino}")
    return True


def converter_creditos(raiz: Path) -> bool:
    pasta = pasta_creditos(raiz)
    d = carregar_creditos(pasta)
    if not d.validos:
        print(f"[CRÉDITOS] Nenhum arquivo válido da API em '{pasta}'. Excel não gerado.", file=sys.stderr)
        return False
    if not d.base.creditos:
        print("[AVISO] Os JSON de créditos não trazem nenhum crédito (apuracao vazia). "
              "O Excel sai só com os cabeçalhos.")
    wb = montar_excel_creditos(d)
    destino = gravar_com_mensagem(wb, pasta_excel(raiz, "CBS_PASTA_EXCEL_CREDITOS", PASTA_EXCEL_CREDITOS_PADRAO),
                                  "creditos")
    if destino is None:
        return False
    print(f"[EXCEL] {len(d.base.creditos)} crédito(s) de {len(d.validos)} arquivo(s) -> {destino}")
    return True


def escolher_pelo_menu(ler: Callable[[str], str] = input) -> str | None:
    """Repete até receber 1, 2, 3 ou 0. Fim da entrada (Ctrl+Z/Ctrl+D) conta como sair."""
    while True:
        print("\nConverter para tabela (Excel)")
        print("  1 - Débitos")
        print("  2 - Créditos")
        print("  3 - Ambos")
        print("  0 - Sair")
        try:
            opcao = ler("Opção: ").strip()
        except EOFError:
            return None
        if opcao in OPCOES_MENU:
            return OPCOES_MENU[opcao]
        print(f"[!] Opção inválida: '{opcao}'. Digite 1, 2, 3 ou 0.")


def ler_tipo(argumentos: list[str]) -> str | None:
    if not argumentos:
        return escolher_pelo_menu()
    if len(argumentos) == 1 and argumentos[0].strip().lower() in TIPOS_VALIDOS:
        return argumentos[0].strip().lower()
    print(f"[ERRO DE USO] Argumento não reconhecido: {' '.join(argumentos)}", file=sys.stderr)
    print("Uso: python CODIGO/converter_tabela.py [debitos|creditos|todos]", file=sys.stderr)
    sys.exit(2)


def main() -> None:
    tipo = ler_tipo(sys.argv[1:])
    if tipo is None:
        print("Nada gerado.")
        return
    if Workbook is None:
        print("[ERRO] A biblioteca openpyxl não está instalada. Instale com:", file=sys.stderr)
        print("       python -m pip install openpyxl", file=sys.stderr)
        sys.exit(3)

    raiz = localizar_raiz_projeto()
    carregar_env(raiz / ".env")
    ok = True
    if tipo in ("debitos", "todos"):
        ok = converter_debitos(raiz) and ok
    if tipo in ("creditos", "todos"):
        ok = converter_creditos(raiz) and ok
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
