"""
180ª rodada — pedido do usuário (verbatim): "nessa aba criar um botão para
geração de um documento em PDF das pendências com a última ocorrência,
ordenar pela prioridade de urgente para baixo na sequencia os mais atrasos".

PDF determinístico (sem IA) da aba Pendências:
- respeita os mesmos filtros da tela (frente, status, prioridade, só
  atrasadas, busca) — o front manda os valores atuais como query string;
- ordem: prioridade (Urgente → Alta → Média → Baixa) e, dentro de cada
  prioridade, as mais atrasadas primeiro (maior nº de dias além da data
  limite); as não atrasadas vêm depois, por data limite mais próxima;
- "última ocorrência" = o evento mais recente do 🛡️ Histórico da pendência
  (log_auditoria, o mesmo que o modal da pendência mostra): data/hora,
  usuário e a descrição do que mudou.

Mesmo padrão de dashboard_pdf.py: gerado na hora, nada persistido, ReportLab
puro, estilos reaproveitados de relatorio_pdf._estilos().
"""
from datetime import date, datetime
from io import BytesIO
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import cm
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, HRFlowable, Table, TableStyle

from . import db, relatorio_pdf

ORDEM_PRIORIDADE = ["Urgente", "Alta", "Média", "Baixa"]
STATUS_VALIDOS = ["Aberta", "Em andamento", "Resolvida", "Cancelada"]

# Mesmos tokens de cor da tela (pill() / PRIORIDADE_COLOR / PENDENCIA_STATUS_COR
# em frontend/index.html) — valores hex copiados de dashboard_pdf._TOKEN_*.
_FG = {"ok": "#1f7a4d", "warn": "#a15c0d", "danger": "#ab2f2f", "accent": "#2f5f8a", "faint": "#5c6670"}
_COR_PRIORIDADE = {"Urgente": "danger", "Alta": "warn", "Média": "accent", "Baixa": "faint"}
_COR_STATUS = {"Aberta": "warn", "Em andamento": "accent", "Resolvida": "ok", "Cancelada": "faint"}

_MARGEM = 1.5 * cm
_LARGURA_UTIL = landscape(A4)[0] - 2 * _MARGEM


def coletar(projeto_id, frente_id=None, status=None, prioridade=None, so_atrasadas=False, busca=None):
    where = [f"p.projeto_id = {db.q(projeto_id)}"]
    if frente_id:
        where.append(f"p.frente_trabalho_id = {db.q(frente_id)}")
    if status in STATUS_VALIDOS:
        where.append(f"p.status = {db.q(status)}")
    if prioridade in ORDEM_PRIORIDADE:
        where.append(f"p.prioridade = {db.q(prioridade)}")
    if so_atrasadas:
        where.append("p.status NOT IN ('Resolvida','Cancelada') AND p.data_limite < CURRENT_DATE")
    if busca:
        like = db.q(f"%{busca}%")
        where.append(f"(p.codigo ILIKE {like} OR p.titulo ILIKE {like} OR p.descricao ILIKE {like})")

    ordem_prio = ", ".join(db.q(p) for p in ORDEM_PRIORIDADE)
    pendencias = db.fetch_all(f"""
        SELECT p.id, p.codigo, p.titulo, p.descricao, p.status::text AS status, p.prioridade::text AS prioridade,
               p.data_limite, p.data_prevista,
               f.nome AS frente_nome,
               a.nome AS atividade_nome, a.codigo_wbs AS atividade_codigo_wbs,
               rc.nome AS responsavel_consultoria_nome, rcli.nome AS responsavel_cliente_nome,
               (p.status NOT IN ('Resolvida','Cancelada') AND p.data_limite < CURRENT_DATE) AS atrasada,
               CASE WHEN p.status NOT IN ('Resolvida','Cancelada') AND p.data_limite < CURRENT_DATE
                    THEN CURRENT_DATE - p.data_limite ELSE 0 END AS dias_atraso,
               ult.quando AS ultima_ocorrencia_em, ult.usuario AS ultima_ocorrencia_usuario,
               ult.descricao AS ultima_ocorrencia_descricao
        FROM pendencias p
        JOIN frentes_trabalho f ON f.id = p.frente_trabalho_id
        LEFT JOIN atividades a ON a.id = p.atividade_id
        LEFT JOIN recursos rc ON rc.id = p.responsavel_consultoria_id
        LEFT JOIN recursos rcli ON rcli.id = p.responsavel_cliente_id
        LEFT JOIN LATERAL (
            SELECT to_char(l.criado_em AT TIME ZONE 'America/Sao_Paulo', 'DD/MM/YYYY HH24:MI') AS quando,
                   COALESCE(l.usuario_nome, l.usuario_email) AS usuario,
                   l.descricao
            FROM log_auditoria l
            WHERE l.entidade = 'pendencias' AND l.entidade_id = p.id::text
            ORDER BY l.criado_em DESC, l.id DESC
            LIMIT 1
        ) ult ON true
        WHERE {" AND ".join(where)}
        ORDER BY array_position(ARRAY[{ordem_prio}]::text[], p.prioridade::text),
                 (p.status NOT IN ('Resolvida','Cancelada') AND p.data_limite < CURRENT_DATE) DESC,
                 (p.status IN ('Resolvida','Cancelada')) ASC,
                 p.data_limite ASC, p.codigo ASC
    """)
    projeto = db.fetch_one(f"SELECT nome, cliente FROM projetos WHERE id = {db.q(projeto_id)}") or {}
    frente_nome = None
    if frente_id:
        fr = db.fetch_one(f"SELECT nome FROM frentes_trabalho WHERE id = {db.q(frente_id)}")
        frente_nome = (fr or {}).get("nome")
    filtros = []
    if frente_nome:
        filtros.append(f"Frente: {frente_nome}")
    if status in STATUS_VALIDOS:
        filtros.append(f"Status: {status}")
    if prioridade in ORDEM_PRIORIDADE:
        filtros.append(f"Prioridade: {prioridade}")
    if so_atrasadas:
        filtros.append("Só atrasadas")
    if busca:
        filtros.append(f'Busca: "{busca}"')
    return {"projeto": projeto, "pendencias": pendencias, "filtros": filtros}


