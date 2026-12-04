"""
182ª rodada — regras de comparação da procedure TPCR_COMPARA_FOLHA.

O de-para de verbas diz QUAL rubrica do Ergon corresponde a cada verba do Consist, mas a
procedure não compara todas as linhas: dependendo de quem é o servidor (tipo do evento de
designação, categoria, tipo de vínculo, empresa, órgão/secretaria) algumas rubricas NÃO SÃO
COMPARADAS (wGrava = 'N' — a linha nem é gravada). Este módulo reproduz essas regras, em
função pura (sem banco), para o motor de folha_fichas.py:

  * contexto_regras()  — monta, por servidor, as variáveis que a procedure usa
                         (wTipoEvento, wCategoria, wTipovinc, wEmpCodigo, wOrgao);
  * exclusoes()        — devolve o que a procedure NÃO compara para esse contexto:
                         {rubrica: motivo} (vale para qualquer verba) e
                         {(verba, rubrica): motivo} (vale só para o par).

Semântica NULL do PL/SQL preservada: `x <> 'A'` é DESCONHECIDO (não verdadeiro) quando x é NULL,
então servidor sem evento de designação NÃO tem a 00023 excluída, e vínculo sem categoria NÃO tem
a 00015/00016/00017 excluída.
"""
from datetime import date, timedelta

from . import folha_fichas_cadastro as cadastro

# --- constantes da procedure (conferir com a rotina se mudarem) ----------------------
TIPO_FG_DIREC = "FG DIREC ASSESS"
TIPO_COMISSIONADO = "CARGO COMISSIONADO"
EMPRESAS_COMISSIONADO = (1, 3, 4, 6, 13)
RUBRICA_POR_CATEGORIA = {"00015": "SAUDE", "00016": "GESTAO PUBLICA", "00017": "FINANCAS"}   # só é comparada nessa categoria

ROTULO_TIPO = {None: "sem evento de designação"}


def _u(v):
    """Texto normalizado (maiúsculo, sem espaços nas pontas); vazio = None (NULL do Oracle)."""
    if v is None:
        return None
    s = str(v).strip().upper()
    return s or None


def _dia1(mesano):
    """'2026-11-01' -> '2026-11-01' (a procedure usa TO_DATE(mes_ano) = 1º dia do mês)."""
    return str(mesano)[:7] + "-01"


def _vig_dia(dtini, dtfim, dia):
    """Evento vigente NO DIA (dtini <= dia e (dtfim nulo ou >= dia))."""
    return (not dtini or dtini <= dia) and (not dtfim or dtfim >= dia)


def _dia_antes(iso):
    return (date.fromisoformat(iso[:10]) - timedelta(days=1)).isoformat()


# ------------------------------------------------------------------ hierarquia de setores

class IndiceSetores:
    """HSETOR_ por (setor, empresa) — só para achar a SECRETARIA/ÓRGÃO do servidor (C_ERGON.TPCR_GET_SECRETARIA)."""

    def __init__(self, linhas=()):
        self.por_setor = {}
        for l in linhas:
            self.por_setor.setdefault((_u(l["setor"]), l.get("emp_codigo")), []).append(l)

    def __bool__(self):
        return bool(self.por_setor)

    def _linha(self, setor, emp, dia):
        for l in self.por_setor.get((_u(setor), emp), ()):
            if _vig_dia(l.get("dataini"), l.get("datafim"), dia):
                return l
        return None

    def secretaria(self, setor, emp, dia):
        """Sobe a árvore (setor -> pai -> ...) até achar tiposetor SECRETARIA/ORGAO; None se não achar."""
        atual, vistos = _u(setor), set()
        while atual and atual not in vistos and len(vistos) < 50:
            vistos.add(atual)
            l = self._linha(atual, emp, dia)
            if not l:
                return None
            if _u(l.get("tiposetor")) in ("SECRETARIA", "ORGAO"):
                return l["setor"].strip()
            atual = _u(l.get("paisetor"))
        return None


