"""
185ª rodada -- carga dos DE-PARA da migração (cargo, função e referência salarial).

A planilha de de-para do cliente ("De-Para referência salarial transformação de cargos funções.xlsx") tem
3 abas; cada uma vira uma `aba` em migracao_depara_cargas/migracao_depara_linhas (db/migration_054):

    referencia -- "DE-PARA REF SALARIAL"  : EMP, TABELA CONSIST, JORNADA, SIGLA TABELA ERGON, REF ERGON
    cargo      -- "DE-PARA TRANSF CARGO"  : EMP, COD CARGO CONSIST, TABELA CONSIST, JORNADA, SIGLA, REF ERGON, COD CARGO ERGON
    funcao     -- "DE-PARA FUNCOES"       : as mesmas colunas de cargo

A carga é por aba: quem sobe só a aba de cargos (ou só a de referências) em CSV/XLSX substitui apenas aquela
aba; o arquivo completo substitui as três. Quem usa o de-para para explicar rejeições é
app/migracao_rejeicoes_analise.py (consulta `indice()` abaixo).
"""
import csv
import io
import re
import unicodedata

from . import db

ABAS = ("referencia", "cargo", "funcao")
ROTULO_ABA = {"referencia": "Referência salarial", "cargo": "Transformação de cargo", "funcao": "Funções"}

CHUNK = 5000


class MigracaoDeparaError(Exception):
    pass


# ------------------------------------------------------------------ normalização

def _sem_acento(t):
    return "".join(c for c in unicodedata.normalize("NFD", str(t)) if unicodedata.category(c) != "Mn")


def _chave_coluna(t):
    return re.sub(r"[^A-Z0-9]", "", _sem_acento(t or "").upper())


def norm_tabela(t):
    """TABELA CONSIST / REF da mensagem de erro: sem espaços e em maiúsculas."""
    if t is None:
        return None
    s = re.sub(r"\s+", "", str(t)).upper()
    return s or None


def norm_codigo(v):
    """Códigos chegam como float no xlsx (19103.0) e como texto na mensagem ('19103')."""
    if v is None:
        return None
    if isinstance(v, float):
        return str(int(v)) if v == int(v) else str(v)
    s = str(v).strip()
    if re.fullmatch(r"\d+\.0+", s):
        s = s.split(".")[0]
    return s or None


def parse_emps(v):
    """'7 / 8 / 18' -> [7, 8, 18]; 7.0 -> [7]; vazio -> [] (vale para qualquer empresa)."""
    if v is None:
        return []
    if isinstance(v, (int, float)):
        return [int(v)]
    return sorted({int(x) for x in re.findall(r"\d+", str(v))})


def _txt(v):
    if v is None:
        return None
    s = norm_codigo(v) if isinstance(v, float) else str(v).strip()
    return s or None


# ------------------------------------------------------------------ leitura

_COLUNAS = {
    "emp": ("EMP", "EMPRESA"),
    "cod": ("CODCARGOCONSIST", "CODCARGOLEGADO", "CODIGOCARGO", "CODFUNCAOCONSIST", "CODCARGO"),
    "tabela": ("TABELACONSIST", "TABELA", "TABELALEGADO"),
    "jornada": ("JORNADA",),
    "sigla": ("SIGLATABELAERGON", "SIGLATABELA"),
    "ref": ("REFERGON", "REFERENCIAERGON"),
    "cod_ergon": ("CODCARGOERGON", "CODCARGODESTINO"),
}


def _aba_por_nome(nome):
    k = _chave_coluna(nome)
    if "REF" in k and "CARGO" not in k:
        return "referencia"
    if "FUNC" in k:
        return "funcao"
    if "CARGO" in k:
        return "cargo"
    return None