def _data_br(d):
    if not d:
        return "—"
    try:
        return date.fromisoformat(str(d)[:10]).strftime("%d/%m/%Y")
    except ValueError:
        return str(d)


def _t(v):
    """Texto do usuário -> markup seguro pro Paragraph (escapa <, >, & e mantém quebras de linha)."""
    return escape(str(v or "")).replace("\n", "<br/>")


def _pill(texto, token):
    return f'<font color="{_FG.get(token, _FG["faint"])}"><b>{_t(texto)}</b></font>'


def gerar_pdf_bytes(dados):
    estilos = relatorio_pdf._estilos()
    cel = ParagraphStyle("pend_cel", parent=estilos["tabela_cel"], fontSize=8.5, leading=10.8)
    cel_muted = ParagraphStyle("pend_cel_muted", parent=cel, textColor=colors.HexColor("#5c6670"), fontSize=8, leading=10.2)
    cab = ParagraphStyle("pend_cab", parent=estilos["tabela_cab"], fontSize=8.5, leading=10.8)

    projeto = dados.get("projeto") or {}
    nome_projeto = projeto.get("nome") or "Projeto"
    pendencias = dados.get("pendencias") or []
    agora = datetime.now().strftime("%d/%m/%Y")

    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=landscape(A4),
        topMargin=_MARGEM, bottomMargin=_MARGEM, leftMargin=_MARGEM, rightMargin=_MARGEM,
        title=f"Pendências — {nome_projeto}",
    )

    total = len(pendencias)
    atrasadas = sum(1 for p in pendencias if p.get("atrasada"))
    por_prio = {pr: sum(1 for p in pendencias if p.get("prioridade") == pr) for pr in ORDEM_PRIORIDADE}
    resumo = (f"<b>{total}</b> pendência(s) · <b>{atrasadas}</b> atrasada(s) · "
              + " · ".join(f"{pr}: <b>{n}</b>" for pr, n in por_prio.items()))

    flow = [
        Paragraph("Relatório de Pendências", estilos["titulo"]),
        Paragraph(_t(nome_projeto) + (f" — {_t(projeto.get('cliente'))}" if projeto.get("cliente") else ""), estilos["subtitulo"]),
        Paragraph(f"Gerado em {agora} · ordenado por prioridade (Urgente → Baixa) e, em cada prioridade, das mais atrasadas para as demais",
                  estilos["subtitulo"]),
    ]
    if dados.get("filtros"):
        flow.append(Paragraph("Filtros aplicados: " + _t(" · ".join(dados["filtros"])), estilos["subtitulo"]))
    flow += [
        Spacer(1, 6),
        HRFlowable(width="100%", thickness=0.6, color=colors.HexColor("#cccccc")),
        Spacer(1, 6),
        Paragraph(resumo, estilos["item"]),
        Spacer(1, 8),
    ]

    if not pendencias:
        flow.append(Paragraph("Nenhuma pendência encontrada com os filtros aplicados.", estilos["corpo"]))
        doc.build(flow)
        return buf.getvalue()

    # Larguras em proporção da largura útil (paisagem).
    pesos = [1.35, 5.1, 2.6, 1.5, 1.3, 1.7, 5.5]
    soma = sum(pesos)
    col_widths = [_LARGURA_UTIL * p / soma for p in pesos]

    linhas = [[Paragraph(c, cab) for c in
               ["Código", "Pendência / Frente", "Responsáveis (Consultoria / Cliente)", "Status", "Prioridade",
                "Data limite", "Última ocorrência"]]]
    for p in pendencias:
        vinc = _t(p.get("frente_nome") or "—")
        if p.get("atividade_nome"):
            wbs = f"{_t(p['atividade_codigo_wbs'])} — " if p.get("atividade_codigo_wbs") else ""
            vinc += f" · {wbs}{_t(p['atividade_nome'])}"
        bloco_titulo = [Paragraph(f"<b>{_t(p.get('titulo'))}</b>", cel), Paragraph(vinc, cel_muted)]
        if p.get("descricao"):
            bloco_titulo.append(Paragraph(_t(p["descricao"]), cel_muted))

        limite = _data_br(p.get("data_limite"))
        if p.get("atrasada"):
            dias = int(p.get("dias_atraso") or 0)
            limite += f'<br/><font color="{_FG["danger"]}"><b>Atrasada · {dias} dia{"s" if dias != 1 else ""}</b></font>'
        if p.get("data_prevista"):
            limite += f'<br/><font color="#5c6670">Prevista: {_data_br(p["data_prevista"])}</font>'

        if p.get("ultima_ocorrencia_em"):
            ocorr = [
                Paragraph(f"<b>{_t(p['ultima_ocorrencia_em'])}</b> · {_t(p.get('ultima_ocorrencia_usuario') or '—')}", cel),
                Paragraph(_t(p.get("ultima_ocorrencia_descricao")), cel_muted),
            ]
        else:
            ocorr = [Paragraph("Nenhum evento registrado.", cel_muted)]

        linhas.append([
            Paragraph(_t(p.get("codigo")), cel),
            bloco_titulo,
            Paragraph(f"{_t(p.get('responsavel_consultoria_nome') or '—')}<br/>"
                      f"<font color='#5c6670'>{_t(p.get('responsavel_cliente_nome') or '—')}</font>", cel),
            Paragraph(_pill(p.get("status"), _COR_STATUS.get(p.get("status"), "faint")), cel),
            Paragraph(_pill(p.get("prioridade"), _COR_PRIORIDADE.get(p.get("prioridade"), "faint")), cel),
            Paragraph(limite, cel),
            ocorr,
        ])

    tabela = Table(linhas, colWidths=col_widths, repeatRows=1)
    estilo = [
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1a3d5c")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#d5d9de")),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
    ]
    for i, p in enumerate(pendencias, start=1):
        if p.get("atrasada"):
            estilo.append(("BACKGROUND", (0, i), (-1, i), colors.HexColor("#fdf3f3")))
        elif i % 2 == 0:
            estilo.append(("BACKGROUND", (0, i), (-1, i), colors.HexColor("#f6f7f9")))
    tabela.setStyle(TableStyle(estilo))
    flow.append(tabela)

    flow += [
        Spacer(1, 10),
        Paragraph("“Última ocorrência” é o evento mais recente do histórico da pendência (criação ou edição registrada "
                  "no log de auditoria do sistema). Linhas destacadas em vermelho estão além da data limite.",
                  estilos["rodape"]),
    ]

    def _rodape(canvas, d):
        canvas.saveState()
        canvas.setFont("Helvetica", 7.5)
        canvas.setFillColor(colors.HexColor("#888888"))
        canvas.drawRightString(landscape(A4)[0] - _MARGEM, 0.9 * cm, f"Página {d.page}")
        canvas.drawString(_MARGEM, 0.9 * cm, f"Pendências — {nome_projeto} — {agora}")
        canvas.restoreState()

    doc.build(flow, onFirstPage=_rodape, onLaterPages=_rodape)
    return buf.getvalue()
