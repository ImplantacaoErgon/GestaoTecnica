"""
Botão "Importar .mpp" — carrega no sistema o cronograma administrado no
Microsoft Project, em duas etapas: preview() lê o arquivo e mostra tudo que vai
mudar, sem gravar; confirmar() grava numa única transação.

Leitura do .mpp: o formato é fechado e a única biblioteca madura que o lê é a
MPXJ, em Java. Ela roda aqui como um PROCESSO à parte, que converte .mpp em XML
do Project e termina: fora dos segundos da conversão o servidor não gasta
memória nenhuma com isso. Medido com o cronograma do PCR (437 tarefas, 0,9 MB):
pico de ~95 MB. Como a instância tem 512 MB, a conversão só começa se houver
folga (ver _memoria_livre_mb) e nunca há duas ao mesmo tempo. O mesmo botão
aceita o .xml salvo pelo próprio Project ("Salvar como > Formato XML"), que não
passa pelo Java.

O que o arquivo manda (sempre sobrescreve): nome, código, datas previstas,
esforço (duração), % concluído e predecessoras — inclusive apagar predecessora.
O que o Project não tem fica como está: Etapa, Frente, Prioridade, Tipo,
Master, Entregável, Responsáveis, Item do TR, Descrição, Objetivo, Observações
e datas do FollowUp. Atividade nova herda Etapa e Frente do grupo dela.

Casamento tarefa -> atividade: id gravado em Texto30 por
cronograma_export_msproject.py; na falta dele, nome + código (ver _casar).
"""
import collections
import difflib
import glob
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unicodedata
import uuid
import xml.etree.ElementTree as ET
from datetime import date, datetime

from . import cronograma_export_msproject as exp
from . import db
from .agenda_project import como_data
from .cronograma_import import (
    ImportacaoError, STATUS_EXIGE_RELATO, _carregar_temp, _remover_temp, _salvar_temp, _sql_insert, _sql_update,
    TIPO_KEYWORDS,
)

MEMORIA_MINIMA_MB = 150
TEMPO_LIMITE_S = 240  # o plano do Render tem 0,15 CPU: ~2 s de CPU viram ~15 s
CONCLUIDAS = {"Concluída", "Concluída com atraso", "Concluída com esforço maior", "Concluída com atraso e esforço maior"}
TIPO_LINK = {"0": "FF", "1": "FS", "2": "SF", "3": "SS"}
ASSINATURA_MPP = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_trava_local = threading.Lock()


# ------------------------------------------------------------------ conversão
def _memoria_livre_mb():
    """Folga até o limite do container, ou None fora de um container."""
    try:
        with open("/sys/fs/cgroup/memory.max") as f:
            limite = f.read().strip()
        if limite == "max":
            return None
        with open("/sys/fs/cgroup/memory.current") as f:
            usado = int(f.read())
        with open("/sys/fs/cgroup/memory.stat") as f:
            stat = dict(l.split() for l in f)
        # cache de arquivo o sistema devolve sozinho: não conta como uso
        return (int(limite) - usado + int(stat.get("inactive_file", 0))) / 2**20
    except (OSError, ValueError):
        return None


def _java():
    return os.environ.get("JAVA_BIN") or shutil.which("java")


def _jars():
    pasta = os.environ.get("MPXJ_LIB")
    if not pasta:
        spec = importlib.util.find_spec("mpxj")  # só localiza: importar exigiria o JPype
        pasta = os.path.join(os.path.dirname(spec.origin), "lib") if spec and spec.origin else ""
    return sorted(glob.glob(os.path.join(pasta, "*.jar"))) if pasta else []