def _mapear_cabecalho(linha):
    """Devolve {campo: indice} se a linha parece o cabeçalho de um de-para, senão None."""
    chaves = [_chave_coluna(c) for c in linha]
    mapa = {}
    for campo, opcoes in _COLUNAS.items():
        for i, k in enumerate(chaves):
            if k in opcoes and i not in mapa.values():
                mapa[campo] = i
                break
    return mapa if "tabela" in mapa and "ref" in mapa else None


def _converter(linhas, aba):
    """Lista de listas (primeira = cabeçalho, ou com linhas de título antes) -> lista de dicts."""
    mapa, inicio = None, 0
    for i, ln in enumerate(linhas[:15]):
        m = _mapear_cabecalho(ln)
        if m:
            mapa, inicio = m, i + 1
            break
    if not mapa:
        raise MigracaoDeparaError(
            f"Não achei o cabeçalho do de-para de {ROTULO_ABA[aba].lower()} (esperado: EMP, TABELA CONSIST, REF ERGON ...)."
        )
    if aba in ("cargo", "funcao") and "cod" not in mapa:
        raise MigracaoDeparaError(f"A aba de {ROTULO_ABA[aba].lower()} precisa da coluna COD CARGO CONSIST.")

    def pega(ln, campo):
        i = mapa.get(campo)
        return ln[i] if i is not None and i < len(ln) else None

    saida = []
    for ln in linhas[inicio:]:
        tabela = pega(ln, "tabela")
        ref = pega(ln, "ref")
        cod = pega(ln, "cod")
        if tabela is None and ref is None and cod is None:
            continue  # linha em branco
        if aba in ("cargo", "funcao") and norm_codigo(cod) is None:
            continue
        tab_txt = _txt(tabela)
        saida.append({
            "emps": parse_emps(pega(ln, "emp")),
            "cod_legado": norm_codigo(cod) if aba in ("cargo", "funcao") else None,
            "tabela_norm": norm_tabela(tab_txt),
            "tabela_consist": tab_txt,
            "jornada": _txt(pega(ln, "jornada")),
            "sigla_tabela_ergon": _txt(pega(ln, "sigla")),
            "ref_ergon": _txt(ref),
            "cod_cargo_ergon": norm_codigo(pega(ln, "cod_ergon")),
            "nao_criado": bool(tab_txt) and _chave_coluna(tab_txt) == "NAOCRIADO",
        })
    return saida


def parse_xlsx(conteudo_bytes):
    """-> {aba: [linhas]} com as abas reconhecidas do arquivo (pelo nome da aba)."""
    try:
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(conteudo_bytes), read_only=True, data_only=True)
    except Exception as e:
        raise MigracaoDeparaError(f"Não consegui abrir a planilha: {e}")
    res = {}
    for ws in wb.worksheets:
        aba = _aba_por_nome(ws.title)
        if not aba or aba in res:
            continue
        linhas = [list(r) for r in ws.iter_rows(values_only=True)]
        res[aba] = _converter(linhas, aba)
    if not res:
        raise MigracaoDeparaError(
            "Nenhuma aba de de-para reconhecida (esperado: DE-PARA REF SALARIAL, DE-PARA TRANSF CARGO, DE-PARA FUNCOES)."
        )
    return res


def parse_csv(conteudo_bytes, aba):
    if aba not in ABAS:
        raise MigracaoDeparaError("Informe de qual aba é o CSV (referência, cargo ou função).")
    texto = None
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            texto = conteudo_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    primeira = texto.splitlines()[0] if texto else ""
    delim = ";" if primeira.count(";") >= primeira.count(",") else ","
    linhas = [r for r in csv.reader(io.StringIO(texto), delimiter=delim)]
    return {aba: _converter(linhas, aba)}


def parse(conteudo_bytes, nome_arquivo=None, aba=None):
    nome = (nome_arquivo or "").lower()
    if nome.endswith(".csv") or nome.endswith(".txt"):
        return parse_csv(conteudo_bytes, aba)
    return parse_xlsx(conteudo_bytes)


# ------------------------------------------------------------------ persistência

