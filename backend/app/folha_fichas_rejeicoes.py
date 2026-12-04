"""
183ª rodada — liga as REJEIÇÕES DA MIGRAÇÃO às fichas de "Comparar Fichas".

As planilhas de rejeitados que o Ergon devolve em cada ciclo (tela Migração de Dados > Rejeições) explicam a
maioria dos servidores sem ficha, sem vínculo ou sem evento de cargo:

    Fase 2 — De-Para    (LISTA_P_REJ_DP_*)   só traz a MATRÍCULA ("07 0001172980")
    Fase 3 — Carga final (LISTA_P_REJ_ERG_*)  traz NUMFUNC + NUMVINC (eventos) ou NUMFUNC + NUMERO (vínculos)

cada uma em duas planilhas: vínculos (escopo "vinculo") e eventos de cargo (escopo "evento").

A ligação com o servidor é:
    fase 2  -> matrícula (13 primeiros caracteres, só letras/números)
    fase 3  -> NUMFUNC + NUMVINC; a matrícula também existe na planilha e serve de reforço

Tudo é lido da view v_ff_rejeicoes (migração 053), que só mostra o ciclo mais recente de cada fase/escopo.
Sem a view (migração não rodada) ou sem planilhas carregadas, nada aqui quebra: devolve vazio.
"""
import re

from . import db

FASE_ROTULO = {"fase2_depara": "Fase 2 · De-Para", "fase3_carga_final": "Fase 3 · Carga final"}
ESCOPO_ROTULO = {"vinculo": "vínculo", "evento": "evento de cargo", "outro": "outro"}
FASE_ORDEM = {"fase3_carga_final": 0, "fase2_depara": 1}       # a rejeição da carga final é a mais próxima da causa real
ESCOPO_ORDEM = {"vinculo": 0, "evento": 1, "outro": 2}

CAMPOS = ("fase, escopo, numero_ciclo, tipo_erro_chave, msg_erro, matricula, numfunc, numvinc, dtini, dtfim, cargo, funcao, "
          "referencia, setor, tipoevento, jornada, descricao_erro, acao_sugerida")


def norm_matricula(m):
    """'07 0001172980' -> '070001172980' (a ficha do Consist e as planilhas usam o mesmo formato, com ou sem espaço)."""
    s = re.sub(r"[^0-9A-Za-z]", "", (m or "")[:13]).upper()
    return s or None


def disponivel():
    """A view existe? (migração 053 aplicada e tabelas da 038 presentes)"""
    try:
        r = db.fetch_one("SELECT to_regclass('public.v_ff_rejeicoes') IS NOT NULL AS ok")
        return bool(r and r["ok"])
    except db.DbError:
        return False


def _ordenar(rows):
    return sorted(rows, key=lambda r: (FASE_ORDEM.get(r["fase"], 9), ESCOPO_ORDEM.get(r["escopo"], 9), r.get("dtini") or ""))


# ------------------------------------------------------------------ índice em memória (usado ao processar)

class IndiceRejeicoes:
    """Rejeições do projeto indexadas por matrícula normalizada e por (numfunc, numvinc)."""

    def __init__(self, linhas=()):
        self.por_matricula, self.por_vinculo = {}, {}
        self.escopos = set()                      # (fase, escopo) com pelo menos uma linha
        n = 0
        for r in linhas:
            n += 1
            self.escopos.add((r["fase"], r["escopo"]))
            if r.get("matricula_norm"):
                self.por_matricula.setdefault(r["matricula_norm"], []).append(r)
            if r.get("numfunc") is not None and r.get("numvinc") is not None:
                self.por_vinculo.setdefault((r["numfunc"], r["numvinc"]), []).append(r)
        self.total = n

    def __bool__(self):
        return self.total > 0

    def da_pessoa(self, numfunc=None, numvinc=None, matriculas=()):
        achadas, vistos = [], set()
        fontes = []
        if numfunc is not None and numvinc is not None:
            fontes.append((self.por_vinculo.get((numfunc, numvinc), ()), "NUMFUNC/NUMVINC"))
        for m in matriculas:
            mn = norm_matricula(m)
            if mn:
                fontes.append((self.por_matricula.get(mn, ()), "matrícula"))
        for lista, ligacao in fontes:
            for r in lista:
                k = (r["fase"], r["escopo"], r["tipo_erro_chave"], r.get("linha_planilha"), r.get("carga_id"))
                if k in vistos:
                    continue
                vistos.add(k)
                achadas.append({**r, "ligacao": ligacao})
        return _ordenar(achadas)


