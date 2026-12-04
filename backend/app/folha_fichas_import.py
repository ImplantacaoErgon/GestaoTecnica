"""
180ª rodada — importação da aba "Comparar Fichas" (menu Folha de Pagamento).

Três entradas, todas pequenas o bastante pra caber numa requisição comum:

  1. de-para de verbas do Consist -> rubricas do Ergon (CSV, ~1,7 mil linhas);
  2. fontes da folha (zip com os .cpp gerados pelo Folha12, ou só o
     "...-Formulas-0.cpp") — daqui sai a regra de cálculo de cada rubrica;
  3. os lotes das fichas financeiras (Consist e Ergon), que chegam do
     NAVEGADOR já filtrados/compactados em TSV — o arquivo cru do Consist tem
     225 MB e 1,85 milhão de linhas (80% são linhas de base de cálculo sem
     de-para), grande demais pra passar inteiro por um servidor de 512 MB.
     O navegador lê o CSV em pedaços, descarta o que não interessa e manda só
     proventos/descontos em lotes de ~40 mil linhas (gzip) — ver o JS da aba.

Nada aqui decide a comparação em si — isso é de folha_fichas.py.
"""
import csv
import gzip
import io
import re
import zipfile

from . import db


class FolhaFichasImportError(Exception):
    pass


def _s(v):
    return (v or "").strip()


def _cod5(v):
    """'54' / '00054' / ' 54 ' -> '00054'. Vazio continua vazio."""
    v = _s(v)
    if not v:
        return ""
    return v.zfill(5) if v.isdigit() else v


def _decodificar(conteudo_bytes):
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return conteudo_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return conteudo_bytes.decode("latin-1", errors="replace")


# ============================================================== de-para

def parse_depara(conteudo_bytes):
    """Lê o CSV do de-para (35 colunas, ';'). O texto livre da coluna OBS às
    vezes tem ';' dentro sem aspas (visto em produção: linhas com 37 campos),
    então não dá pra confiar na contagem de colunas: as 13 primeiras e as 21
    últimas são posicionais e o que sobrar no meio é OBS."""
    texto = _decodificar(conteudo_bytes)
    leitor = csv.reader(io.StringIO(texto, newline=""), delimiter=";")
    try:
        cab = [c.strip().upper() for c in next(leitor)]
    except StopIteration:
        raise FolhaFichasImportError("O arquivo do de-para está vazio.")
    obrig = ["EMPRESA_VERBA", "RUBRICA_ERGON"]
    faltando = [c for c in obrig if c not in cab]
    if faltando:
        raise FolhaFichasImportError(
            "Este arquivo não parece o de-para de verbas (faltam as colunas "
            + ", ".join(faltando) + "). Esperado: o CSV exportado de CERG_DE_PARA_ERGON."
        )
    ncol = len(cab)
    i_obs = cab.index("OBS") if "OBS" in cab else None
    # colunas à direita de OBS (posicionais a partir do fim quando a linha tem campos a mais)
    cauda = (ncol - 1 - i_obs) if i_obs is not None else 0
    idx = {c: i for i, c in enumerate(cab)}
    linhas, ignoradas = [], 0
    for campos in leitor:
        if not campos or not any(x.strip() for x in campos):
            continue
        if len(campos) > ncol and i_obs is not None:
            campos = campos[:i_obs] + [";".join(campos[i_obs:len(campos) - cauda])] + campos[len(campos) - cauda:]
        if len(campos) < ncol:
            campos = campos + [""] * (ncol - len(campos))

        def g(nome):
            i = idx.get(nome)
            return _s(campos[i]) if i is not None and i < len(campos) else ""

        ev = g("EMPRESA_VERBA")
        rub = _cod5(g("RUBRICA_ERGON"))
        if not ev or not rub:
            ignoradas += 1
            continue
        # normaliza "7 54" / "07 00054" -> "07 00054"
        partes = ev.split()
        if len(partes) == 2:
            ev = partes[0].zfill(2) + " " + partes[1].zfill(5)
        linhas.append({
            "empresa_verba": ev,
            "empresa_origem": g("EMPRESA_ORIGEM").zfill(2) if g("EMPRESA_ORIGEM").isdigit() else g("EMPRESA_ORIGEM"),
            "verba_origem": _cod5(g("VERBA_ORIGEM")),
            "rubrica_ergon": rub,
            "nome_verba": g("NOMEEXTENSO") or g("NOMEABREV"),
            "fato_origem": g("FATO_ORIGEM"),
            "atributo": g("VANT_VALOR") or g("VANT_INFO") or g("VANT_INFORMATIVA") or g("VANT_PENS"),
            "grupo": g("GRUPO"),
            "obs": g("OBS"),
            "condicional": bool(g("REGIMEJUR") or g("TIPOVINC") or g("CATEGORIA")),
        })
    if not linhas:
        raise FolhaFichasImportError("Nenhuma linha válida (EMPRESA_VERBA + RUBRICA_ERGON) no de-para.")
    return linhas, ignoradas


