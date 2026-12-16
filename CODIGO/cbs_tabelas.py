"""
Tabelas de códigos e formatação compartilhadas por ler_debito.py e ler_credito.py.

Os nomes vêm da documentação da API de apuração da CBS (versão de 11/12/2026). Débitos e
créditos usam os mesmos códigos de origem. Código fora das tabelas aparece como DESCONHECIDO.
"""
from collections.abc import Iterable
from decimal import Decimal
import os
import re
from typing import Any


# Origem do débito/crédito (campo "origem").
ORIGENS: dict[int, str] = {
    0: "NORMAL",
    20: "DEVOLUCAO_POR_PCONT",
    21: "DEVOLUCAO_POR_RAD",
    22: "DEVOLUCAO_POR_CREDITO",
    23: "DEVOLUCAO_POR_RECUSA_TOTAL_POR_PCONT",
    24: "DEVOLUCAO_POR_RECUSA_TOTAL_POR_RAD",
    25: "DEVOLUCAO_POR_RECUSA_TOTAL_POR_CREDITO",
    26: "DEVOLUCAO_POR_APROPRIADO_NA_CRIACAO",
    27: "DEVOLUCAO_POR_RECUSA_TOTAL_POR_APROPRIADO_NA_CRIACAO",
    28: "DEVOLUCAO_POR_CREDITO_PIS_COFINS",
    29: "DEVOLUCAO_POR_RECUSA_TOTAL_POR_CREDITO_PIS_COFINS",
    30: "CANCELAMENTO_CREDITO",
    31: "CANCELAMENTO_RAD",
    32: "CANCELAMENTO_PCONT",
    33: "CANCELAMENTO_POR_APROPRIADO_NA_CRIACAO",
    34: "CANCELAMENTO_POR_CREDITO_PIS_COFINS",
    50: "PERECIMENTO_TRANSPORTE_FOB",
    51: "PERECIMENTO_TRANSPORTE_CIF",
    52: "DEVOLUCAO_PERECIMENTO_TRANSPORTE_CIF_POR_PCONT",
    53: "DEVOLUCAO_PERECIMENTO_TRANSPORTE_CIF_POR_RAD",
    54: "DEVOLUCAO_PERECIMENTO_TRANSPORTE_CIF_POR_CREDITO",
    55: "DEVOLUCAO_PERECIMENTO_TRANSPORTE_CIF_POR_APROPRIADO_NA_CRIACAO",
    56: "DEVOLUCAO_PERECIMENTO_TRANSPORTE_CIF_POR_CREDITO_PIS_COFINS",
}

# Modelo do documento fiscal (campo "documento").
DOCUMENTOS: dict[int, str] = {
    55: "NF-e",
    57: "CT-e",
    62: "NFCOM",
    63: "BP-e",
    64: "GTV-e",  # não consta na lista oficial de 11/12/2026; mantido
    65: "NFC-e",
    66: "NF3-e",
    67: "CT-e OS",
    83: "BP-e TA",
    91: "NFS-e",
    92: "NFS-e Via",
    93: "BP-e TM",
    94: "DERE",  # não consta na lista oficial de 11/12/2026; mantido
    97: "CT-e Simplificado",
    98: "PUC",
}

TAMANHO_TIQUETE_EXIBIDO = 8


def codigo_inteiro(valor: Any) -> int | None:
    """Aceita 55, 55.0 ou "55"; recusa bool, texto não numérico e decimais quebrados."""
    if isinstance(valor, bool):
        return None
    if isinstance(valor, int):
        return valor
    if isinstance(valor, (float, Decimal)):
        return int(valor) if valor == int(valor) else None
    if isinstance(valor, str) and valor.strip().isdigit():
        return int(valor.strip())
    return None


def codigo_desconhecido(valor: Any, tabela: dict[int, str]) -> bool:
    """True quando o código veio preenchido, mas não está na tabela. Ausente (None) não conta."""
    return valor is not None and codigo_inteiro(valor) not in tabela


def nome_codigo(valor: Any, tabela: dict[int, str]) -> str:
    """Só o nome do código (91 -> "NFS-e"); fora da tabela: "DESCONHECIDO (codigo X)"."""
    if valor is None:
        return "ausente"
    codigo = codigo_inteiro(valor)
    if codigo_desconhecido(valor, tabela):
        return f"DESCONHECIDO (codigo {valor if codigo is None else codigo})"
    return tabela[codigo]


def nome_origem(valor: Any) -> str:
    return nome_codigo(valor, ORIGENS)


def nome_documento(valor: Any) -> str:
    return nome_codigo(valor, DOCUMENTOS)


def codigo_para_celula(valor: Any) -> int | str | None:
    """Só o código, para a coluna ao lado do nome: inteiro quando possível; senão, o texto que veio."""
    if valor is None:
        return None
    codigo = codigo_inteiro(valor)
    return str(valor) if codigo is None else codigo