# ------------------------------------------------------------------ contexto do servidor

def _natureza(e, tipos):
    return cadastro.natureza_principal(e, tipos)


def _setor_func(eventos, emp, dia, dtvac, tipos, prio):
    """PACK_ERGON.GET_SETOR_FUNC (modo com eventos): setor do evento vigente no dia, desempate por
    PRIORIDADE_EXERC desc e DTINI desc; sem evento no dia e com vacância, tenta o dia anterior à vacância."""
    def achar(d):
        cand = [e for e in eventos if e.get("emp_codigo") == emp and _vig_dia(e.get("dtini"), e.get("dtfim"), d)
                and (not tipos or _u(e.get("tipoevento")) in tipos)]
        if not cand:
            return None, False
        # ORDER BY prioridade_exerc DESC, dtini DESC (no Oracle, NULL vem primeiro no DESC); sort estável em 2 passos
        cand.sort(key=lambda e: e.get("dtini") or "", reverse=True)
        cand.sort(key=lambda e: (prio.get(_u(e.get("tipoevento"))) is None, prio.get(_u(e.get("tipoevento"))) or 0), reverse=True)
        return cand[0].get("setor"), True
    setor, achou = achar(dia)
    if not achou and dtvac:
        setor, achou = achar(_dia_antes(dtvac))
    return setor


def contexto_regras(vinc, ev_pessoa, ev_vincant, mesano, tipos=None, prio=None, setores=None, cargos=None):
    """Variáveis da procedure para UM servidor (vinc = linha de ff_cad_vinculos; None se não achou).

    tipoevento: wTipoEvento — só tem valor se existe designação vigente; é o TIPOEVENTO da ÚNICA designação
                (NATUREZA_PRINCIPAL = 'DESIGNACAO') do vínculo anterior (ou do próprio) com DTFIM nulo ou >= 1º dia
                (a procedure relê sem olhar DTINI; se vier 0 ou mais de 1 linha, wFuncao/wTipoEvento ficam NULL)."""
    tipos, prio = tipos or {}, prio or {}
    dia = _dia1(mesano)
    vinc = vinc or {}
    emp = vinc.get("emp_codigo")
    categoria, tipovinc = _u(vinc.get("categoria")), _u(vinc.get("tipovinc"))
    ant = vinc.get("numvincant")
    # wFuncao (GET_FUNCAO_DESIG): designação vigente no 1º dia, no vínculo da própria ficha
    cargos = cargos or {}
    tem_funcao = any(_natureza(e, tipos) == "DESIGNACAO" and _vig_dia(e.get("dtini"), e.get("dtfim"), dia)
                     and (not cargos or cargos.get(str(e.get("cargo") or "").strip()) == "F") for e in (ev_pessoa or ()))
    tipoevento, fonte_desig = None, ev_vincant if ant is not None else ev_pessoa
    if tem_funcao:
        # releitura da procedure: sem filtro de DTINI; exatamente 1 linha, senão a função é descartada
        linhas = [e for e in (fonte_desig or ()) if _natureza(e, tipos) == "DESIGNACAO" and (not e.get("dtfim") or e["dtfim"] >= dia)]
        if len(linhas) == 1:
            tipoevento = _u(linhas[0].get("tipoevento"))
    # wOrgao = NVL(secretaria do setor, empresa)
    orgao, estimado = (str(emp) if emp is not None else None), True
    setor = None
    if setores:
        setor = _setor_func(ev_pessoa or (), emp, dia, vinc.get("dtvac"), tipos, prio)
        sec = setores.secretaria(setor, emp, dia) if setor else None
        orgao, estimado = (sec if sec else (str(emp) if emp is not None else None)), False
    return {"tipoevento": tipoevento, "categoria": categoria, "tipovinc": tipovinc, "emp": emp,
            "orgao": orgao, "orgao_estimado": estimado, "setor": setor}


