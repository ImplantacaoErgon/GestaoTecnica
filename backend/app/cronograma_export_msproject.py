"""
Botão "Exportar XML (Microsoft Project)" — XML MSPDI que o Project abre com as
MESMAS datas, % e predecessoras do sistema, para o cronograma ser administrado
no Project e voltar pelo "Importar .mpp" (cronograma_mpp.py) sem diferença.

Por que um gerador separado do de cronograma_export_xml.py (que continua
atendendo o ProjectLibre): aquele arquivo grava todas as tarefas como "o mais
breve possível", sem data que as segure. O Project recalcula ao abrir e puxa
para o começo do projeto tudo que não tem predecessora; o % parcial também se
perdia. As exigências dos dois programas são diferentes e até conflitantes.

O Project não "aceita" datas: ele as recalcula de início + duração +
calendário + vínculos + restrição. Por isso `planejar()` refaz essa conta
antes (agenda_project.Agenda) e escolhe, para cada tarefa, o jeito de o
Project chegar exatamente às datas do sistema:

- a data já sai das predecessoras  -> só os vínculos (cascata livre no Project);
- a data é depois do que os vínculos pedem -> "Não iniciar antes de";
- a data é ANTES do que os vínculos permitem -> agendada manualmente, senão o
  Project empurraria a tarefa (o vínculo é mantido);
- duração que não cabe entre as datas no calendário do projeto -> tenta o
  calendário "Sem recessos"; se ainda não couber, valem as DATAS e a duração é
  recalculada por elas.

Aprendido testando no Project 2010 (pt-BR):
- % parcial só é lido com uma <Assignment> do recurso vazio (-65535);
- tarefa concluída ou manual precisa de <CalendarUID> explícito, senão perde
  horas de duração;
- vínculo FF/SF com SUCESSORA de resumo é recusado ("dados inválidos");
- a coluna Predecessoras mostra o nº da linha; por isso o código vai em Texto1
  e as predecessoras por código em Texto2. O id da atividade vai em Texto30 —
  é ele que casa a tarefa na volta, mesmo que nome e código mudem no Project.
"""
import re
from datetime import date, datetime, time, timedelta
from xml.sax.saxutils import escape

from .agenda_project import INICIO_EXPEDIENTE, Agenda, como_data

NAMESPACE = "http://schemas.microsoft.com/project"
LINKTYPE = {"FF": 0, "FS": 1, "SF": 2, "SS": 3}
PRIORIDADE = {"Baixa": 200, "Média": 500, "Alta": 800, "Urgente": 900}
CAMPO_CODIGO, CAMPO_DEPENDE, CAMPO_ID = 188743731, 188743734, 188744016  # Texto1, Texto2, Texto30
CAL_PROJETO, CAL_SEM_RECESSO = 1, 2


def _txt(v):
    limpo = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(v or ""))
    return escape(limpo)


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def _dur(minutos):
    m = int(round(minutos))
    return f"PT{m // 60}H{m % 60}M0S"


def _num(x):
    return f"{float(x or 0):g}"


def ids_resumo(atividades):
    """Quem tem filhas: por atividade_pai_id ou, no cronograma vindo do
    Project (que só tem a hierarquia no código), pelo prefixo do código."""
    codigos = {a.get("codigo_wbs"): a["id"] for a in atividades if a.get("codigo_wbs")}
    pais = {a["atividade_pai_id"] for a in atividades if a.get("atividade_pai_id")}
    for c in codigos:
        mae = c.rpartition(".")[0]
        if mae in codigos:
            pais.add(codigos[mae])
    return pais


def niveis(atividades):
    """OutlineLevel de cada atividade, na ordem recebida. Um código cuja mãe
    não existe (5.2.1 sem 5.2) sobe para debaixo do ancestral que existir:
    o Project recusa saltos de nível."""
    nivel, por_codigo = {}, {}
    for a in atividades:
        c = str(a.get("codigo_wbs") or "")
        mae = c.rpartition(".")[0]
        while mae and mae not in por_codigo:
            mae = mae.rpartition(".")[0]
        nivel[a["id"]] = por_codigo[mae] + 1 if mae else 1
        if c:
            por_codigo[c] = nivel[a["id"]]
    return nivel


