"""
Backup dos JSON da API no MySQL (tabela cbs_json_arquivo, ver CODIGO/sql/cbs_json_backup.sql).

Uso: python CODIGO/backup_mysql.py [--dry-run] [--tipo debitos|creditos|todos]

- Lê os .json de CBS_PASTA_SAIDA (débitos) e CBS_PASTA_SAIDA_CREDITOS (créditos).
- Insere só os arquivos que ainda não estão no banco (pelo SHA-256 dos bytes).
- Guarda apenas os JSON. O Excel nunca vai para o banco.
- --dry-run: só lista o que seria inserido; não conecta ao banco.
- Conexão só pelas variáveis MYSQL_HOST, MYSQL_PORT, MYSQL_DATABASE, MYSQL_USER e
  MYSQL_PASSWORD do .env. A senha nunca é impressa.
- Driver opcional: mysql-connector-python ou PyMySQL. Sem nenhum dos dois, sai com código 3.
"""
import argparse
from dataclasses import dataclass
from datetime import timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import traceback
from typing import Any

from api_cbs import modo_depuracao
from ler_credito import pasta_creditos
from ler_debito import (
    Severidade,
    _extrair_ni_base,
    _parse_gerado_em,
    carregar_env,
    listar_arquivos_json_pasta,
    localizar_raiz_projeto,
    pastas_debitos,
)

TABELA = "cbs_json_arquivo"
TIPOS = ("debitos", "creditos")
VARIAVEIS_MYSQL = ("MYSQL_HOST", "MYSQL_PORT", "MYSQL_DATABASE", "MYSQL_USER", "MYSQL_PASSWORD")
TAMANHO_TIQUETE_COLUNA = 100


@dataclass(frozen=True)
class ArquivoBackup:
    tipo: str
    caminho: Path
    hash_sha256: str
    ni_base: str | None
    tiquete: str | None
    gerado_em: Any          # datetime UTC sem fuso, ou None
    conteudo: str


def preparar_arquivo(tipo: str, caminho: Path) -> tuple[ArquivoBackup | None, str | None]:
    """Lê o arquivo (sem alterar), calcula o hash e extrai os campos de cabeçalho."""
    try:
        dados_bytes = caminho.read_bytes()
        texto = dados_bytes.decode("utf-8-sig")
        dados = json.loads(texto)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"{caminho.name}: não é um JSON UTF-8 válido ({type(exc).__name__}); ignorado."
    if not isinstance(dados, dict):
        return None, f"{caminho.name}: a raiz do JSON não é um objeto; ignorado."

    ni = dados.get("ni")
    tiquete = dados.get("tiqueteSolicitacao")
    gerado_em, problema = _parse_gerado_em(dados.get("geradoEm"), caminho.name)
    return ArquivoBackup(
        tipo=tipo,
        caminho=caminho,
        hash_sha256=hashlib.sha256(dados_bytes).hexdigest(),
        ni_base=_extrair_ni_base(ni) if isinstance(ni, str) else None,
        tiquete=tiquete[:TAMANHO_TIQUETE_COLUNA] if isinstance(tiquete, str) and tiquete.strip() else None,
        gerado_em=None if problema else gerado_em.astimezone(timezone.utc).replace(tzinfo=None),
        conteudo=texto,
    ), None


def listar_candidatos(raiz: Path, tipos: tuple[str, ...]) -> tuple[list[ArquivoBackup], list[str]]:
    """Todos os JSON das pastas pedidas, sem repetir o mesmo conteúdo dentro de um tipo."""
    pastas = {"debitos": pastas_debitos(raiz)[0], "creditos": pasta_creditos(raiz)}
    candidatos: list[ArquivoBackup] = []
    avisos: list[str] = []
    for tipo in tipos:
        caminhos, ocorrencias = listar_arquivos_json_pasta(
            pastas[tipo], tipo.upper(), f"PASTA {tipo.upper()}", Severidade.AVISO
        )
        avisos.extend(f"[{tipo}] {oc.detalhe}" for oc in ocorrencias)
        vistos: set[str] = set()
        for _, caminho in caminhos:
            arquivo, aviso = preparar_arquivo(tipo, caminho)
            if aviso:
                avisos.append(f"[{tipo}] {aviso}")
            if arquivo is None:
                continue
            if arquivo.hash_sha256 in vistos:
                avisos.append(f"[{tipo}] {caminho.name}: mesmo conteúdo de outro arquivo da pasta; ignorado.")
                continue
            vistos.add(arquivo.hash_sha256)
            candidatos.append(arquivo)
    return candidatos, avisos


def importar_driver() -> Any:
    """mysql-connector-python ou PyMySQL. Nenhum dos dois: mensagem e código 3."""
    try:
        import mysql.connector as driver  # type: ignore[import-not-found]
        return driver
    except ImportError:
        pass
    try:
        import pymysql as driver  # type: ignore[import-not-found]
        return driver
    except ImportError:
        pass
    print("[ERRO] Nenhum driver MySQL instalado. Instale um deles:", file=sys.stderr)
    print("       python -m pip install mysql-connector-python", file=sys.stderr)
    print("       (ou) python -m pip install pymysql", file=sys.stderr)
    sys.exit(3)