def _esc(v):
    if v is None or v == "":
        return "\\N"
    return str(v).replace("\\", "\\\\").replace("\t", " ").replace("\r", " ").replace("\n", " ")


def _array_pg(emps):
    return "{" + ",".join(str(int(e)) for e in emps) + "}"


def importar(projeto_id, abas, nome_arquivo=None, origem="upload", usuario_id=None, usuario_nome=None):
    """Substitui a carga de cada aba recebida (DELETE + INSERT por aba; as outras abas ficam como estão)."""
    resumo = []
    for aba, linhas in abas.items():
        if not linhas:
            raise MigracaoDeparaError(f"A aba de {ROTULO_ABA[aba].lower()} não tem nenhuma linha de de-para.")
        db.execute(f"DELETE FROM migracao_depara_cargas WHERE projeto_id = {db.q(projeto_id)} AND aba = {db.q(aba)}")
        carga = db.execute_returning_one(
            "INSERT INTO migracao_depara_cargas (projeto_id, aba, nome_arquivo, origem, total_linhas, total_nao_criado, "
            "iniciado_por, iniciado_por_nome) VALUES ("
            f"{db.q(projeto_id)}, {db.q(aba)}, {db.q(nome_arquivo)}, {db.q(origem)}, {len(linhas)}, "
            f"{sum(1 for l in linhas if l['nao_criado'])}, {db.q(usuario_id)}, {db.q(usuario_nome)}) RETURNING *"
        )
        cols = "carga_id, aba, emps, cod_legado, tabela_norm, tabela_consist, jornada, sigla_tabela_ergon, ref_ergon, cod_cargo_ergon, nao_criado"
        for i in range(0, len(linhas), CHUNK):
            corpo = []
            for l in linhas[i:i + CHUNK]:
                corpo.append("\t".join([
                    carga["id"], aba, _array_pg(l["emps"]), _esc(l["cod_legado"]), _esc(l["tabela_norm"]),
                    _esc(l["tabela_consist"]), _esc(l["jornada"]), _esc(l["sigla_tabela_ergon"]),
                    _esc(l["ref_ergon"]), _esc(l["cod_cargo_ergon"]), "t" if l["nao_criado"] else "f",
                ]) + "\n")
            db.execute_stream(f"BEGIN;\nCOPY migracao_depara_linhas ({cols}) FROM STDIN WITH (FORMAT text);\n",
                              corpo, "\\.\nCOMMIT;\n", timeout=300)
        resumo.append(carga)
    return resumo


def status(projeto_id):
    """Uma linha por aba, mesmo as nunca carregadas (carregada=False)."""
    rows = db.fetch_all(
        "SELECT aba, nome_arquivo, origem, total_linhas, total_nao_criado, iniciado_por_nome, criado_em "
        f"FROM migracao_depara_cargas WHERE projeto_id = {db.q(projeto_id)}"
    )
    por_aba = {r["aba"]: r for r in rows}
    return [dict(por_aba.get(a) or {}, aba=a, rotulo=ROTULO_ABA[a], carregada=a in por_aba) for a in ABAS]


def excluir(projeto_id, aba):
    db.execute(f"DELETE FROM migracao_depara_cargas WHERE projeto_id = {db.q(projeto_id)} AND aba = {db.q(aba)}")


# ------------------------------------------------------------------ consulta (índice em memória)