def periodo_resumo(a, calculado):
    """(início, término, divergente) de um resumo. O Project calcula o período
    pelas filhas; se o sistema guarda outro (no Project: resumo "agendado
    manualmente"), vale o do sistema, na hora em que as filhas não opinam."""
    ini, fim = calculado
    d_ini, d_fim = como_data(a.get("dtini_prev")), como_data(a.get("dtfim_prev"))
    if not d_ini or not d_fim or d_fim < d_ini or (d_ini, d_fim) == (ini.date(), fim.date()):
        return ini, fim, False
    return (ini if d_ini == ini.date() else datetime.combine(d_ini, INICIO_EXPEDIENTE),
            fim if d_fim == fim.date() else datetime.combine(d_fim, max(fim.time(), INICIO_EXPEDIENTE)), True)


def planejar(projeto, atividades, deps_por_atividade, feriados):
    """{id: {ini, fim, minutos, modo, cal}} das atividades sem filhas.
    modo: 'livre' | 'nao_antes' | 'manual'."""
    horas_dia = float(projeto.get("horas_dia_util") or 8.0)
    ag = {CAL_PROJETO: Agenda(horas_dia, feriados), CAL_SEM_RECESSO: Agenda(horas_dia)}
    por_id = {a["id"]: a for a in atividades}
    resumo = ids_resumo(atividades)
    base = como_data(projeto.get("data_inicio")) or min(
        (como_data(a["dtini_prev"]) for a in atividades if a.get("dtini_prev")), default=date.today())

    # mãe de cada atividade (na mesma regra de niveis()) e folhas de cada resumo
    por_codigo = {str(a["codigo_wbs"]): a["id"] for a in atividades if a.get("codigo_wbs")}
    mae_de, folhas = {}, {}
    for a in atividades:
        c = str(a.get("codigo_wbs") or "").rpartition(".")[0]
        while c and c not in por_codigo:
            c = c.rpartition(".")[0]
        mae_de[a["id"]] = por_codigo.get(c) if c else a.get("atividade_pai_id")
    for a in atividades:
        if a["id"] in resumo:
            continue
        m, vistos = mae_de[a["id"]], set()
        while m and m not in vistos:
            vistos.add(m)
            folhas.setdefault(m, []).append(a["id"])
            m = mae_de.get(m)

    plano, abertos = {}, set()

    def extremos(i):
        """(início, término) já planejados de uma atividade ou resumo."""
        if i not in resumo:
            p = resolver(i)
            return (p["ini"], p["fim"]) if p else None
        ps = [resolver(f) for f in folhas.get(i, [])]
        ps = [p for p in ps if p]
        if not ps:
            return None
        return periodo_resumo(por_id[i], (min(p["ini"] for p in ps), max(p["fim"] for p in ps)))[:2]

    def inicio_pelos_vinculos(i, minutos, agenda):
        """Início mais cedo que o Project aceitaria (vínculos próprios e os
        dos resumos acima, que valem para as filhas). None = sem vínculo."""
        pedidos, dono, vistos = [], i, set()
        while dono and dono not in vistos:
            vistos.add(dono)
            for d in deps_por_atividade.get(dono) or []:
                p = d["predecessora_id"]
                if p not in por_id or (dono in resumo and (d.get("tipo") or "FS") in ("FF", "SF")):
                    continue
                ext = extremos(p)
                if not ext:
                    continue
                tipo, lag = d.get("tipo") or "FS", float(d.get("lag_horas") or 0) * 60
                ref = agenda.somar(ext[1] if tipo in ("FS", "FF") else ext[0], lag)
                pedidos.append(ref if tipo in ("FS", "SS") else agenda.subtrair(ref, minutos))
            dono = mae_de.get(dono)
        if not pedidos:
            return None
        return agenda.proximo_instante(max(pedidos)) if minutos else max(pedidos)

    def resolver(i):
        if i in plano:
            return plano[i]
        if i in abertos:  # ciclo: não deveria existir; não trava a exportação
            return None
        abertos.add(i)
        a = por_id[i]
        d_ini = como_data(a.get("dtini_prev")) or como_data(a.get("dtfim_prev")) or base
        d_fim = max(como_data(a.get("dtfim_prev")) or d_ini, d_ini)
        prazo = a.get("prazo_horas")
        minutos = None if prazo in (None, "") else float(prazo) * 60
        if minutos is not None and minutos <= 0 and d_fim > d_ini:
            minutos = None  # esforço zero com período: valem as datas

        escolha = None
        for cal, agenda in ag.items():
            if minutos is None:
                break
            pelos = inicio_pelos_vinculos(i, minutos, agenda)
            manha = datetime.combine(d_ini, INICIO_EXPEDIENTE)
            tarde = datetime.combine(d_ini, agenda.fim_expediente)
            tentativas = []
            if pelos and pelos.date() == d_ini:
                tentativas.append((pelos, "livre"))
            if pelos and pelos > manha:
                tentativas.append((manha, "manual"))
            else:
                tentativas.append((manha, "nao_antes"))
            if minutos == 0:
                tentativas.append((tarde, "manual" if pelos and pelos > tarde else "nao_antes"))
            for ini, modo in tentativas:
                if minutos and agenda.proximo_instante(ini) != ini:
                    continue  # começa em dia sem expediente neste calendário
                fim = agenda.somar(ini, minutos)
                if fim.date() == d_fim:
                    escolha = dict(ini=ini, fim=fim, minutos=minutos, modo=modo, cal=cal, recalculada=False)
                    break
            if escolha:
                break
        if not escolha:
            # Valem as datas. Se alguma ponta cai em dia sem expediente,
            # só o agendamento manual as mantém.
            cal = CAL_PROJETO if ag[CAL_PROJETO].util(d_ini) and ag[CAL_PROJETO].util(d_fim) else CAL_SEM_RECESSO
            agenda = ag[cal]
            ini = datetime.combine(d_ini, INICIO_EXPEDIENTE)
            fim = datetime.combine(d_fim, agenda.fim_expediente)
            m = agenda.entre(ini, fim)
            pelos = inicio_pelos_vinculos(i, m, agenda)
            fora = not (agenda.util(d_ini) and agenda.util(d_fim))
            modo = "manual" if fora or (pelos and pelos > ini) else "livre" if pelos == ini else "nao_antes"
            escolha = dict(ini=ini, fim=fim, minutos=m, modo=modo, cal=cal,
                           recalculada=minutos is not None)
        abertos.discard(i)
        plano[i] = escolha
        return escolha

    # Predecessoras antes das sucessoras sem estourar a recursão do Python.
    import sys
    limite = sys.getrecursionlimit()
    sys.setrecursionlimit(max(limite, 20 * len(atividades) + 1000))
    try:
        for a in atividades:
            if a["id"] not in resumo:
                resolver(a["id"])
    finally:
        sys.setrecursionlimit(limite)
    return plano