def carregar_indice(projeto_id):
    if not disponivel():
        return IndiceRejeicoes()
    rows = db.fetch_all(
        f"SELECT carga_id, linha_planilha, matricula_norm, {CAMPOS} FROM v_ff_rejeicoes "
        f"WHERE projeto_id = {db.q(projeto_id)}")
    return IndiceRejeicoes(rows)


# ------------------------------------------------------------------ texto do diagnóstico

def _corta(s, n=240):
    s = re.sub(r"\s+", " ", (s or "").strip())
    s = re.sub(r"^Erro:\s*", "", s)
    return s if len(s) <= n else s[:n - 1] + "…"


def _item_texto(r):
    quando = f", ciclo {r['numero_ciclo']}" if r.get("numero_ciclo") is not None else ""
    onde = ESCOPO_ROTULO.get(r["escopo"], r["escopo"])
    extra = []
    if r["escopo"] == "evento":
        if r.get("dtini"):
            extra.append(f"início {r['dtini']}")
        if r.get("cargo"):
            extra.append(f"cargo {r['cargo']}")
        elif r.get("funcao"):
            extra.append(f"função {r['funcao']}")
        if r.get("referencia"):
            extra.append(f"ref. {r['referencia']}")
    resto = f" [{', '.join(extra)}]" if extra else ""
    return f"{FASE_ROTULO.get(r['fase'], r['fase'])} ({onde}{quando}): {_corta(r['msg_erro'])}{resto}"


def texto_diagnostico(rows, indice=None, max_itens=3, vinculo_existe=None, evento_vigente=None):
    """Frase para o diagnóstico (causa_texto) a partir das rejeições do servidor.
    vinculo_existe / evento_vigente: situação ATUAL do cadastro do Ergon (a rejeição é de um ciclo, o cadastro pode
    ter sido corrigido depois — o texto avisa quando as duas fotos divergem)."""
    if not rows:
        return None
    itens = [_item_texto(r) for r in rows[:max_itens]]
    mais = f" (+{len(rows) - max_itens} rejeição(ões))" if len(rows) > max_itens else ""
    acao = next((r["acao_sugerida"] for r in rows if r.get("acao_sugerida")), None)
    notas = []
    nao_carregado = any(r["tipo_erro_chave"] == "DP_VINCULO_NAO_CARREGADO" for r in rows)
    if nao_carregado and vinculo_existe:
        notas.append("Hoje o vínculo já consta no cadastro do Ergon — essa rejeição é de um ciclo anterior; confira as demais causas.")
    elif nao_carregado and not any(r["escopo"] == "vinculo" for r in rows) and indice is not None:
        if {("fase2_depara", "vinculo"), ("fase3_carga_final", "vinculo")} & indice.escopos:
            notas.append("Nenhuma rejeição de vínculo deste servidor nas planilhas carregadas — o vínculo não foi rejeitado, simplesmente não foi carregado: confira se entrou na seleção da carga.")
        else:
            notas.append("A planilha de vínculos rejeitados ainda não foi carregada — carregue-a para ver se o vínculo foi rejeitado ou ficou fora da carga.")
    if evento_vigente and any(r["escopo"] == "evento" for r in rows):
        notas.append("Hoje o servidor tem evento de cargo vigente no cadastro do Ergon — a rejeição pode ser de um ciclo já corrigido.")
    return ("Rejeitado na migração — " + " | ".join(itens) + mais + "." + ("".join(" " + n for n in notas))
            + (f" Ação sugerida: {acao}" if acao else ""))


# ------------------------------------------------------------------ consulta ao vivo (tela do servidor)