def ler_config_mysql() -> dict[str, Any]:
    faltando = [nome for nome in VARIAVEIS_MYSQL if not os.getenv(nome, "").strip()]
    if faltando:
        print(f"[ERRO] Variáveis ausentes no .env: {', '.join(faltando)}.", file=sys.stderr)
        sys.exit(1)
    try:
        porta = int(os.getenv("MYSQL_PORT", "").strip())
    except ValueError:
        print("[ERRO] MYSQL_PORT precisa ser um número.", file=sys.stderr)
        sys.exit(1)
    return {
        "host": os.getenv("MYSQL_HOST", "").strip(),
        "port": porta,
        "database": os.getenv("MYSQL_DATABASE", "").strip(),
        "user": os.getenv("MYSQL_USER", "").strip(),
        "password": os.getenv("MYSQL_PASSWORD", ""),
    }


def _sem_senha(texto: str, senha: str) -> str:
    return texto.replace(senha, "****") if senha else texto


def conectar(driver: Any, config: dict[str, Any]) -> Any:
    destino = f"{config['host']}:{config['port']} (banco {config['database']}, usuário {config['user']})"
    try:
        if driver.__name__.startswith("pymysql"):
            return driver.connect(host=config["host"], port=config["port"], user=config["user"],
                                  password=config["password"], database=config["database"], charset="utf8mb4")
        return driver.connect(**config, charset="utf8mb4")
    except Exception as exc:  # cada driver tem sua própria classe de erro
        print(f"[ERRO] Não foi possível conectar ao MySQL em {destino}.", file=sys.stderr)
        print(f"       {type(exc).__name__}: {_sem_senha(str(exc), config['password'])}", file=sys.stderr)
        print("       Confira se o servidor está ligado e se os dados MYSQL_* do .env estão corretos.",
              file=sys.stderr)
        if modo_depuracao():
            traceback.print_exception(exc)
        sys.exit(1)


def inserir_novos(conexao: Any, candidatos: list[ArquivoBackup]) -> tuple[int, int]:
    """Insere só o que ainda não existe (tipo + hash). Devolve (inseridos, já existentes)."""
    cursor = conexao.cursor()
    existentes: set[tuple[str, str]] = set()
    for tipo in sorted({c.tipo for c in candidatos}):
        cursor.execute(f"SELECT hash_sha256 FROM {TABELA} WHERE tipo = %s", (tipo,))
        existentes.update((tipo, linha[0]) for linha in cursor.fetchall())

    inseridos = 0
    for arquivo in candidatos:
        if (arquivo.tipo, arquivo.hash_sha256) in existentes:
            continue
        cursor.execute(
            f"INSERT INTO {TABELA} (tipo, ni_base, tiquete_solicitacao, gerado_em, nome_arquivo, "
            "hash_sha256, conteudo) VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (arquivo.tipo, arquivo.ni_base, arquivo.tiquete, arquivo.gerado_em,
             arquivo.caminho.name, arquivo.hash_sha256, arquivo.conteudo),
        )
        inseridos += 1
        print(f"  [INSERIDO] {arquivo.tipo} | {arquivo.caminho.name} | sha256 {arquivo.hash_sha256[:12]}...")
    conexao.commit()
    cursor.close()
    return inseridos, len(candidatos) - inseridos


def ler_argumentos(argumentos: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python CODIGO/backup_mysql.py",
        description="Copia para o MySQL os JSON da API que ainda não estão no banco.",
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="só lista o que seria inserido; não conecta ao banco")
    parser.add_argument("--tipo", choices=("debitos", "creditos", "todos"), default="todos",
                        help="quais pastas ler (padrão: todos)")
    return parser.parse_args(argumentos)


def main() -> None:
    args = ler_argumentos(sys.argv[1:])
    raiz = localizar_raiz_projeto()
    carregar_env(raiz / ".env")
    tipos = TIPOS if args.tipo == "todos" else (args.tipo,)

    candidatos, avisos = listar_candidatos(raiz, tipos)
    for aviso in avisos:
        print(f"[AVISO] {aviso}")

    if args.dry_run:
        print(f"[DRY-RUN] Nenhuma conexão foi feita. {len(candidatos)} arquivo(s) JSON seriam enviados; "
              "os que já estiverem no banco (mesmo hash) seriam pulados.")
        for arquivo in candidatos:
            print(f"  {arquivo.tipo} | {arquivo.caminho.name} | sha256 {arquivo.hash_sha256[:12]}...")
        return

    if not candidatos:
        print("Nenhum JSON para enviar.")
        return

    driver = importar_driver()
    conexao = conectar(driver, ler_config_mysql())
    try:
        inseridos, existentes = inserir_novos(conexao, candidatos)
    except Exception as exc:
        print(f"[ERRO] Falha ao gravar no MySQL: {type(exc).__name__}: {exc}", file=sys.stderr)
        print(f"       Confira se a tabela {TABELA} foi criada (CODIGO/sql/cbs_json_backup.sql).",
              file=sys.stderr)
        if modo_depuracao():
            traceback.print_exception(exc)
        sys.exit(1)
    finally:
        conexao.close()
    print(f"[MYSQL] {inseridos} arquivo(s) inserido(s); {existentes} já estavam no banco.")


if __name__ == "__main__":
    main()