def _calendario(uid, nome, agenda):
    L = ["    <Calendar>", f"      <UID>{uid}</UID>", f"      <Name>{_txt(nome)}</Name>",
         "      <IsBaseCalendar>1</IsBaseCalendar>", "      <BaseCalendarUID>-1</BaseCalendarUID>", "      <WeekDays>"]
    hhmm = lambda m: f"{m // 60:02d}:{m % 60:02d}:00"
    for dia in range(1, 8):
        L += ["        <WeekDay>", f"          <DayType>{dia}</DayType>", f"          <DayWorking>{int(dia not in (1, 7))}</DayWorking>"]
        if dia not in (1, 7):
            L.append("          <WorkingTimes>")
            for a, b in agenda.blocos:
                L += ["            <WorkingTime>", f"              <FromTime>{hhmm(a)}</FromTime>",
                      f"              <ToTime>{hhmm(b)}</ToTime>", "            </WorkingTime>"]
            L.append("          </WorkingTimes>")
        L.append("        </WeekDay>")
    dias = sorted(agenda.sem_expediente)
    for d in dias:
        L += ["        <WeekDay>", "          <DayType>0</DayType>", "          <DayWorking>0</DayWorking>", "          <TimePeriod>",
              f"            <FromDate>{d}T00:00:00</FromDate>", f"            <ToDate>{d}T23:59:00</ToDate>",
              "          </TimePeriod>", "        </WeekDay>"]
    L.append("      </WeekDays>")
    if dias:
        L.append("      <Exceptions>")
        for d in dias:
            L += ["        <Exception>", "          <EnteredByOccurrences>0</EnteredByOccurrences>", "          <TimePeriod>",
                  f"            <FromDate>{d}T00:00:00</FromDate>", f"            <ToDate>{d}T23:59:00</ToDate>",
                  "          </TimePeriod>", "          <Occurrences>1</Occurrences>",
                  f"          <Name>Sem expediente {d.strftime('%d/%m/%Y')}</Name>", "          <Type>1</Type>",
                  "          <DayWorking>0</DayWorking>", "        </Exception>"]
        L.append("      </Exceptions>")
    L.append("    </Calendar>")
    return L