def da_pessoa(projeto_id, numfunc=None, numvinc=None, matriculas=(), limite=60):
    """Rejeições de UM servidor (numfunc/numvinc e/ou matrículas), mais recentes primeiro por fase."""
    if not disponivel():
        return {"disponivel": False, "itens": [], "cargas": []}
    conds = []
    if numfunc is not None and numvinc is not None:
        conds.append(f"(numfunc = {int(numfunc)} AND numvinc = {int(numvinc)})")
    mats = sorted({m for m in (norm_matricula(x) for x in matriculas) if m})
    if mats:
        conds.append("matricula_norm IN (" + ",".join(db.q(m) for m in mats) + ")")
    itens = []
    if conds:
        por_nf = (f"(numfunc = {int(numfunc)} AND numvinc = {int(numvinc)})"
                  if numfunc is not None and numvinc is not None else "false")
        rows = db.fetch_all(
            f"SELECT {CAMPOS}, linha_planilha, matricula_norm, {por_nf} AS por_nf "
            f"FROM v_ff_rejeicoes WHERE projeto_id = {db.q(projeto_id)} AND (" + " OR ".join(conds) + f") LIMIT {int(limite)}")
        for r in rows:
            r["ligacao"] = "NUMFUNC/NUMVINC" if r.pop("por_nf") else "matrícula"
        itens = _ordenar(rows)
    for r in itens:
        r["texto"] = _item_texto(r)
    return {"disponivel": True, "itens": itens, "cargas": cargas_carregadas(projeto_id)}


def cargas_carregadas(projeto_id):
    """Planilhas de rejeitados já carregadas (histórico: ciclo mais recente por item/fase)."""
    try:
        return db.fetch_all(
            "SELECT c.fase, cm.numero_ciclo, c.nome_arquivo, c.total_linhas, im.nome_tabela_destino AS item "
            "FROM migracao_rejeicoes_cargas c JOIN ciclos_migracao cm ON cm.id = c.ciclo_migracao_id "
            "JOIN itens_migracao im ON im.id = c.item_migracao_id "
            f"WHERE c.projeto_id = {db.q(projeto_id)} ORDER BY c.fase, cm.numero_ciclo DESC, c.criado_em DESC")
    except db.DbError:
        return []


# ------------------------------------------------------------------ SQL para listar/resumir (competência inteira)

def sql_flags(projeto_id, mesano_sql, alias="fl"):
    """CTE com, por pessoa da competência, o que foi rejeitado na migração.
    Duas junções por igualdade (matrícula e NUMFUNC/NUMVINC) em vez de um OR — com 46 mil servidores o OR vira
    produto cartesiano. Colunas: pessoa_id, rv (rejeição de vínculo), re (de evento), tipos (erros), resumo."""
    pid = db.q(projeto_id)
    return (
        f"rj AS MATERIALIZED (SELECT matricula_norm, numfunc, numvinc, fase, escopo, tipo_erro_chave FROM v_ff_rejeicoes WHERE projeto_id = {pid}), "
        f"{alias}_u AS ("
        f"SELECT p.pessoa_id, rj.fase, rj.escopo, rj.tipo_erro_chave FROM ff_pessoas p JOIN rj ON rj.matricula_norm = ff_mat_norm(substr(p.matricula, 1, 13)) "
        f"WHERE p.projeto_id = {pid} AND p.mesano = {mesano_sql}::date "
        f"UNION "
        f"SELECT p.pessoa_id, rj.fase, rj.escopo, rj.tipo_erro_chave FROM ff_pessoas p JOIN rj ON rj.numfunc = p.numfunc AND rj.numvinc = p.numvinc "
        f"WHERE p.projeto_id = {pid} AND p.mesano = {mesano_sql}::date), "
        f"{alias} AS (SELECT pessoa_id, bool_or(escopo = 'vinculo') AS rv, bool_or(escopo = 'evento') AS re, "
        f"array_agg(DISTINCT tipo_erro_chave) AS tipos, "
        f"string_agg(DISTINCT (CASE fase WHEN 'fase3_carga_final' THEN 'F3' ELSE 'F2' END) || ' ' || (CASE escopo WHEN 'vinculo' THEN 'vínculo' ELSE 'evento' END) "
        f"|| ': ' || tipo_erro_chave, ' · ') AS resumo FROM {alias}_u GROUP BY pessoa_id)")


def condicao_filtro(rejeicao, erro=None, alias="fl"):
    """Condição WHERE sobre o CTE de flags (alias.* pode ser NULL quando a pessoa não tem rejeição)."""
    c = {"vinculo": f"COALESCE({alias}.rv, false)",
         "evento": f"COALESCE({alias}.re, false)",
         "qualquer": f"{alias}.pessoa_id IS NOT NULL",
         "nenhuma": f"{alias}.pessoa_id IS NULL"}.get(rejeicao)
    partes = [c] if c else []
    if erro:
        partes.append(f"{db.q(erro)} = ANY({alias}.tipos)")
    return " AND ".join(partes) if partes else None