def _esc(v):
    if v is None or v == "":
        return "\\N"
    return str(v).replace("\\", "\\\\").replace("\t", " ").replace("\r", " ").replace("\n", " ")


def importar_depara(projeto_id, conteudo_bytes, nome_arquivo=None):
    linhas, ignoradas = parse_depara(conteudo_bytes)
    vistos, unicas = set(), []
    for l in linhas:  # o mesmo par verba->rubrica pode repetir (regras condicionais); guarda uma vez por par+condicional
        k = (l["empresa_verba"], l["rubrica_ergon"], l["condicional"], l["nome_verba"], l["fato_origem"], l["atributo"])
        if k in vistos:
            continue
        vistos.add(k)
        unicas.append(l)
    cols = "projeto_id, empresa_verba, empresa_origem, verba_origem, rubrica_ergon, nome_verba, fato_origem, atributo, grupo, obs, condicional"
    prefixo = (
        "BEGIN;\n"
        f"DELETE FROM ff_depara WHERE projeto_id = {db.q(projeto_id)};\n"
        f"COPY ff_depara ({cols}) FROM STDIN WITH (FORMAT text);\n"
    )
    corpo = (
        "\t".join([projeto_id, _esc(l["empresa_verba"]), _esc(l["empresa_origem"]), _esc(l["verba_origem"]),
                   _esc(l["rubrica_ergon"]), _esc(l["nome_verba"]), _esc(l["fato_origem"]), _esc(l["atributo"]), _esc(l["grupo"]),
                   _esc(l["obs"]), "t" if l["condicional"] else "f"]) + "\n"
        for l in unicas
    )
    db.execute_stream(prefixo, corpo, "\\.\nCOMMIT;\n", timeout=300)
    verbas = {}
    for l in unicas:
        verbas.setdefault(l["empresa_verba"], set()).add(l["rubrica_ergon"])
    return {
        "linhas": len(unicas),
        "verbas": len(verbas),
        "verbas_em_varias_rubricas": sum(1 for v in verbas.values() if len(v) > 1),
        "rubricas": len({l["rubrica_ergon"] for l in unicas}),
        "ignoradas": ignoradas,
    }


# ====================================================== fontes da folha

_RE_FORMULA = re.compile(r"(?m)^void ((PER|TOT|LIQ)_(\d{5}))\s*\(long ixrubr, long ixper\)\s*$")
_RE_NOME = re.compile(r"//\s*(\d{5})\s*-\s*([^\r\n]+)")
_RE_NOME2 = re.compile(r"//=+\s*\n//==\s*(\d{5})\s+(.+?)\s{2,}\d{2}[A-Z]+")
_RE_VIG = re.compile(r"PF\.AnoMesDir\s*>=\s*(\d+)\)\s*&&\s*\(PF\.AnoMesDir\s*<=\s*(\d+)")
_RE_MANUT = re.compile(r"Ultima manuten\S*:\s*([^=\r\n]+?)\s*=====")
_RE_ATRIB = re.compile(r'temAtributo\s*\(\s*"([^"]+)"')
_RE_REF = re.compile(r"\bV(\d{5})\s*\(")
_RE_IF = re.compile(r"^\s*(?:else\s+)?if\s*\((.*)$")
_MARCA_FIM_CABECALHO = re.compile(r"(?m)^/\*\s*=====\s*-{10,}\s*=====\s*\*/\s*$")