def gerar_xml_bytes(projeto, atividades, marcos, deps_por_atividade, feriados=()):
    """Mesmos argumentos do exportador do ProjectLibre, mais `feriados`: as
    datas sem expediente do Calendário de Feriados do projeto."""
    horas_dia = float(projeto.get("horas_dia_util") or 8.0)
    feriados = {d for d in map(como_data, feriados) if d and d.weekday() < 5}
    plano = planejar(projeto, atividades, deps_por_atividade, feriados)
    resumo, nivel = ids_resumo(atividades), niveis(atividades)
    ag = Agenda(horas_dia, feriados)
    uid = {a["id"]: i for i, a in enumerate(atividades, 1)}
    codigo = {a["id"]: str(a.get("codigo_wbs") or "") for a in atividades}
    inicio = min((p["ini"] for p in plano.values()), default=datetime.combine(date.today(), INICIO_EXPEDIENTE))
    for m in marcos:
        if como_data(m.get("data_prevista")):
            inicio = min(inicio, datetime.combine(como_data(m["data_prevista"]), INICIO_EXPEDIENTE))

    L = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>', f'<Project xmlns="{NAMESPACE}">',
         "  <SaveVersion>14</SaveVersion>", f"  <Name>{_txt(projeto.get('nome'))}</Name>",
         f"  <Title>{_txt(projeto.get('nome'))}</Title>", "  <ScheduleFromStart>1</ScheduleFromStart>",
         f"  <StartDate>{_iso(inicio)}</StartDate>", "  <FYStartDate>1</FYStartDate>",
         "  <CriticalSlackLimit>0</CriticalSlackLimit>", "  <CurrencyDigits>2</CurrencyDigits>",
         "  <CurrencySymbol>R$</CurrencySymbol>", "  <CurrencyCode>BRL</CurrencyCode>",
         f"  <CalendarUID>{CAL_PROJETO}</CalendarUID>", "  <DefaultStartTime>08:00:00</DefaultStartTime>",
         f"  <DefaultFinishTime>{ag.fim_expediente.strftime('%H:%M:%S')}</DefaultFinishTime>",
         f"  <MinutesPerDay>{ag.minutos_dia}</MinutesPerDay>", f"  <MinutesPerWeek>{ag.minutos_dia * 5}</MinutesPerWeek>",
         "  <DaysPerMonth>20</DaysPerMonth>", "  <DefaultTaskType>1</DefaultTaskType>", "  <DurationFormat>7</DurationFormat>",
         "  <WorkFormat>2</WorkFormat>", "  <HonorConstraints>1</HonorConstraints>",
         "  <NewTasksEffortDriven>0</NewTasksEffortDriven>", "  <NewTasksEstimated>0</NewTasksEstimated>",
         "  <SplitsInProgressTasks>0</SplitsInProgressTasks>", "  <NewTasksAreManual>0</NewTasksAreManual>",
         "  <UpdateManuallyScheduledTasksWhenEditingLinks>0</UpdateManuallyScheduledTasksWhenEditingLinks>",
         "  <ExtendedAttributes>"]
    for campo, nome, alias in ((CAMPO_CODIGO, "Text1", "Código"), (CAMPO_DEPENDE, "Text2", "Depende de (código)"),
                               (CAMPO_ID, "Text30", "Id no Gestão Técnica (não alterar)")):
        L += ["    <ExtendedAttribute>", f"      <FieldID>{campo}</FieldID>", f"      <FieldName>{nome}</FieldName>",
              f"      <Alias>{alias}</Alias>", "    </ExtendedAttribute>"]
    L += ["  </ExtendedAttributes>", "  <Calendars>"]
    L += _calendario(CAL_PROJETO, "Calendário do projeto", ag)
    L += _calendario(CAL_SEM_RECESSO, "Sem recessos", Agenda(horas_dia))
    L += ["  </Calendars>", "  <Tasks>"]

    atribuicoes = []

    def extra(campo, valor):
        if valor:
            L.extend(["      <ExtendedAttribute>", f"        <FieldID>{campo}</FieldID>",
                      f"        <Value>{_txt(valor)}</Value>", "      </ExtendedAttribute>"])

    def tarefa(u, nome, cod, nv, p, pct, notas, prioridade, links, texto2, ident, eh_resumo, marco):
        ini, fim, minutos = p["ini"], p["fim"], p["minutos"]
        # já iniciada não precisa: o Início real segura a data
        manual = p["modo"] == "manual" and (pct == 0 or eh_resumo)
        feito = minutos * pct / 100
        L.extend(["    <Task>", f"      <UID>{u}</UID>", f"      <ID>{u}</ID>",
                  f"      <Name>{_txt(' '.join(str(nome or '').split()))}</Name>",
                  "      <Active>1</Active>", f"      <Manual>{int(manual)}</Manual>", "      <Type>1</Type>", "      <IsNull>0</IsNull>"])
        if cod:
            L.append(f"      <WBS>{_txt(cod)}</WBS>")
        L.extend([f"      <OutlineLevel>{nv}</OutlineLevel>", f"      <Priority>{PRIORIDADE.get(prioridade, 500)}</Priority>",
                  f"      <Start>{_iso(ini)}</Start>", f"      <Finish>{_iso(fim)}</Finish>", f"      <Duration>{_dur(minutos)}</Duration>"])
        if manual:
            L.extend([f"      <ManualStart>{_iso(ini)}</ManualStart>", f"      <ManualFinish>{_iso(fim)}</ManualFinish>",
                      f"      <ManualDuration>{_dur(minutos)}</ManualDuration>"])
        L.extend(["      <DurationFormat>7</DurationFormat>", "      <EffortDriven>0</EffortDriven>", "      <Estimated>0</Estimated>",
                  f"      <Milestone>{int(marco)}</Milestone>", f"      <Summary>{int(eh_resumo)}</Summary>",
                  f"      <PercentComplete>{pct}</PercentComplete>"])
        if pct and not eh_resumo:
            L.append(f"      <ActualStart>{_iso(ini)}</ActualStart>")
            if pct >= 100:
                L.append(f"      <ActualFinish>{_iso(fim)}</ActualFinish>")
        L.extend([f"      <ActualDuration>{_dur(feito)}</ActualDuration>",
                  f"      <RemainingDuration>{_dur(minutos - feito)}</RemainingDuration>"])
        # Início segurado: vale também para as em andamento/concluídas, para a
        # data não escorregar se o % for zerado no Project.
        if p["modo"] == "nao_antes" and not eh_resumo:
            L.extend(["      <ConstraintType>4</ConstraintType>", f"      <CalendarUID>{p['cal']}</CalendarUID>",
                      f"      <ConstraintDate>{_iso(ini)}</ConstraintDate>"])
        else:
            explicito = not eh_resumo and (p["cal"] != CAL_PROJETO or pct >= 100 or p["modo"] == "manual")
            L.extend(["      <ConstraintType>0</ConstraintType>", f"      <CalendarUID>{p['cal'] if explicito else -1}</CalendarUID>"])
        if notas:
            L.append(f"      <Notes>{_txt(notas)}</Notes>")
        for pu, tipo, lag in links:
            L.extend(["      <PredecessorLink>", f"        <PredecessorUID>{pu}</PredecessorUID>", f"        <Type>{LINKTYPE.get(tipo, 1)}</Type>",
                      "        <CrossProject>0</CrossProject>", f"        <LinkLag>{int(round(lag * 600))}</LinkLag>",
                      "        <LagFormat>7</LagFormat>", "      </PredecessorLink>"])
        extra(CAMPO_CODIGO, cod)
        extra(CAMPO_DEPENDE, texto2)
        extra(CAMPO_ID, ident)
        L.append("    </Task>")
        if 0 < pct < 100 and minutos and not eh_resumo:
            atribuicoes.append((u, pct, ini, fim, minutos, feito))

    por_folha = {i: p for i, p in plano.items() if p}
    for n, a in enumerate(atividades):
        i, eh_resumo = a["id"], a["id"] in resumo
        pct = int(a.get("percentual_concluido") or 0)
        if eh_resumo:
            abaixo = []
            for b in atividades[n + 1:]:
                if nivel[b["id"]] <= nivel[i]:
                    break
                if b["id"] in por_folha:
                    abaixo.append(por_folha[b["id"]])
            ini = min((p["ini"] for p in abaixo), default=inicio)
            fim = max((p["fim"] for p in abaixo), default=ini)
            ini, fim, divergente = periodo_resumo(a, (ini, fim)) if abaixo else (ini, fim, False)
            p = dict(ini=ini, fim=fim, minutos=ag.entre(ini, fim), modo="manual" if divergente else "livre", cal=CAL_PROJETO)
        else:
            p = plano[i]
        links, texto2 = [], []
        for d in sorted(deps_por_atividade.get(i) or [], key=lambda d: uid.get(d["predecessora_id"], 0)):
            pred, tipo, lag = d["predecessora_id"], d.get("tipo") or "FS", float(d.get("lag_horas") or 0)
            if pred not in uid:
                continue
            texto2.append(f"{codigo[pred]} ({tipo}{f', lag {_num(lag)}h' if lag else ''})")
            if eh_resumo and tipo in ("FF", "SF"):
                continue  # o Project 2010 recusa o arquivo inteiro
            links.append((uid[pred], tipo, lag))
        tarefa(uid[i], a.get("nome"), codigo[i], nivel[i], p, pct, a.get("observacoes"), a.get("prioridade"),
               links, "; ".join(texto2)[:255], i, eh_resumo, not eh_resumo and p["minutos"] == 0)

    for n, m in enumerate(marcos, len(atividades) + 1):
        dia = datetime.combine(como_data(m.get("data_prevista")) or inicio.date(), INICIO_EXPEDIENTE)
        tarefa(n, m.get("nome"), "", 1, dict(ini=dia, fim=dia, minutos=0, modo="nao_antes", cal=CAL_PROJETO),
               100 if m.get("data_real") else 0, m.get("descricao"), None, [], "", f"marco:{m['id']}", False, True)

    L += ["  </Tasks>", "  <Assignments>"]
    for n, (u, pct, ini, fim, minutos, feito) in enumerate(atribuicoes, 1):
        L += ["    <Assignment>", f"      <UID>{n}</UID>", f"      <TaskUID>{u}</TaskUID>", "      <ResourceUID>-65535</ResourceUID>",
              f"      <PercentWorkComplete>{pct}</PercentWorkComplete>", f"      <ActualWork>{_dur(feito)}</ActualWork>",
              f"      <RemainingWork>{_dur(minutos - feito)}</RemainingWork>", f"      <Start>{_iso(ini)}</Start>",
              f"      <Finish>{_iso(fim)}</Finish>", "      <Units>1</Units>", f"      <Work>{_dur(minutos)}</Work>", "    </Assignment>"]
    L += ["  </Assignments>", "</Project>"]
    return "\n".join(L).encode("utf-8")