class _Trava:
    """Uma conversão por vez em toda a instância (o gunicorn tem 2 processos)."""

    def __enter__(self):
        if not _trava_local.acquire(blocking=False):
            raise ImportacaoError("Já há um .mpp sendo convertido. Tente de novo em um minuto.")
        self.arq = None
        try:
            import fcntl
        except ImportError:  # Windows (desenvolvimento)
            return self
        self.arq = open(os.path.join(tempfile.gettempdir(), "conversao_mpp.lock"), "w")
        try:
            fcntl.flock(self.arq, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.arq.close()
            _trava_local.release()
            raise ImportacaoError("Já há um .mpp sendo convertido. Tente de novo em um minuto.")
        return self

    def __exit__(self, *a):
        if self.arq:
            self.arq.close()
        _trava_local.release()


ALTERNATIVA = ('Enquanto isso, no Project use Arquivo > Salvar como > "Formato XML (*.xml)" e envie o .xml '
               "por este mesmo botão: ele não depende da conversão.")


def converter_mpp(file_bytes):
    """.mpp -> XML do Project (bytes)."""
    java, jars = _java(), _jars()
    if not java or not jars:
        raise ImportacaoError(f"O conversor de .mpp não está instalado neste servidor. {ALTERNATIVA}")
    with _Trava():
        livre = _memoria_livre_mb()
        if livre is not None and livre < MEMORIA_MINIMA_MB:
            raise ImportacaoError(f"O servidor está com pouca memória livre agora ({livre:.0f} MB) para converter o .mpp. "
                                  f"Tente de novo em alguns minutos. {ALTERNATIVA}")
        with tempfile.TemporaryDirectory(prefix="mpp_") as pasta:
            entrada, saida = os.path.join(pasta, "cronograma.mpp"), os.path.join(pasta, "cronograma.xml")
            with open(entrada, "wb") as f:
                f.write(file_bytes)
            cmd = [java, "-Xmx64m", "-Xss512k", "-XX:+UseSerialGC", "-XX:TieredStopAtLevel=1",
                   "-XX:ReservedCodeCacheSize=24m", "-Djava.awt.headless=true",
                   "-cp", os.pathsep.join(jars), "org.mpxj.sample.MpxjConvert", entrada, saida]
            try:
                r = subprocess.run(cmd, capture_output=True, timeout=TEMPO_LIMITE_S)
            except subprocess.TimeoutExpired:
                raise ImportacaoError(f"A conversão do .mpp passou de {TEMPO_LIMITE_S // 60} minutos e foi interrompida. {ALTERNATIVA}")
            if r.returncode != 0 or not os.path.exists(saida):
                print("[cronograma_mpp] conversão falhou:", (r.stdout + r.stderr).decode("utf-8", "replace")[-2000:], flush=True)
                raise ImportacaoError(f"Não consegui ler este .mpp (arquivo protegido por senha, corrompido ou de versão desconhecida). {ALTERNATIVA}")
            with open(saida, "rb") as f:
                return f.read()


# -------------------------------------------------------------------- leitura
def _horas(duracao):
    m = re.fullmatch(r"(-?)P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?", duracao or "")
    if not m:
        return 0.0
    h = int(m[2] or 0) * 24 + int(m[3] or 0) + int(m[4] or 0) / 60 + float(m[5] or 0) / 3600
    return round(-h if m[1] else h, 2)


def ler_xml(xml_bytes):
    """XML do Project -> {tarefas, sem_expediente, avisos}. As tarefas saem na
    ordem do arquivo, com o uid da tarefa-mãe pelo recuo (OutlineLevel)."""
    if b"<!DOCTYPE" in xml_bytes[:4096] or b"<!ENTITY" in xml_bytes:
        raise ImportacaoError("Este XML não é um arquivo salvo pelo Microsoft Project.")
    try:
        raiz = ET.fromstring(xml_bytes)
    except ET.ParseError as e:
        raise ImportacaoError(f"O XML está incompleto ou corrompido: {e}")
    for el in raiz.iter():
        el.tag = el.tag.rpartition("}")[2]
    if raiz.tag != "Project" or raiz.find("Tasks") is None:
        raise ImportacaoError("Este XML não é um cronograma do Microsoft Project.")

    avisos, tarefas, pilha, fora = [], [], [], set()
    horas_dia = int(raiz.findtext("MinutesPerDay") or 480) / 60
    for t in raiz.find("Tasks"):
        uid, nome = t.findtext("UID"), " ".join((t.findtext("Name") or "").split())
        nivel = int(t.findtext("OutlineLevel") or 0)
        if uid == "0" or nivel == 0 or t.findtext("IsNull") == "1":
            continue
        if t.findtext("Active") == "0" or not nome:
            fora.add(uid)
            avisos.append(f"Linha {t.findtext('ID')} ({nome or 'sem nome'}): tarefa {'inativa' if nome else 'sem nome'} no Project, não será carregada.")
            continue
        while pilha and pilha[-1][0] >= nivel:
            pilha.pop()
        extras = {e.findtext("FieldID"): (e.findtext("Value") or "").strip() for e in t.findall("ExtendedAttribute")}
        links = []
        for l in t.findall("PredecessorLink"):
            if l.findtext("CrossProject") == "1":
                avisos.append(f"Linha {t.findtext('ID')} ({nome}): predecessora de outro arquivo do Project, ignorada.")
                continue
            formato, lag = int(l.findtext("LagFormat") or 7), float(l.findtext("LinkLag") or 0)
            horas = round(lag / 600, 2)
            if lag and formato in (4, 6, 8, 10, 12, 19, 20):
                # decorrido (dias corridos) ou %: o sistema só tem folga em horas úteis
                horas = 0.0 if formato in (19, 20) else round(lag / 14400 * horas_dia, 2)
                avisos.append(f"Linha {t.findtext('ID')} ({nome}): a folga da predecessora está em {'%' if formato in (19, 20) else 'dias corridos'}, "
                              f"que o sistema não tem. Será gravada como {horas:g} h.")
            links.append({"uid": l.findtext("PredecessorUID"), "tipo": TIPO_LINK.get(l.findtext("Type") or "1", "FS"), "lag": horas})
        dia = lambda campo: como_data(t.findtext(campo))
        tarefas.append({
            "uid": uid, "linha": int(t.findtext("ID") or 0), "nome": nome, "nivel": nivel,
            "mae": pilha[-1][1] if pilha else None, "resumo": t.findtext("Summary") == "1",
            "codigo": extras.get(str(exp.CAMPO_CODIGO), ""), "edt": (t.findtext("WBS") or "").strip(),
            "id": extras.get(str(exp.CAMPO_ID), ""),
            "ini": dia("Start"), "fim": dia("Finish"), "horas": _horas(t.findtext("Duration")),
            "pct": int(round(float(t.findtext("PercentComplete") or 0))),
            "ini_real": dia("ActualStart"), "fim_real": dia("ActualFinish"),
            "notas": (t.findtext("Notes") or "").strip(), "links": links,
        })
        pilha.append((nivel, uid))
    if not tarefas:
        raise ImportacaoError("O arquivo não tem nenhuma tarefa.")
    uids = {t["uid"] for t in tarefas}
    for t in tarefas:
        for l in [l for l in t["links"] if l["uid"] not in uids]:
            avisos.append(f"Linha {t['linha']} ({t['nome']}): a predecessora ficou fora da carga, vínculo não incluído.")
        t["links"] = [l for l in t["links"] if l["uid"] in uids]

    sem_expediente = set()
    padrao = raiz.findtext("CalendarUID")
    for cal in raiz.iter("Calendar"):
        if cal.findtext("UID") != padrao:
            continue
        for ex in cal.iter("Exception"):
            # só recessos simples (de/até); regra recorrente não é uma lista de dias
            if ex.findtext("DayWorking") == "1" or (ex.findtext("Type") or "1") != "1":
                continue
            a, b = como_data(ex.findtext("TimePeriod/FromDate")), como_data(ex.findtext("TimePeriod/ToDate"))
            if a and b and (b - a).days <= 366:
                sem_expediente |= {date.fromordinal(n) for n in range(a.toordinal(), b.toordinal() + 1)}
    return {"tarefas": tarefas, "avisos": avisos,
            "sem_expediente": sorted(d for d in sem_expediente if d.weekday() < 5)}


# ----------------------------------------------------------------- casamento
def _norm(s, sem_numero=False):
    s = unicodedata.normalize("NFKD", str(s or "").lower()).encode("ascii", "ignore").decode()
    if sem_numero:
        s = re.sub(r"^\s*[\d.]+\s*[-.]*\s*", "", s)
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def _casar(tarefas, atividades):
    """uid -> atividade do sistema. Do critério mais seguro para o menos; só
    casa por nome quando não há dúvida de quem é quem."""
    livres, par = {a["id"]: a for a in atividades}, {}

    def ligar(t, a):
        par[t["uid"]] = a
        del livres[a["id"]]

    for t in tarefas:
        if t["id"] in livres:
            ligar(t, livres[t["id"]])

    def por_chave(ch_t, ch_a, so_unico):
        grupos = collections.defaultdict(lambda: ([], []))
        for t in tarefas:
            if t["uid"] not in par and ch_t(t):
                grupos[ch_t(t)][0].append(t)
        for a in livres.values():
            if ch_a(a):
                grupos[ch_a(a)][1].append(a)
        for ts, ats in grupos.values():
            if ts and ats and (not so_unico or len(ts) == len(ats) == 1):
                for t, a in zip(ts, ats):
                    ligar(t, a)

    cod_a, cod_t = lambda a: a.get("codigo_wbs") or "", lambda t: t["codigo"] or t["edt"]
    por_chave(lambda t: (cod_t(t), _norm(t["nome"])), lambda a: (cod_a(a), _norm(a["nome"])), False)
    por_chave(lambda t: _norm(t["nome"]), lambda a: _norm(a["nome"]), True)
    por_chave(lambda t: _norm(t["nome"], True), lambda a: _norm(a["nome"], True), True)
    semelhanca = lambda t, a: difflib.SequenceMatcher(None, _norm(t["nome"], True), _norm(a["nome"], True)).ratio()
    por_cod = {cod_a(a): a for a in livres.values() if cod_a(a)}
    for t in tarefas:
        a = por_cod.get(cod_t(t))
        if t["uid"] not in par and a and a["id"] in livres and semelhanca(t, a) >= 0.5:
            ligar(t, a)
    for t in tarefas:
        if t["uid"] in par:
            continue
        a = max(livres.values(), key=lambda a: semelhanca(t, a), default=None)
        if a and semelhanca(t, a) >= 0.85:
            ligar(t, a)
    return par, list(livres.values())


def _definir_codigos(tarefas, par, ajustar, avisos):
    """Código final de cada tarefa. O sistema monta os grupos pelo CÓDIGO e o
    Project pelo RECUO; quando os dois discordam (tarefa 91 recuada dentro da
    90), `ajustar` faz o código seguir o recuo: mantém o que o sistema já usa,
    se servir, ou pega o próximo livre do grupo."""
    digitados = {t["codigo"] for t in tarefas if t["codigo"]}
    do_sistema = {a.get("codigo_wbs") for a in par.values() if a.get("codigo_wbs")}
    usados, final, trocas = set(), {}, []
    for t in tarefas:
        grupo = final.get(t["mae"], "") if t["mae"] else ""
        cabe = lambda c: bool(c) and c not in usados and c.rpartition(".")[0] == grupo and re.fullmatch(r"[0-9A-Za-z]+(\.[0-9A-Za-z]+)*", c)
        atual = (par.get(t["uid"]) or {}).get("codigo_wbs") or ""
        bruto = t["codigo"] or (t["edt"] if t["edt"] not in digitados else "")
        if ajustar:
            escolhido = bruto if cabe(bruto) else atual if cabe(atual) else ""
        else:
            escolhido = bruto if bruto and bruto not in usados else ""
        if not escolhido:
            n = 1
            livre = lambda c: c not in usados and c not in digitados and c not in do_sistema
            while not livre(f"{grupo}.{n}".lstrip(".")):
                n += 1
            escolhido = f"{grupo}.{n}".lstrip(".")
            if not ajustar and bruto:
                avisos.append(f"Linha {t['linha']} ({t['nome']}): o código {bruto} já é de outra tarefa. Será gravada como {escolhido}.")
        usados.add(escolhido)
        final[t["uid"]] = escolhido
        if ajustar and t["codigo"] and escolhido != t["codigo"]:
            trocas.append({"linha": t["linha"], "nome": t["nome"], "de": t["codigo"], "para": escolhido})
    return final, trocas


# ---------------------------------------------------------------------- plano
def _estado_atual(projeto_id):
    projeto = db.fetch_one(f"SELECT * FROM projetos WHERE id = {db.q(projeto_id)}")
    if not projeto:
        raise ImportacaoError("Projeto não encontrado.")
    atividades = db.fetch_all(
        "SELECT id, codigo_wbs, nome, atividade_pai_id, etapa_id, frente_trabalho_id, status, prioridade, prazo_horas, "
        "dtini_prev, dtfim_prev, dtini_real, dtfim_real, percentual_concluido "
        f"FROM atividades WHERE projeto_id = {db.q(projeto_id)} "
        "ORDER BY codigo_wbs_chave_ordenacao(codigo_wbs) NULLS LAST, nome")
    deps = db.fetch_all(
        "SELECT d.atividade_id, d.predecessora_id, d.tipo, d.lag_horas FROM atividade_dependencia d "
        f"JOIN atividades a ON a.id = d.atividade_id WHERE a.projeto_id = {db.q(projeto_id)} "
        "ORDER BY d.atividade_id, d.predecessora_id")
    feriados = db.fetch_all(f"SELECT data, util FROM calendario_util WHERE projeto_id = {db.q(projeto_id)} ORDER BY data")
    por_atividade = collections.defaultdict(list)
    for d in deps:
        por_atividade[d["atividade_id"]].append(d)
    assinatura = hashlib.sha256(json.dumps([atividades, deps, feriados], default=str).encode()).hexdigest()
    return projeto, atividades, por_atividade, feriados, assinatura


def _br(v):
    d = como_data(v)
    return d.strftime("%d/%m/%Y") if d else "—"


def _txt_deps(deps):
    """{(codigo): (tipo, lag)} -> '3.1 (FS); 3.2 (SS, lag 8h)'"""
    return "; ".join(f"{c} ({t}{f', lag {lag:g}h' if lag else ''})" for c, (t, lag) in sorted(deps.items())) or "—"


def _tipo_por_nome(nome, tipos):
    alvo = f" {nome.lower()} "
    for tipo, palavras in TIPO_KEYWORDS:
        if any(p in alvo for p in palavras):
            return tipos.get(tipo)
    return None


def _planejar(projeto_id, leitura, ajustar_codigos):
    projeto, atividades, deps, feriados, assinatura = _estado_atual(projeto_id)
    tarefas, avisos = leitura["tarefas"], list(leitura["avisos"])
    par, faltantes = _casar(tarefas, [a for a in atividades])
    # marcos do sistema viajam no XML como tarefas; não viram atividade na volta
    for t in [t for t in tarefas if t["id"].startswith("marco:")]:
        avisos.append(f"Linha {t['linha']} ({t['nome']}): é um Marco do sistema, mantido como está. Para mudar a data, use a tela de Marcos.")
    marcos = {t["uid"] for t in tarefas if t["id"].startswith("marco:")}
    tarefas = [t for t in tarefas if t["uid"] not in marcos]
    codigo, trocas = _definir_codigos(tarefas, par, ajustar_codigos, avisos)

    # O que o exportador gravaria hoje: se o arquivo traz exatamente isso, a
    # duração não foi mexida no Project e o esforço do sistema fica como está.
    dias_uteis = [f["data"] for f in feriados if not f["util"]]
    exportado = exp.planejar(projeto, atividades, deps, {como_data(d) for d in dias_uteis}) if atividades else {}

    novo_id = {t["uid"]: par[t["uid"]]["id"] if t["uid"] in par else str(uuid.uuid4()) for t in tarefas}
    por_uid = {t["uid"]: t for t in tarefas}
    cod_final = {novo_id[u]: c for u, c in codigo.items()}
    cod_sistema = {a["id"]: a.get("codigo_wbs") or a["nome"] for a in atividades}
    usa_pai = any(a.get("atividade_pai_id") for a in atividades)
    tipos = {r["nome"]: r["id"] for r in db.fetch_all("SELECT id, nome FROM tipos_atividade_elementar")}
    hoje = date.today()
    sql, mudancas, novas, grupo_de = [], [], [], {}

    def grupo(t):
        """Etapa/Frente de uma tarefa nova: da mãe, ou da 1ª atividade conhecida abaixo ou ao lado dela."""
        if t["mae"] in grupo_de and any(grupo_de[t["mae"]]):
            return grupo_de[t["mae"]]
        i = tarefas.index(t)
        for v in tarefas[i + 1:] + tarefas[:i][::-1]:
            if v["uid"] in par and (v["mae"] in (t["uid"], t["mae"])):
                return par[v["uid"]].get("etapa_id"), par[v["uid"]].get("frente_trabalho_id")
        return None, None

    for t in tarefas:
        a = par.get(t["uid"])
        fim = max(t["fim"], t["ini"]) if t["fim"] and t["ini"] else t["fim"] or t["ini"]
        ini = t["ini"] or fim
        campos = {"nome": t["nome"][:250], "codigo_wbs": codigo[t["uid"]],
                  "dtini_prev": ini and ini.isoformat(), "dtfim_prev": fim and fim.isoformat(),
                  "prazo_horas": None if t["resumo"] else t["horas"], "percentual_concluido": min(100, max(0, t["pct"]))}
        pct = campos["percentual_concluido"]
        if usa_pai:
            campos["atividade_pai_id"] = novo_id.get(t["mae"])

        def reais():
            fim_real = t["fim_real"] or fim
            if fim_real and fim_real > hoje:
                avisos.append(f"{codigo[t['uid']]} ({t['nome']}): está 100% no Project, mas termina em {_br(fim_real)}. O Fim real ficará em branco.")
                fim_real = None
            ini_real = t["ini_real"] or ini
            if ini_real and ini_real > (fim_real or hoje):
                ini_real = fim_real
            return ini_real and ini_real.isoformat(), fim_real and fim_real.isoformat()

        if a:
            grupo_de[t["uid"]] = (a.get("etapa_id"), a.get("frente_trabalho_id"))
            if " ".join(str(a["nome"]).split())[:250] == campos["nome"]:
                campos["nome"] = a["nome"]
            mesmas_datas = (como_data(a["dtini_prev"]), como_data(a["dtfim_prev"])) == (ini, fim)
            ex = exportado.get(a["id"])
            if ex and mesmas_datas and not t["resumo"] and abs(ex["minutos"] / 60 - t["horas"]) < 0.02:
                campos["prazo_horas"] = a["prazo_horas"]
            if pct == 100:
                if a["status"] not in CONCLUIDAS:
                    campos["status"] = "Concluída"
                if a["percentual_concluido"] != 100 or not mesmas_datas:
                    campos["dtini_real"], campos["dtfim_real"] = reais()
            else:
                if a["status"] in CONCLUIDAS:
                    campos["dtfim_real"] = None
                    campos["status"] = "Em andamento" if pct else "Não iniciada"
                elif pct != a["percentual_concluido"] and a["status"] not in ("Bloqueada", "Cancelada"):
                    campos["status"] = "Em andamento" if pct else "Não iniciada"

            def igual(c):
                x, y = a.get(c), campos[c]
                if c == "prazo_horas" and x is not None and y is not None:
                    return abs(float(x) - float(y)) < 0.02
                return (como_data(x) == como_data(y)) if c.startswith("dt") else x == y
            campos = {c: v for c, v in campos.items() if not igual(c)}
        else:
            campos["status"] = "Concluída" if pct == 100 else "Em andamento" if pct else "Não iniciada"
            if pct == 100:
                campos["dtini_real"], campos["dtfim_real"] = reais()
            campos["etapa_id"], campos["frente_trabalho_id"] = grupo_de[t["uid"]] = grupo(t)
            if not t["resumo"]:
                campos["tipo_atividade_elementar_id"] = _tipo_por_nome(t["nome"], tipos)
            campos["observacoes"] = t["notas"] or None
            novas.append({"linha": t["linha"], "codigo": codigo[t["uid"]], "nome": t["nome"], "ini": _br(ini), "fim": _br(fim),
                          "pct": pct, "frente_id": campos["frente_trabalho_id"], "uid": t["uid"]})

        # predecessoras: o arquivo é a lista completa
        i = novo_id[t["uid"]]
        antes = {d["predecessora_id"]: (d["tipo"], round(float(d["lag_horas"] or 0), 2)) for d in deps.get(i, [])}
        depois = {}
        for l in t["links"]:
            if l["uid"] in marcos:
                continue
            depois[novo_id[l["uid"]]] = (l["tipo"], l["lag"])
        if t["resumo"]:  # o exportador não consegue mandar estas ao Project: a falta delas não é uma exclusão
            for p, (tipo, lag) in antes.items():
                if tipo in ("FF", "SF") and p not in depois:
                    depois[p] = (tipo, lag)

        if a and campos:
            sql.append(_sql_update("atividades", i, campos))
        elif not a:
            sql.append(_sql_insert("atividades", {"id": i, "projeto_id": projeto_id, "prioridade": "Média", **campos}))
        if campos.get("status") in STATUS_EXIGE_RELATO:
            sql.append(_sql_insert("atividade_relato", {
                "id": str(uuid.uuid4()), "atividade_id": i, "autor_nome": "Importação do Microsoft Project",
                "texto": f"{pct}% concluída, conforme o arquivo do Project importado em {hoje.strftime('%d/%m/%Y')}."}))
        t["_deps"] = (i, antes, depois)

        if a:
            rotulos = [("Código", "codigo_wbs", str), ("Nome", "nome", str), ("Início", "dtini_prev", _br), ("Fim", "dtfim_prev", _br),
                       ("Esforço (h)", "prazo_horas", lambda v: "—" if v is None else f"{float(v):g}"),
                       ("% concluído", "percentual_concluido", lambda v: f"{v}%"), ("Status", "status", str),
                       ("Início real", "dtini_real", _br), ("Fim real", "dtfim_real", _br)]
            difs = [{"campo": r, "de": f(a[c]) if a[c] is not None else "—", "para": f(campos[c]) if campos[c] is not None else "—"}
                    for r, c, f in rotulos if c in campos]
            if antes != depois:
                nome_ant = {cod_sistema.get(p, "?"): v for p, v in antes.items()}
                nome_dep = {cod_final[p] if p in cod_final else cod_sistema.get(p, "?"): v for p, v in depois.items()}
                difs.append({"campo": "Predecessoras", "de": _txt_deps(nome_ant), "para": _txt_deps(nome_dep)})
            if difs:
                mudancas.append({"linha": t["linha"], "codigo": codigo[t["uid"]], "nome": t["nome"], "difs": difs})

    # depois de todas as atividades existirem
    total_deps = 0
    for t in tarefas:
        i, antes, depois = t["_deps"]
        total_deps += len(depois)
        for p in antes.keys() - depois.keys():
            sql.append(f"DELETE FROM atividade_dependencia WHERE atividade_id={db.q(i)} AND predecessora_id={db.q(p)};")
        for p, (tipo, lag) in depois.items():
            if antes.get(p) != (tipo, lag):
                sql.append("INSERT INTO atividade_dependencia (atividade_id, predecessora_id, tipo, lag_horas) VALUES "
                           f"({db.q(i)}, {db.q(p)}, {db.q(tipo)}, {db.q(lag)}) ON CONFLICT (atividade_id, predecessora_id) "
                           "DO UPDATE SET tipo=EXCLUDED.tipo, lag_horas=EXCLUDED.lag_horas;")

    codigos_arquivo = set(codigo.values())
    for a in faltantes:
        if a.get("codigo_wbs") in codigos_arquivo:
            avisos.append(f"O código {a['codigo_wbs']} também é de \"{a['nome']}\", que está no sistema e não está no arquivo. "
                          "Se ela não for removida, as duas ficarão com o mesmo código.")
    conhecidos = {como_data(f["data"]) for f in feriados}
    return {
        "sql": sql, "assinatura": assinatura, "projeto": projeto, "mudancas": mudancas, "novas": novas, "trocas": trocas,
        "faltantes": faltantes, "avisos": avisos, "total_tarefas": len(tarefas), "total_deps": total_deps,
        "recessos": [d for d in leitura["sem_expediente"] if d not in conhecidos],
    }


def _vinculadas(ids):
    """Atividades com registros de outros módulos: não são removidas por aqui.
    {id: 'motivo'}"""
    if not ids:
        return {}
    lista = ", ".join(db.q(i) for i in ids)
    tabelas = [("faturas", "fatura"), ("itens_migracao", "item de migração"), ("rubricas", "rubrica"), ("ciclos_migracao", "ciclo de migração"),
               ("atividade_horas_dia", "horas apontadas"), ("pendencias", "pendência")]
    uniao = " UNION ALL ".join(f"SELECT DISTINCT atividade_id, {db.q(r)}::text AS motivo FROM {tb} WHERE atividade_id IN ({lista})" for tb, r in tabelas)
    out = collections.defaultdict(list)
    for r in db.fetch_all(uniao):
        out[r["atividade_id"]].append(r["motivo"])
    return {i: ", ".join(m) for i, m in out.items()}


def preview(projeto_id, file_bytes, filename, ajustar_codigos=True):
    if file_bytes[:8] == ASSINATURA_MPP:
        xml = converter_mpp(file_bytes)
    elif file_bytes.lstrip(b"\xef\xbb\xbf \r\n\t")[:1] == b"<":
        xml = file_bytes
    else:
        raise ImportacaoError("Envie o arquivo .mpp do Microsoft Project (ou o .xml salvo por ele).")
    token = uuid.uuid4().hex
    _salvar_temp(token, projeto_id, xml, filename)
    return _montar_previa(token, projeto_id, xml, filename, ajustar_codigos)


def refazer_previa(token, projeto_id, ajustar_codigos):
    """Mesma leitura, outra opção de códigos — sem converter o .mpp de novo."""
    xml, meta = _abrir(token, projeto_id)
    return _montar_previa(token, projeto_id, xml, meta.get("filename"), ajustar_codigos)


def _abrir(token, projeto_id):
    temp = _carregar_temp(token) if re.fullmatch(r"[0-9a-f]{32}", token or "") else None
    if not temp:
        raise ImportacaoError("Essa prévia expirou ou já foi carregada. Envie o arquivo de novo.")
    if temp[1].get("projeto_id") != projeto_id:
        raise ImportacaoError("O projeto selecionado não é o da prévia. Envie o arquivo de novo.")
    return temp


def _montar_previa(token, projeto_id, xml, filename, ajustar_codigos):
    p = _planejar(projeto_id, ler_xml(xml), ajustar_codigos)
    frentes = {r["id"]: r["nome"] for r in db.fetch_all(f"SELECT id, nome FROM frentes_trabalho WHERE projeto_id = {db.q(projeto_id)}")}
    presas = _vinculadas([a["id"] for a in p["faltantes"]])
    por_campo = collections.Counter(d["campo"] for m in p["mudancas"] for d in m["difs"])
    return {
        "token": token, "assinatura": p["assinatura"], "arquivo": filename, "ajustar_codigos": ajustar_codigos,
        "resumo": {"tarefas": p["total_tarefas"], "predecessoras": p["total_deps"], "novas": len(p["novas"]), "alteradas": len(p["mudancas"]),
                   "iguais": p["total_tarefas"] - len(p["novas"]) - len(p["mudancas"]), "fora_do_arquivo": len(p["faltantes"]), "por_campo": por_campo},
        "mudancas": p["mudancas"], "trocas_codigo": p["trocas"], "avisos": p["avisos"],
        "novas": [{**{k: v for k, v in n.items() if k not in ("uid", "frente_id")}, "frente": frentes.get(n["frente_id"])} for n in p["novas"]],
        "fora_do_arquivo": [{"codigo": a.get("codigo_wbs"), "nome": a["nome"], "preso_por": presas.get(a["id"])} for a in p["faltantes"]],
        "recessos": [_br(d) for d in p["recessos"]],
    }


def confirmar(token, projeto_id, assinatura, ajustar_codigos=True, remover_fora=False, incluir_recessos=False, antes_de_gravar=None):
    """`antes_de_gravar`: chamada depois de todas as validações e antes da
    gravação (a rota usa para gerar a versão do cronograma)."""
    xml, _ = _abrir(token, projeto_id)
    p = _planejar(projeto_id, ler_xml(xml), ajustar_codigos)
    if p["assinatura"] != assinatura:
        raise ImportacaoError("O cronograma mudou no sistema depois desta prévia. Envie o arquivo de novo para conferir antes de carregar.")
    sql = p["sql"]
    removidas, mantidas = 0, 0
    if remover_fora:
        presas = _vinculadas([a["id"] for a in p["faltantes"]])
        soltas = [a["id"] for a in p["faltantes"] if a["id"] not in presas]
        removidas, mantidas = len(soltas), len(presas)
        if soltas:
            lista = ", ".join(db.q(i) for i in soltas)
            # solta as filhas antes: a FK da hierarquia apaga em cascata
            sql = sql + [f"UPDATE atividades SET atividade_pai_id = NULL WHERE atividade_pai_id IN ({lista}) AND id NOT IN ({lista});",
                         f"DELETE FROM atividades WHERE id IN ({lista});"]
    if incluir_recessos:
        sql = sql + [f"INSERT INTO calendario_util (projeto_id, data, util, descricao) VALUES ({db.q(projeto_id)}, {db.q(d.isoformat())}, FALSE, "
                     "'Sem expediente (calendário do Project)') ON CONFLICT (projeto_id, data) DO NOTHING;" for d in p["recessos"]]
    if antes_de_gravar:
        antes_de_gravar()
    if sql:
        db.execute("BEGIN;\n" + "\n".join(sql) + "\nCOMMIT", timeout=300)
    _remover_temp(token)
    return {"novas": len(p["novas"]), "alteradas": len(p["mudancas"]), "removidas": removidas, "nao_removidas": mantidas,
            "recessos_incluidos": len(p["recessos"]) if incluir_recessos else 0, "total_tarefas": p["total_tarefas"],
            "avisos": p["avisos"]}