def _limpa_cond(s):
    s = s.strip()
    # descarta o ")" que fecha o if e o "{" final se estiverem na mesma linha
    s = re.sub(r"\)\s*\{?\s*$", "", s)
    return re.sub(r"\s+", " ", s)[:160]


def parse_fontes(conteudo_bytes, nome_arquivo=""):
    """Aceita o .zip dos fontes (Fo12-...-Formulas-0.cpp dentro) ou o próprio
    .cpp de fórmulas. Devolve uma lista de dicts, uma por rubrica. Cada rubrica
    pode ter até três fórmulas no Folha12: PER_nnnnn (cálculo do período),
    TOT_nnnnn (total) e LIQ_nnnnn (líquido, ex.: IR) — o código de todas fica
    junto em `codigo_fonte`, separado por um cabeçalho."""
    textos = []
    if conteudo_bytes[:2] == b"PK":
        try:
            zf = zipfile.ZipFile(io.BytesIO(conteudo_bytes))
        except zipfile.BadZipFile:
            raise FolhaFichasImportError("O arquivo .zip dos fontes está corrompido.")
        for info in zf.infolist():
            if info.filename.lower().endswith(".cpp") and "formulas" in info.filename.lower():
                textos.append(_decodificar(zf.read(info)))
        if not textos:
            raise FolhaFichasImportError("Não encontrei nenhum arquivo '...Formulas...cpp' dentro do zip dos fontes.")
    else:
        textos.append(_decodificar(conteudo_bytes))

    por_rubrica = {}
    for texto in textos:
        marcas = list(_RE_FORMULA.finditer(texto))
        for i, m in enumerate(marcas):
            fim = marcas[i + 1].start() if i + 1 < len(marcas) else len(texto)
            bloco = texto[m.end():fim]
            nome_fn, tipo_fn, rub = m.group(1), m.group(2), m.group(3)
            corpo = bloco
            cab = _MARCA_FIM_CABECALHO.search(bloco)
            if cab:  # o 1º marcador "=====---=====" fecha o cabeçalho gerado; o código real vem depois dele
                corpo = bloco[cab.end():]
                cab2 = _MARCA_FIM_CABECALHO.search(corpo)
                # (o gerador repete o marcador logo em seguida; o 2º também é boilerplate)
                if cab2 and cab2.start() < 40:
                    corpo = corpo[cab2.end():]
            corpo = _MARCA_FIM_CABECALHO.split(corpo)[0]  # descarta o marcador que abre a próxima fórmula
            corpo = re.sub(r"(?s)\s*\}\s*\}\s*$", "", corpo.rstrip())  # os 2 '}' do invólucro gerado
            corpo = corpo.strip("\r\n")
            nome = None
            mn = _RE_NOME.search(bloco)
            if mn and mn.group(1) == rub:
                nome = mn.group(2).strip()
            else:
                mn = _RE_NOME2.search(bloco)
                if mn and mn.group(1) == rub:
                    nome = mn.group(2).strip()
            mv = _RE_VIG.search(bloco)
            vig_ini, vig_fim = (int(mv.group(1)), int(mv.group(2))) if mv else (None, None)
            mm = _RE_MANUT.search(bloco)
            atrib = set(_RE_ATRIB.findall(corpo))
            refs = {r for r in _RE_REF.findall(corpo) if r != rub}
            condicoes, vistos = [], set()
            comentarios = []
            for ln in corpo.splitlines():
                mi = _RE_IF.match(ln)
                if mi:
                    c = _limpa_cond(mi.group(1))
                    if "getSegFinalidade" in c:  # ruído: toda fórmula começa com essa checagem (só roda na finalidade "Normal")
                        continue
                    if c and c not in vistos and len(condicoes) < 25:
                        vistos.add(c)
                        condicoes.append(c)
                    continue
                t = ln.strip()
                if t.startswith("//") and not t.startswith("//  ") and len(t) > 4:
                    txt = t.lstrip("/").strip(" =")
                    if txt and not re.match(r"^\d{5}\s*-", txt) and "gravaDbg" not in txt and len(comentarios) < 25:
                        comentarios.append(txt[:200])
            reg = por_rubrica.setdefault(rub, {
                "rubrica": rub, "nome": None, "atributos": set(), "rubricas_ref": set(), "condicoes": [],
                "comentarios": [], "codigo_fonte": [], "tipos": [], "vigencia_ini": None, "vigencia_fim": None,
                "ultima_manut": None,
            })
            reg["nome"] = reg["nome"] or nome
            reg["atributos"] |= atrib
            reg["rubricas_ref"] |= refs
            for c in condicoes:
                if c not in reg["condicoes"] and len(reg["condicoes"]) < 25:
                    reg["condicoes"].append(c)
            reg["comentarios"] += comentarios
            reg["tipos"].append(tipo_fn)
            reg["codigo_fonte"].append(f"/* ======== {nome_fn} ======== */\n{corpo}")
            if (vig_fim or 0) >= (reg["vigencia_fim"] or 0):
                reg["vigencia_ini"], reg["vigencia_fim"] = vig_ini, vig_fim
            reg["ultima_manut"] = reg["ultima_manut"] or (mm.group(1).strip() if mm else None)
    if not por_rubrica:
        raise FolhaFichasImportError("Não encontrei fórmulas (PER_/TOT_/LIQ_nnnnn) nos fontes enviados.")
    out = []
    for reg in por_rubrica.values():
        reg["atributos"] = sorted(reg["atributos"])
        reg["rubricas_ref"] = sorted(reg["rubricas_ref"])
        reg["comentarios"] = "\n".join(reg["comentarios"][:25]) or None
        reg["codigo_fonte"] = "\n\n".join(reg["codigo_fonte"])[:40000]
        reg["tipos"] = ",".join(sorted(set(reg["tipos"])))
        out.append(reg)
    return out


