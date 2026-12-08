#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Extrai do Oracle (rangel.recife:1521/dborderg) os arquivos que a aba "Comparar Fichas"
do Sistema de Implantação carrega:

  ficha_financeira_consist.csv  <- C_ERGON.TPCR_FICHA_FINANCEIRA (só P/D, da competência)
  ficha_financeira_ergon.csv    <- ERGON.FICHAS_VINCULOS x ERGON.FICHAS_RUBRICAS
  funcionarios.csv              <- ERGON.FUNCIONARIOS
  vinculos.csv                  <- ERGON.VINCULOS
  eventos_de_cargos.csv         <- ERGON.EVENTO_FUNC
  vantagens.csv                 <- ERGON.VANTAGENS
  pensionistas.csv              <- ERGON.PENSIONISTAS
  tipo_evento_.csv              <- ERGON.TIPO_EVENTO_
  hsetor_.csv                   <- HADES.HSETOR_   (setores: órgão/secretaria do servidor, regras da procedure)
  cargos_.csv                   <- ERGON.CARGOS_   (cargo x função: a procedure só usa provimento em cargo e designação em função)

Só faz SELECT — nunca grava nada no banco. Usuário e senha são pedidos aqui no terminal
(a senha não aparece na tela e não é gravada em lugar nenhum).

Requisitos: Python 3.8+ e   pip install oracledb   (modo "thin": não precisa de Oracle Client).
Rode com a VPN ligada (ou na rede do cliente).

Exemplos
  # competência inteira (tudo)
  python extrair_fichas_oracle.py --mesano 2026-11

  # só as duas fichas, de uma folha específica
  python extrair_fichas_oracle.py --mesano 2026-11 --numfolha 1 --somente consist,ergon

  # só o cadastro (não depende de competência)
  python extrair_fichas_oracle.py --mesano 2026-11 --somente cadastro

  # só alguns servidores (NUMFUNC e/ou matrícula; vírgulas ou @arquivo.txt com um valor por linha)
  python extrair_fichas_oracle.py --mesano 2026-11 --numfunc 4318518,4304241 --matricula "23 0000703007"