def resumo_fora_folha(projeto_id, mesano, motivo_sql):
    """Cruzamento "fora da folha do Ergon" x rejeições da migração. `motivo_sql` = expressão do motivo (folha_fichas)."""
    if not disponivel():
        return {"disponivel": False}
    pid, md = db.q(projeto_id), db.q(mesano)
    cte = sql_flags(projeto_id, md)
    base = f"p.projeto_id = {pid} AND p.mesano = {md}::date AND p.presenca = 'so_consist'"
    cat = ("CASE WHEN COALESCE(fl.rv, false) THEN 'vinculo' WHEN COALESCE(fl.re, false) THEN 'evento' ELSE 'nenhuma' END")
    por_cat = db.fetch_all(
        f"WITH {cte} SELECT {cat} AS categoria, count(*) AS pessoas FROM ff_pessoas p LEFT JOIN fl ON fl.pessoa_id = p.pessoa_id "
        f"WHERE {base} GROUP BY 1")
    por_motivo = db.fetch_all(
        f"WITH {cte} SELECT {motivo_sql} AS motivo, {cat} AS categoria, count(*) AS pessoas FROM ff_pessoas p "
        f"LEFT JOIN fl ON fl.pessoa_id = p.pessoa_id WHERE {base} GROUP BY 1, 2")
    por_erro = db.fetch_all(
        f"WITH {cte} SELECT u.fase, u.escopo, u.tipo_erro_chave, count(DISTINCT u.pessoa_id) AS pessoas, max(a.descricao_erro) AS descricao "
        f"FROM fl_u u JOIN ff_pessoas p ON p.pessoa_id = u.pessoa_id AND p.projeto_id = {pid} AND p.mesano = {md}::date "
        f"LEFT JOIN migracao_rejeicoes_acoes_sugeridas a ON a.fase = u.fase AND a.tipo_erro_chave = u.tipo_erro_chave "
        f"WHERE p.presenca = 'so_consist' GROUP BY 1, 2, 3 ORDER BY count(DISTINCT u.pessoa_id) DESC LIMIT 25")
    return {"disponivel": True, "por_categoria": por_cat, "por_motivo": por_motivo, "por_erro": por_erro,
            "cargas": cargas_carregadas(projeto_id)}


def anexar_resumo(projeto_id, itens):
    """Acrescenta `rej_resumo` (texto curto) a cada linha de ff_pessoas da página, com UMA consulta para todas."""
    if not itens or not disponivel():
        return
    mats = sorted({m for m in (norm_matricula(i.get("matricula")) for i in itens) if m})
    pares = sorted({(i["numfunc"], i["numvinc"]) for i in itens if i.get("numfunc") is not None and i.get("numvinc") is not None and not int(i.get("numpens") or 0)})
    conds = []
    if mats:
        conds.append("matricula_norm IN (" + ",".join(db.q(m) for m in mats) + ")")
    if pares:
        conds.append("(numfunc, numvinc) IN (" + ",".join(f"({int(a)},{int(b)})" for a, b in pares) + ")")
    if not conds:
        return
    rows = db.fetch_all(f"SELECT fase, escopo, tipo_erro_chave, matricula_norm, numfunc, numvinc FROM v_ff_rejeicoes "
                        f"WHERE projeto_id = {db.q(projeto_id)} AND (" + " OR ".join(conds) + ")")
    ix = IndiceRejeicoes(rows)
    for i in itens:
        pens = bool(int(i.get("numpens") or 0))
        achadas = ix.da_pessoa(None if pens else i.get("numfunc"), None if pens else i.get("numvinc"), [i.get("matricula")])
        if achadas:
            vistos, partes = set(), []
            for r in achadas:
                k = (r["fase"], r["escopo"], r["tipo_erro_chave"])
                if k not in vistos:
                    vistos.add(k)
                    partes.append(("F3 " if r["fase"] == "fase3_carga_final" else "F2 ") + ("vínculo" if r["escopo"] == "vinculo" else "evento") + ": " + r["tipo_erro_chave"])
            i["rej_resumo"] = " · ".join(partes[:3]) + (f" (+{len(partes) - 3})" if len(partes) > 3 else "")