def _array_pg(lista):
    if not lista:
        return "{}"
    return "{" + ",".join('"' + x.replace("\\", "\\\\").replace('"', '\\"') + '"' for x in lista) + "}"


def importar_fontes(projeto_id, conteudo_bytes, nome_arquivo=""):
    regs = parse_fontes(conteudo_bytes, nome_arquivo)
    cols = ("projeto_id, rubrica, nome, atributos, rubricas_ref, condicoes, comentarios, codigo_fonte, "
            "vigencia_ini, vigencia_fim, ultima_manut, versao_fonte, tipos")
    prefixo = (
        "BEGIN;\n"
        f"DELETE FROM ff_formulas WHERE projeto_id = {db.q(projeto_id)};\n"
        f"COPY ff_formulas ({cols}) FROM STDIN WITH (FORMAT text);\n"
    )
    corpo = (
        "\t".join([projeto_id, _esc(r["rubrica"]), _esc(r["nome"]), _esc(_array_pg(r["atributos"])),
                   _esc(_array_pg(r["rubricas_ref"])), _esc(_array_pg(r["condicoes"])), _esc(r["comentarios"]),
                   _esc_codigo(r["codigo_fonte"]), _esc(r["vigencia_ini"]), _esc(r["vigencia_fim"]),
                   _esc(r["ultima_manut"]), _esc(nome_arquivo), _esc(r["tipos"])]) + "\n"
        for r in regs
    )
    db.execute_stream(prefixo, corpo, "\\.\nCOMMIT;\n", timeout=300)
    return {
        "formulas": len(regs),
        "com_nome": sum(1 for r in regs if r["nome"]),
        "com_atributos": sum(1 for r in regs if r["atributos"]),
    }


def _esc_codigo(v):
    """Como _esc, mas preserva quebras de linha do código-fonte (viram \\n no
    formato texto do COPY) — só tabs são trocados por espaços."""
    if v is None or v == "":
        return "\\N"
    return (str(v).replace("\\", "\\\\").replace("\t", "  ").replace("\r", "")
            .replace("\n", "\\n"))


# ================================================== lotes das fichas

