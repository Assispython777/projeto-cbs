"""
Exportação CSV para o contador (débitos e créditos).

Formato pensado para abrir direto no Excel em português: UTF-8 com BOM,
separador ";" e vírgula decimal. O arquivo é escrito em um temporário e
renomeado no final, para nunca deixar um CSV pela metade.
"""
import csv
from datetime import datetime
import os
from pathlib import Path
import sys
from typing import Any

PASTA_RELATORIOS_PADRAO = "CODIGO/relatorios"
OPCAO_CSV = "--csv"


def ler_opcao_csv(argumentos: list[str], programa: str) -> bool:
    """Único argumento aceito: --csv. Qualquer outro encerra com mensagem de uso."""
    if not argumentos:
        return False
    if argumentos == [OPCAO_CSV]:
        return True
    print(f"[ERRO DE USO] Argumento não reconhecido: {' '.join(argumentos)}", file=sys.stderr)
    print(f"Uso: python CODIGO/{programa} [{OPCAO_CSV}]", file=sys.stderr)
    sys.exit(2)


def pasta_relatorios(raiz: Path) -> Path:
    valor = os.getenv("CBS_PASTA_RELATORIOS", "").strip()
    return raiz / (valor or PASTA_RELATORIOS_PADRAO)


def celula_texto(valor: Any) -> str:
    """
    Texto seguro para o Excel:
    - valor só com dígitos vai como ="..." para não virar número em notação
      científica nem perder zeros à esquerda;
    - texto que começa com =, + ou @ ganha um apóstrofo, para não ser lido como fórmula.
    """
    if valor is None:
        return ""
    texto = str(valor)
    if texto.isdigit() and len(texto) > 6:
        return f'="{texto}"'
    if texto[:1] in ("=", "+", "@"):
        return "'" + texto
    return texto


def celula_identificador(valor: Any) -> str:
    """
    chave, ni e niConsumidor: sempre ="...", com ou sem letras. Sem isso, um
    identificador como 12E45 viraria número em notação científica no Excel.
    """
    if valor is None or str(valor) == "":
        return ""
    texto = str(valor).replace('"', '""')  # aspas dobradas: o valor nunca sai de dentro do texto
    return f'="{texto}"'


def escrever_csv(
    pasta: Path,
    prefixo: str,
    colunas: list[str],
    linhas: list[dict[str, str]],
) -> Path:
    pasta.mkdir(parents=True, exist_ok=True)
    carimbo = datetime.now().strftime("%Y%m%d_%H%M%S")
    destino = pasta / f"{prefixo}_{carimbo}.csv"
    temporario = destino.with_name(destino.name + ".tmp")
    with temporario.open("w", encoding="utf-8-sig", newline="") as arquivo:
        escritor = csv.DictWriter(
            arquivo, fieldnames=colunas, delimiter=";", extrasaction="ignore", lineterminator="\r\n"
        )
        escritor.writeheader()
        escritor.writerows(linhas)
    temporario.replace(destino)
    return destino