class IndiceDepara:
    """O de-para de um projeto em memória (~65 mil linhas) para responder "essa chave existe no de-para?"."""

    def __init__(self, linhas_por_aba):
        self.carregadas = {a for a, ls in linhas_por_aba.items() if ls is not None}
        self.linhas = {a: ls or [] for a, ls in linhas_por_aba.items()}
        self._por_chave = {}
        self._por_tabela = {}
        self._por_cod = {}
        self._por_cargo_ergon = {}
        self._refs_ergon = {}
        for aba, ls in self.linhas.items():
            for l in ls:
                self._por_chave.setdefault((aba, l["cod_legado"], l["tabela_norm"]), []).append(l)
                self._por_tabela.setdefault((aba, l["tabela_norm"]), []).append(l)
                if l["cod_legado"]:
                    self._por_cod.setdefault((aba, l["cod_legado"]), []).append(l)
                if aba == "cargo" and l["cod_cargo_ergon"]:
                    self._por_cargo_ergon.setdefault(l["cod_cargo_ergon"], []).append(l)
                if l["ref_ergon"]:
                    self._refs_ergon.setdefault((aba, l["ref_ergon"].upper()), []).append(l)

    @staticmethod
    def _vale_para(l, emp):
        return emp is None or not l["emps"] or int(emp) in l["emps"]

    def procurar(self, aba, emp, cod, tabela):
        """-> (status, linhas). status: 'presente' | 'nao_criado' | 'outra_empresa' | 'ausente' | 'sem_depara'."""
        if aba not in self.carregadas:
            return "sem_depara", []
        tab = norm_tabela(tabela)
        if aba == "referencia":
            cands = self._por_tabela.get((aba, tab), [])
        else:
            cands = self._por_chave.get((aba, norm_codigo(cod), tab), [])
        if not cands:
            return "ausente", []
        ok = [l for l in cands if self._vale_para(l, emp)]
        if not ok:
            return "outra_empresa", cands
        if all(l["nao_criado"] for l in ok):
            return "nao_criado", ok
        return "presente", ok

    def tabelas_do_codigo(self, aba, cod):
        """Quantas linhas e quantas tabelas distintas o de-para tem para esse código do legado."""
        ls = self._por_cod.get((aba, norm_codigo(cod)), [])
        return len(ls), len({l["tabela_norm"] for l in ls})

    def cargo_ergon_para_ref(self, cargo_ergon, ref_ergon):
        """Linhas do de-para de cargo que mandam algum cargo do legado para (cargo_ergon, ref_ergon)."""
        cargo_ergon = norm_codigo(cargo_ergon)
        ref = (ref_ergon or "").upper()
        todas = self._por_cargo_ergon.get(cargo_ergon, [])
        return todas, [l for l in todas if (l["ref_ergon"] or "").upper() == ref]

    def jornadas_do_cargo_ergon(self, cargo_ergon):
        return sorted({l["jornada"] for l in self._por_cargo_ergon.get(norm_codigo(cargo_ergon), []) if l["jornada"]})

    def ref_existe(self, ref_ergon):
        r = (ref_ergon or "").upper()
        return any((a, r) in self._refs_ergon for a in ("referencia", "cargo"))

    def ref_so_nao_criada(self, ref_ergon):
        r = (ref_ergon or "").upper()
        ls = self._refs_ergon.get(("referencia", r), [])
        return bool(ls) and all(l["nao_criado"] for l in ls)


def indice(projeto_id):
    """Carrega o de-para ativo do projeto; abas nunca carregadas ficam de fora (procurar -> 'sem_depara')."""
    cargas = db.fetch_all(f"SELECT id, aba FROM migracao_depara_cargas WHERE projeto_id = {db.q(projeto_id)}")
    por_aba = {a: None for a in ABAS}
    for c in cargas:
        rows = db.fetch_all(
            "SELECT emps, cod_legado, tabela_norm, tabela_consist, jornada, sigla_tabela_ergon, ref_ergon, "
            f"cod_cargo_ergon, nao_criado FROM migracao_depara_linhas WHERE carga_id = {db.q(c['id'])}",
            timeout=300,
        )
        for r in rows:
            r["emps"] = r["emps"] if isinstance(r["emps"], list) else _parse_array(r["emps"])
        por_aba[c["aba"]] = rows
    return IndiceDepara(por_aba)


def _parse_array(v):
    if not v:
        return []
    return [int(x) for x in str(v).strip("{}").split(",") if x.strip()]