_COLS_CONSIST = [
    "numfunc", "numvinc", "matricula", "empresa", "emp_codigo", "cod_calc", "tipo_pag",
    "cod_lotacao", "codigo", "referencia", "valor",
]
_COLS_ERGON = [
    "ficha", "numfunc", "numvinc", "numpens", "emp_codigo", "rubrica", "tipo_rubrica",
    "desc_vant", "complemento", "valor", "info", "deps",
]
_TABELAS = {"consist": ("ff_consist", _COLS_CONSIST), "ergon": ("ff_ergon", _COLS_ERGON)}
_NUMERICAS = {"numfunc", "numvinc", "numpens", "emp_codigo", "cod_calc", "ficha", "tipo_rubrica", "desc_vant"}
_DECIMAIS = {"referencia", "valor"}
_RE_INT = re.compile(r"^-?\d+$")
_RE_DEC = re.compile(r"^-?(\d+(\.\d*)?|\.\d+)$")


def apagar_lado(projeto_id, mesano, lado):
    tabela = _TABELAS[lado][0]
    db.execute(
        f"DELETE FROM {tabela} WHERE projeto_id = {db.q(projeto_id)} AND mesano = {db.q(mesano)}::date",
        timeout=300,
    )


def inserir_lote(projeto_id, mesano, lado, corpo_bytes, comprimido=False):
    """`corpo_bytes`: linhas TSV (uma por registro, colunas na ordem de
    _COLS_*, '.' como separador decimal, vazio = nulo). Valida o formato de
    cada campo numérico — uma linha inválida derruba o lote inteiro com a
    linha apontada (o navegador é a única origem, então isso só aparece em bug
    de front ou arquivo realmente fora do formato)."""
    if lado not in _TABELAS:
        raise FolhaFichasImportError("Lado inválido (use 'consist' ou 'ergon').")
    tabela, colunas = _TABELAS[lado]
    if comprimido:
        try:
            corpo_bytes = gzip.decompress(corpo_bytes)
        except Exception as e:
            raise FolhaFichasImportError(f"Lote compactado inválido: {e}")
    texto = corpo_bytes.decode("utf-8", errors="replace")
    n = len(colunas)
    saida = []
    for numero, ln in enumerate(texto.split("\n"), start=1):
        ln = ln.rstrip("\r")
        if not ln:
            continue
        campos = ln.split("\t")
        if len(campos) != n:
            raise FolhaFichasImportError(f"Lote com {len(campos)} colunas na linha {numero} (esperado {n}).")
        for nome, v in zip(colunas, campos):
            if v == "":
                continue
            if nome in _NUMERICAS and not _RE_INT.match(v):
                raise FolhaFichasImportError(f"Valor '{v[:30]}' inválido na coluna {nome} (linha {numero} do lote).")
            if nome in _DECIMAIS and not _RE_DEC.match(v):
                raise FolhaFichasImportError(f"Valor '{v[:30]}' inválido na coluna {nome} (linha {numero} do lote).")
        saida.append("\t".join([projeto_id, mesano] + [_esc(v) for v in campos]) + "\n")
    if not saida:
        return 0
    prefixo = f"BEGIN;\nCOPY {tabela} (projeto_id, mesano, {', '.join(colunas)}) FROM STDIN WITH (FORMAT text);\n"
    db.execute_stream(prefixo, saida, "\\.\nCOMMIT;\n", timeout=300)
    return len(saida)