# ------------------------------------------------------------------ as regras

def _eq(a, b):
    return a is not None and a == b


def _ne(a, b):
    """x <> 'A' do PL/SQL: com x NULL o resultado é DESCONHECIDO (não dispara)."""
    return a is not None and a != b


def exclusoes(c):
    """O que a procedure NÃO compara para o contexto c.
    Devolve (por_rubrica, por_par): {rubrica: motivo} e {(codigo_verba_5, rubrica): motivo}."""
    por_rubrica, por_par = {}, {}
    te, cat, tv, emp, org = c.get("tipoevento"), c.get("categoria"), c.get("tipovinc"), c.get("emp"), c.get("orgao")
    org_txt = f"órgão {org}" + (" (estimado pela empresa — carregue os Setores para apurar a secretaria)" if c.get("orgao_estimado") else "")

    def rub(r, motivo):
        por_rubrica.setdefault(r, motivo)

    def par(v, r, motivo):
        por_par.setdefault((v, r), motivo)

    if _eq(te, TIPO_FG_DIREC):
        for r in ("00021", "00024"):
            rub(r, f"o evento de designação do servidor é {TIPO_FG_DIREC}: nesse tipo a rubrica {r} não é comparada")
    if _ne(te, TIPO_FG_DIREC):
        rub("00023", f"o evento de designação do servidor é {te} (e não {TIPO_FG_DIREC}): a rubrica 00023 só é comparada em {TIPO_FG_DIREC}")
    if _eq(te, TIPO_COMISSIONADO) and emp in EMPRESAS_COMISSIONADO:
        for r in ("00023", "00024"):
            rub(r, f"designação {TIPO_COMISSIONADO} na empresa {emp}: a rubrica {r} não é comparada")
    for r, cat_ok in RUBRICA_POR_CATEGORIA.items():
        if _ne(cat, cat_ok):
            rub(r, f"a rubrica {r} só é comparada para a categoria {cat_ok} (servidor: {cat})")
    if _eq(org, "14") or _eq(cat, "EDUCACAO"):
        par("00066", "00051", f"verba 00066 × rubrica 00051 não é comparada para {org_txt if _eq(org, '14') else 'a categoria EDUCACAO'}")
    if _eq(org, "14") or _eq(cat, "SAUDE"):
        par("00066", "00047", f"verba 00066 × rubrica 00047 não é comparada para {org_txt if _eq(org, '14') else 'a categoria SAUDE'}")
    if _eq(org, "18"):
        for r in ("00341", "00326"):
            par("00141", r, f"verba 00141 × rubrica {r} não é comparada para {org_txt}")
    if _eq(org, "29"):
        for r in ("00341", "00327"):
            par("00141", r, f"verba 00141 × rubrica {r} não é comparada para {org_txt}")
    if _eq(tv, "CONSELHEIRO TUTELAR"):
        for r in ("00326", "00327"):
            par("00141", r, f"verba 00141 × rubrica {r} não é comparada para tipo de vínculo CONSELHEIRO TUTELAR")
    if _eq(org, "14"):
        rub("00463", f"a rubrica 00463 não é comparada para {org_txt}")
    if _eq(org, "18"):
        rub("00408", f"a rubrica 00408 não é comparada para {org_txt}")
    return por_rubrica, por_par


def rotulo_contexto(c):
    """Texto curto com as variáveis que decidiram as regras (para a tela do servidor)."""
    if not c:
        return None
    partes = [f"tipo do evento de designação: {c['tipoevento'] or '— (sem designação)'}",
              f"categoria: {c['categoria'] or '—'}", f"tipo de vínculo: {c['tipovinc'] or '—'}",
              f"empresa: {c['emp'] if c['emp'] is not None else '—'}",
              f"órgão: {c['orgao'] or '—'}" + (" (estimado pela empresa)" if c.get("orgao_estimado") else "")]
    return " · ".join(partes)