Depois, na tela Comparar Fichas, carregue cada CSV no slot correspondente e use "Reprocessar".
"""
import argparse
import datetime
import getpass
import os
import re
import sys
import time
from decimal import Decimal

try:
    import oracledb
except ImportError:  # pragma: no cover
    sys.exit("Falta o driver Oracle. Rode:  pip install oracledb")

DSN_PADRAO = "rangel.recife:1521/dborderg"
LOTE_IN = 900  # o Oracle aceita no máximo 1000 itens num IN (...)

# 186ª rodada: gancho de progresso usado pela ponte local (ponte_oracle_local.py). Chamado como
# PROGRESSO(arquivo, rotulo, linhas, terminou); fica None quando o script roda sozinho pela linha de comando.
PROGRESSO = None

# ----------------------------------------------------------------------------- consultas
CONSIST_COLS = [
    "ID", "MES_ANO", "EMP_CODIGO", "COD_ESTAB", "PRONTUARIO_FUNC", "NUMFUNC", "NUMVINC", "VLR_SAL_CONTRATUAL",
    "DT_PAG_CALC", "DTINI", "DTFIM", "DTINI_FERIAS", "DT_PROCESS_CALC", "COD_CALC", "TIPO_PAG", "QT_DEPEN_IR",
    "QT_DEPEN_SAL_FAM", "COD_LOTACAO_1", "COD_LOTACAO_2", "COD_LOTACAO_3", "DT_DIGITACAO", "CD_TIPO_HISTORICO",
    "COD_USUARIO_VREC", "COD_PENSIO_PROCES", "FUNC_ASSOS_PENSIO", "ORIG_GER_REGISTRO", "TIPO_ATU_REG",
    "IND_CALC_RETRO", "CODIGO", "REFERENCIA", "VALOR", "ORIGEM", "NUMPENS", "EMPRESA", "MATRICULA",
]

ERGON_FICHA_SELECT = (
    "fv.FICHA AS FICHA, fv.MES_ANO_FOLHA AS MES_ANO_FOLHA, fv.NUM_FOLHA AS NUM_FOLHA, fv.NUMFUNC AS NUMFUNC, "
    "fv.NUMVINC AS NUMVINC, fv.NUMPENS AS NUMPENS, fv.INFO AS INFO, fv.EMP_CODIGO AS EMP_CODIGO, "
    "fv.SUBEMP_CODIGO AS SUBEMP_CODIGO, fv.EXECUCAO AS EXECUCAO, fv.FINALIDADE_CALCULO AS FINALIDADE_CALCULO, "
    "fv.EMP_COD_ORIGEM AS EMP_COD_ORIGEM, fr.FICHA AS FICHA_1, fr.LINHA AS LINHA, fr.RUBRICA AS RUBRICA, "
    "fr.TIPO_RUBRICA AS TIPO_RUBRICA, fr.MES_ANO_DIREITO AS MES_ANO_DIREITO, fr.DESC_VANT AS DESC_VANT, "
    "fr.VALOR AS VALOR, fr.COMPLEMENTO AS COMPLEMENTO, fr.INFO AS INFO_1, fr.CORRECAO AS CORRECAO, "
    "fr.SUB_CC AS SUB_CC, fr.DESC_VANT_BENEF AS DESC_VANT_BENEF, fr.ITENS_COMP_CALC AS ITENS_COMP_CALC"
)

# arquivo -> (tabela, colunas, coluna que identifica a pessoa (para --numfunc))
CADASTRO = {
    "funcionarios.csv": ("ERGON.FUNCIONARIOS", ["NUMERO", "NOME", "CPF"], "NUMERO"),
    "vinculos.csv": ("ERGON.VINCULOS", [
        "NUMFUNC", "NUMERO", "MATRICULA", "EMP_CODIGO", "REGIMEJUR", "TIPOVINC", "CATEGORIA", "DTNOM", "DTEXERC",
        "DTAPOSENT", "DTVAC", "TIPOAPOS", "NUMVINCANT", "NUMVINCPOS", "FLEX_CAMPO_17"], "NUMFUNC"),
    "eventos_de_cargos.csv": ("ERGON.EVENTO_FUNC", [
        "NUMEV", "NUMFUNC", "NUMVINC", "TIPOEVENTO", "FORMAPROV", "DTINI", "DTFIM", "CARGO", "SETOR", "REFERENCIA",
        "JORNADA", "EMP_CODIGO"], "NUMFUNC"),
    "vantagens.csv": ("ERGON.VANTAGENS", [
        "NUMFUNC", "NUMVINC", "VANTAGEM", "DTINI", "DTFIM", "VALOR", "INFO", "VALOR2", "VALOR3", "OBS"], "NUMFUNC"),
    "pensionistas.csv": ("ERGON.PENSIONISTAS", [
        "NUMFUNC", "NUMVINC", "NUMERO", "NOME", "CPF", "EMP_CODIGO", "FLEX_CAMPO_14"], "NUMFUNC"),
    "tipo_evento_.csv": ("ERGON.TIPO_EVENTO_", ["TIPOEVENTO", "NOME", "NATUREZA", "NATUREZA_PRINCIPAL", "PRIORIDADE_EXERC"], None),
    # 182ª rodada: setores — a procedure acha o ÓRGÃO/secretaria do servidor subindo a árvore (C_ERGON.TPCR_GET_SECRETARIA)
    "hsetor_.csv": ("HADES.HSETOR_", ["SETOR", "EMP_CODIGO", "TIPOSETOR", "PAISETOR", "DATAINI", "DATAFIM", "NOMESETOR"], None),
    "cargos_.csv": ("ERGON.CARGOS_", ["CARGO", "NOME", "CATEGORIA", "SUBCATEGORIA", "CARGO_FUNCAO"], None),
}


# ----------------------------------------------------------------------------- utilitários
def formatar(v):
    """Valor Oracle -> texto do CSV (';' como separador, datas dd/mm/aaaa, decimais com ponto)."""
    if v is None:
        return ""
    if isinstance(v, (datetime.datetime, datetime.date)):
        return v.strftime("%d/%m/%Y")
    if isinstance(v, Decimal):
        return format(v, "f")
    if isinstance(v, (int, float)):
        return repr(v)
    s = str(v)
    # quebras de linha, tabs e ';' quebrariam o CSV (o leitor do sistema separa por ';')
    return re.sub(r"[\r\n\t]+", " ", s).replace(";", ",").strip()


def gravar_varios(conn, caminho, colunas, rotulo, consultas):
    """consultas: lista de (sql, binds). Todas escrevem no mesmo arquivo (para filtros com mais de 900 itens)."""
    t0, n = time.time(), 0
    with open(caminho, "w", encoding="utf-8", newline="") as f:
        f.write(";".join(colunas) + "\r\n")
        for sql, binds in consultas:
            cur = conn.cursor()
            cur.arraysize = 5000
            cur.execute(sql, binds)
            while True:
                lote = cur.fetchmany(5000)
                if not lote:
                    break
                f.write("".join(";".join(formatar(v) for v in linha) + "\r\n" for linha in lote))
                n += len(lote)
                if n % 200000 < 5000:
                    print(f"    {rotulo}: {n:,} linhas…".replace(",", "."), end="\r", flush=True)
                if PROGRESSO:
                    PROGRESSO(os.path.basename(caminho), rotulo, n, False)
            cur.close()
    if PROGRESSO:
        PROGRESSO(os.path.basename(caminho), rotulo, n, True)
    print(f"  ✔ {rotulo}: {n:,} linhas em {time.time() - t0:.0f}s → {caminho}".replace(",", "."))
    return n


def ler_lista(txt):
    if not txt:
        return []
    if txt.startswith("@"):
        with open(txt[1:], encoding="utf-8-sig") as f:
            itens = [l.strip() for l in f]
    else:
        itens = [p.strip() for p in txt.split(",")]
    return [i for i in itens if i]


def blocos(lista, tam=LOTE_IN):
    for i in range(0, len(lista), tam):
        yield lista[i:i + tam]


def marcadores(prefixo, n):
    return ", ".join(f":{prefixo}{i}" for i in range(n))


def binds(prefixo, valores):
    return {f"{prefixo}{i}": v for i, v in enumerate(valores)}


def primeiro_dia(txt):
    m = re.match(r"^\s*(\d{4})-(\d{1,2})\s*$", txt) or None
    if m:
        return datetime.datetime(int(m.group(1)), int(m.group(2)), 1)
    m = re.match(r"^\s*(\d{1,2})/(\d{4})\s*$", txt)
    if m:
        return datetime.datetime(int(m.group(2)), int(m.group(1)), 1)
    sys.exit("Competência inválida. Use --mesano AAAA-MM (ex.: 2026-11) ou MM/AAAA.")


# ----------------------------------------------------------------------------- resolução de pessoas
def resolver_pessoas(conn, numfuncs, matriculas):
    """Devolve (numfuncs, matrículas-13) ampliados: matrícula -> NUMFUNC (vínculos / pensionistas) e NUMFUNC -> matrículas."""
    nf, mats = set(numfuncs), {m[:13] for m in matriculas}
    cur = conn.cursor()
    for bl in blocos(sorted(mats)):
        for tabela, col in (("ERGON.VINCULOS", "MATRICULA"), ("ERGON.PENSIONISTAS", "FLEX_CAMPO_14")):
            cur.execute(f"SELECT NUMFUNC FROM {tabela} WHERE SUBSTR({col}, 1, 13) IN ({marcadores('m', len(bl))})", binds("m", bl))
            nf.update(int(r[0]) for r in cur.fetchall())
    for bl in blocos(sorted(nf)):
        for tabela, col in (("ERGON.VINCULOS", "MATRICULA"), ("ERGON.PENSIONISTAS", "FLEX_CAMPO_14")):
            cur.execute(f"SELECT {col} FROM {tabela} WHERE NUMFUNC IN ({marcadores('n', len(bl))}) AND {col} IS NOT NULL", binds("n", bl))
            mats.update(str(r[0])[:13] for r in cur.fetchall() if r[0])
    cur.close()
    return sorted(nf), sorted(mats)


# ----------------------------------------------------------------------------- extrações
def extrair_consist(conn, saida, d1, nfs, mats, filtrar):
    cols = ", ".join(CONSIST_COLS)
    base = (f"SELECT {cols} FROM C_ERGON.TPCR_FICHA_FINANCEIRA WHERE MES_ANO >= :d1 AND MES_ANO < ADD_MONTHS(:d1, 1) "
            "AND TIPO_PAG IN ('P', 'D')")
    if not filtrar:
        consultas = [(base, {"d1": d1})]
    else:
        consultas = []
        for bl in blocos(nfs):
            consultas.append((base + f" AND NUMFUNC IN ({marcadores('n', len(bl))})", {"d1": d1, **binds("n", bl)}))
        for bl in blocos(mats):  # ficha do Consist sem NUMFUNC (pensionista etc.): liga pela matrícula
            consultas.append((base + f" AND NUMFUNC IS NULL AND SUBSTR(MATRICULA, 1, 13) IN ({marcadores('m', len(bl))})",
                              {"d1": d1, **binds("m", bl)}))
    return gravar_varios(conn, os.path.join(saida, "ficha_financeira_consist.csv"), CONSIST_COLS, "Consist", consultas)


def descobrir_numfolha(conn, d1, numfolha):
    cur = conn.cursor()
    cur.execute("SELECT NUM_FOLHA, COUNT(*) FROM ERGON.FICHAS_VINCULOS WHERE MES_ANO_FOLHA = :d1 GROUP BY NUM_FOLHA ORDER BY 1", {"d1": d1})
    existentes = [(int(a), int(b)) for a, b in cur.fetchall()]
    cur.close()
    if not existentes:
        sys.exit(f"Nenhuma ficha do Ergon com MES_ANO_FOLHA = {d1:%m/%Y}.")
    if numfolha is not None:
        return numfolha
    if len(existentes) == 1:
        print(f"  NUM_FOLHA = {existentes[0][0]} (única da competência)")
        return existentes[0][0]
    print("A competência tem mais de uma folha — informe --numfolha:")
    for nf, q in existentes:
        print(f"   NUM_FOLHA {nf}: {q:,} fichas".replace(",", "."))
    sys.exit(2)


def extrair_ergon(conn, saida, d1, numfolha, nfs, filtrar):
    nf = descobrir_numfolha(conn, d1, numfolha)
    base = (f"SELECT {ERGON_FICHA_SELECT} FROM ERGON.FICHAS_VINCULOS fv, ERGON.FICHAS_RUBRICAS fr "
            "WHERE fv.FICHA = fr.FICHA AND fv.MES_ANO_FOLHA = :d1 AND fv.NUM_FOLHA = :nf")
    if not filtrar:
        consultas = [(base, {"d1": d1, "nf": nf})]
    else:
        consultas = [(base + f" AND fv.NUMFUNC IN ({marcadores('n', len(bl))})", {"d1": d1, "nf": nf, **binds("n", bl)})
                     for bl in blocos(nfs)]
    cols = [c.split(" AS ")[1].strip() for c in ERGON_FICHA_SELECT.split(", ") if " AS " in c]
    return gravar_varios(conn, os.path.join(saida, "ficha_financeira_ergon.csv"), cols, f"Ergon (folha {nf})", consultas)


def extrair_cadastro(conn, saida, nfs, filtrar):
    for arquivo, (tabela, colunas, col_pessoa) in CADASTRO.items():
        sel = f"SELECT {', '.join(colunas)} FROM {tabela}"
        if filtrar and col_pessoa:
            consultas = [(sel + f" WHERE {col_pessoa} IN ({marcadores('n', len(bl))})", binds("n", bl)) for bl in blocos(nfs)]
        else:
            consultas = [(sel, {})]
        gravar_varios(conn, os.path.join(saida, arquivo), colunas, tabela.split(".")[1].lower(), consultas)


# ----------------------------------------------------------------------------- principal
def main():
    ap = argparse.ArgumentParser(description="Extrai do Oracle os arquivos da aba Comparar Fichas (somente leitura).")
    ap.add_argument("--mesano", required=True, help="competência, AAAA-MM (ex.: 2026-11) ou MM/AAAA")
    ap.add_argument("--numfolha", type=int, help="NUM_FOLHA da ficha do Ergon (se omitido e só houver uma folha na competência, usa ela)")
    ap.add_argument("--somente", default="consist,ergon,cadastro", help="o que extrair: consist, ergon, cadastro (padrão: tudo)")
    ap.add_argument("--numfunc", default="", help="filtra servidores por NUMFUNC (vírgulas ou @arquivo.txt)")
    ap.add_argument("--matricula", default="", help='filtra por matrícula do Consist (ex.: "23 0000703007"; vírgulas ou @arquivo.txt)')
    ap.add_argument("--saida", help="pasta de saída (padrão: saida_comparar_fichas/AAAA-MM)")
    ap.add_argument("--dsn", default=DSN_PADRAO, help=f"host:porta/serviço (padrão {DSN_PADRAO})")
    ap.add_argument("--usuario", help="usuário Oracle (senão pergunta)")
    a = ap.parse_args()

    d1 = primeiro_dia(a.mesano)
    partes = {p.strip() for p in a.somente.split(",") if p.strip()}
    invalidas = partes - {"consist", "ergon", "cadastro"}
    if invalidas:
        sys.exit(f"--somente aceita consist, ergon, cadastro (recebi: {', '.join(sorted(invalidas))})")
    saida = a.saida or os.path.join("saida_comparar_fichas", f"{d1:%Y-%m}")
    os.makedirs(saida, exist_ok=True)

    numfuncs = []
    for v in ler_lista(a.numfunc):
        if not v.isdigit():
            sys.exit(f"NUMFUNC inválido: {v!r}")
        numfuncs.append(int(v))
    matriculas = ler_lista(a.matricula)
    filtrar = bool(numfuncs or matriculas)

    usuario = a.usuario or input("Usuário Oracle: ").strip()
    senha = getpass.getpass("Senha Oracle (não aparece na tela): ")
    oracledb.defaults.fetch_decimals = True      # NUMBER -> Decimal (sem notação científica)
    print(f"Conectando em {a.dsn} …")
    try:
        conn = oracledb.connect(user=usuario, password=senha, dsn=a.dsn)
    except oracledb.Error as e:
        sys.exit(f"Não consegui conectar: {e}\nConfira se a VPN está ligada e o usuário/senha.")
    print(f"Conectado. Competência {d1:%m/%Y} — saída em: {os.path.abspath(saida)}")

    try:
        nfs, mats = (numfuncs, [m[:13] for m in matriculas])
        if filtrar:
            nfs, mats = resolver_pessoas(conn, numfuncs, matriculas)
            print(f"  Filtro: {len(nfs)} NUMFUNC e {len(mats)} matrícula(s) envolvidos")
            if not nfs and not mats:
                sys.exit("Nenhum servidor encontrado para os filtros informados.")
        if "consist" in partes:
            extrair_consist(conn, saida, d1, nfs, mats, filtrar)
        if "ergon" in partes:
            extrair_ergon(conn, saida, d1, a.numfolha, nfs, filtrar)
        if "cadastro" in partes:
            extrair_cadastro(conn, saida, nfs, filtrar)
    finally:
        conn.close()
    print("\nPronto. Na aba Comparar Fichas carregue cada arquivo no slot correspondente e use ↻ Reprocessar.")


if __name__ == "__main__":
    main()