# ================================================== cadastro do Ergon (181ª rodada)
# Funcionários / Vínculos / Eventos de cargo / Vantagens: retrato do cadastro no
# Ergon, por PROJETO (sem competência). O navegador lê o CSV, descarta as
# colunas inúteis (os exports têm 100-200 colunas, quase todas vazias) e manda
# só estas, em TSV (datas ISO, '.' decimal, vazio = nulo).
_CADASTRO = {
    "funcionarios": ("ff_cad_funcionarios", [
        ("numfunc", "int"), ("nome", "txt"), ("cpf", "txt")]),
    "vinculos": ("ff_cad_vinculos", [
        ("numfunc", "int"), ("numvinc", "int"), ("matricula", "txt"), ("emp_codigo", "int"), ("regimejur", "txt"),
        ("tipovinc", "txt"), ("categoria", "txt"), ("dtnom", "date"), ("dtexerc", "date"), ("dtaposent", "date"),
        ("dtvac", "date"), ("tipoapos", "txt"), ("numvincant", "int"), ("numvincpos", "int"), ("orgao94", "txt")]),
    "eventos": ("ff_cad_eventos", [
        ("numev", "int"), ("numfunc", "int"), ("numvinc", "int"), ("tipoevento", "txt"), ("formaprov", "txt"),
        ("dtini", "date"), ("dtfim", "date"), ("cargo", "txt"), ("setor", "txt"), ("referencia", "txt"),
        ("jornada", "txt"), ("emp_codigo", "int")]),
    "tipos_evento": ("ff_cad_tipos_evento", [
        ("tipoevento", "txt"), ("nome", "txt"), ("natureza", "txt"), ("natureza_principal", "txt"), ("prioridade_exerc", "int")]),
    "cargos": ("ff_cad_cargos", [("cargo", "txt"), ("nome", "txt"), ("categoria", "txt"), ("subcategoria", "txt"), ("cargo_funcao", "txt")]),
    "setores": ("ff_cad_setores", [
        ("setor", "txt"), ("emp_codigo", "int"), ("tiposetor", "txt"), ("paisetor", "txt"), ("dataini", "date"), ("datafim", "date"),
        ("nomesetor", "txt")]),
    "pensionistas": ("ff_cad_pensionistas", [
        ("numfunc", "int"), ("numvinc", "int"), ("numpens", "int"), ("nome", "txt"), ("cpf", "txt"),
        ("emp_codigo", "int"), ("matricula", "txt")]),
    "vantagens": ("ff_cad_vantagens", [
        ("numfunc", "int"), ("numvinc", "int"), ("vantagem", "txt"), ("dtini", "date"), ("dtfim", "date"),
        ("valor", "dec"), ("info", "txt"), ("valor2", "dec"), ("valor3", "dec"), ("obs_migracao", "bool"), ("obs", "txt")]),
}
LADOS_CADASTRO = tuple(_CADASTRO)
_RE_DATA = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def colunas_cadastro(lado):
    return [c for c, _ in _CADASTRO[lado][1]]


def apagar_cadastro(projeto_id, lado):
    tabela = _CADASTRO[lado][0]
    db.execute(f"DELETE FROM {tabela} WHERE projeto_id = {db.q(projeto_id)}", timeout=300)


def inserir_lote_cadastro(projeto_id, lado, corpo_bytes, comprimido=False):
    """Igual a inserir_lote, mas pro cadastro (sem competência)."""
    if lado not in _CADASTRO:
        raise FolhaFichasImportError("Arquivo de cadastro inválido (funcionarios, vinculos, eventos, vantagens, pensionistas, tipos_evento, setores ou cargos).")
    tabela, spec = _CADASTRO[lado]
    if comprimido:
        try:
            corpo_bytes = gzip.decompress(corpo_bytes)
        except Exception as e:
            raise FolhaFichasImportError(f"Lote compactado inválido: {e}")
    texto = corpo_bytes.decode("utf-8", errors="replace")
    n = len(spec)
    saida = []
    for numero, ln in enumerate(texto.split("\n"), start=1):
        ln = ln.rstrip("\r")
        if not ln:
            continue
        campos = ln.split("\t")
        if len(campos) != n:
            raise FolhaFichasImportError(f"Lote com {len(campos)} colunas na linha {numero} (esperado {n}).")
        for (nome, tipo), v in zip(spec, campos):
            if v == "":
                continue
            ok = (tipo == "txt" or (tipo == "int" and _RE_INT.match(v)) or (tipo == "dec" and _RE_DEC.match(v))
                  or (tipo == "date" and _RE_DATA.match(v)) or (tipo == "bool" and v in ("t", "f")))
            if not ok:
                raise FolhaFichasImportError(f"Valor '{v[:30]}' inválido na coluna {nome} (linha {numero} do lote).")
        saida.append("\t".join([projeto_id] + [_esc(v) for v in campos]) + "\n")
    if not saida:
        return 0
    prefixo = f"BEGIN;\nCOPY {tabela} (projeto_id, {', '.join(c for c, _ in spec)}) FROM STDIN WITH (FORMAT text);\n"
    db.execute_stream(prefixo, saida, "\\.\nCOMMIT;\n", timeout=300)
    return len(saida)