def listar_codigos_desconhecidos(registro: dict[str, Any]) -> list[tuple[str, str]]:
    """Pares (tipo, motivo) para cada 'documento' ou 'origem' do registro que não está nas tabelas."""
    achados: list[tuple[str, str]] = []
    if codigo_desconhecido(registro.get("documento"), DOCUMENTOS):
        achados.append(("documento_desconhecido", f"Campo 'documento': {nome_documento(registro['documento'])}."))
    if codigo_desconhecido(registro.get("origem"), ORIGENS):
        achados.append(("origem_desconhecida", f"Campo 'origem': {nome_origem(registro['origem'])}."))
    return achados


def descrever_codigo(valor: Any, tabela: dict[int, str]) -> str:
    """Formata como "código - nome"; fora da tabela: "DESCONHECIDO (codigo X)"."""
    if valor is None or codigo_desconhecido(valor, tabela):
        return nome_codigo(valor, tabela)
    return f"{codigo_inteiro(valor)} - {nome_codigo(valor, tabela)}"


def descrever_origem(valor: Any) -> str:
    return descrever_codigo(valor, ORIGENS)


def descrever_documento(valor: Any) -> str:
    return descrever_codigo(valor, DOCUMENTOS)


def formatar_decimal_br(valor: Decimal) -> str:
    """Decimal com vírgula: 2 casas quando o valor cabe nelas (250 -> 250,00; 2.5 -> 2,50)."""
    if valor == valor.quantize(Decimal("0.01")):
        texto = f"{valor:.2f}"
    else:
        texto = format(valor, "f")
    return texto.replace(".", ",")


def resumir_tiquete(valor: Any) -> str:
    """Mostra só os 8 primeiros caracteres do tíquete."""
    if not isinstance(valor, str) or not valor.strip():
        return "ausente"
    texto = valor.strip()
    return texto[:TAMANHO_TIQUETE_EXIBIDO]


def texto_ou_ausente(valor: Any) -> str:
    if valor is None:
        return "ausente"
    if isinstance(valor, str):
        return valor.strip() or "vazio"
    return str(valor)


def limpar_ni(valor: str) -> str:
    """
    Deixa só letras (A-Z) e números do NI, em maiúsculas: "12.abc.345/0001-90" -> "12ABC345000190".
    O CNPJ pode ter letras, por isso nunca filtrar só os dígitos.
    """
    return "".join(ch for ch in valor if ch.isascii() and ch.isalnum()).upper()


def _mascarar_meio(texto: str, inicio: int, fim: int) -> str:
    return texto[:inicio] + "*" * (len(texto) - inicio - fim) + texto[len(texto) - fim:]


def mascarar_identificador(valor: Any) -> str:
    """
    Máscara de NI para a TELA: 2 primeiros e 2 últimos caracteres visíveis
    (12345678 -> 12****78). Nunca usar em cálculo, comparação ou CSV.
    """
    if valor is None:
        return "ausente"
    texto = str(valor).strip()
    if not texto:
        return "ausente"
    if len(texto) < 5:
        return "****"
    return _mascarar_meio(texto, 2, 2)


def mascarar_chave_ativo() -> bool:
    """CBS_MASCARAR_CHAVE=1 liga a máscara da chave na tela (padrão: desligada)."""
    return os.getenv("CBS_MASCARAR_CHAVE", "").strip() == "1"


def exibir_chave(chave: Any) -> str:
    """Chave para a TELA: completa por padrão; com CBS_MASCARAR_CHAVE=1, 6 primeiros e 4 últimos."""
    if chave is None:
        return "ausente"
    texto = str(chave)
    if not mascarar_chave_ativo():
        return texto
    if len(texto) <= 10:
        return "****"
    return _mascarar_meio(texto, 6, 4)


def exibir_identificador_ocorrencia(identificador: str) -> str:
    """Identificador "chave|emissao[|origem]" para a tela: mascara só a parte da chave, se ligado."""
    chave, separador, resto = identificador.partition("|")
    return exibir_chave(chave) + separador + resto


def mascarar_nis_no_texto(texto: str, nis: Iterable[str]) -> str:
    """
    Troca, num texto que vai para a tela, cada NI conhecido pela versão mascarada.
    Só troca o NI isolado: dentro de uma sequência maior de letras e números (por
    exemplo, dentro da chave da nota) não mexe.
    """
    for ni in sorted({n for n in nis if n and len(n) >= 5}, key=len, reverse=True):
        padrao = rf"(?<![0-9A-Za-z]){re.escape(ni)}(?![0-9A-Za-z])"
        texto = re.sub(padrao, mascarar_identificador(ni), texto)
    return texto


def chave_ordenacao_pa(pa: Any) -> tuple[int, int, str]:
    """Ordena "mm/aaaa" por ano e mês; formato inesperado vai para o fim."""
    if isinstance(pa, str):
        partes = pa.strip().split("/")
        if len(partes) == 2 and partes[0].isdigit() and partes[1].isdigit():
            return int(partes[1]), int(partes[0]), pa
    return 9999, 99, str(pa)
