"""
Helpers de ReportLab compartilhados pelos PDFs do sistema (estilos, tabela,
imagem) — usados por app/dashboard_pdf.py e app/pendencias_pdf.py. O PDF do
antigo Relatório Executivo (IA), que também ficava aqui, foi removido em
30/12/2026 junto com aquela função.

Usa reportlab (não weasyprint/wkhtmltopdf) de propósito: é puro Python, não
precisa de bibliotecas de sistema extras na imagem Docker (Pango/Cairo/
Chromium), o que mantém o Dockerfile simples.
"""
import re

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import cm
from reportlab.platypus import Paragraph, Table, TableStyle, Image
from reportlab.lib.utils import ImageReader

_INLINE_BOLD = re.compile(r"\*\*(.+?)\*\*")
_INLINE_ITALIC = re.compile(r"(?<!\*)\*([^*]+?)\*(?!\*)")
# Célula de evolução/involução no formato "+12,3%" / "-8,5%" — pinta de verde/vermelho.
_EVOLUCAO_RE = re.compile(r"^([+-])\s*[\d.,]+\s*%")

# Largura útil da página A4 com as margens usadas nos PDFs (2.2cm cada lado).
_LARGURA_UTIL = A4[0] - 2 * 2.2 * cm


def _inline_to_reportlab(text):
    """Converte **negrito** e *itálico* para as tags <b>/<i> do reportlab, e escapa
    o resto (&, <, >) para não quebrar o parser de markup interno do Paragraph."""
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    text = _INLINE_BOLD.sub(r"<b>\1</b>", text)
    text = _INLINE_ITALIC.sub(r"<i>\1</i>", text)
    return text


def _estilos():
    base = getSampleStyleSheet()
    estilos = {
        "titulo": ParagraphStyle("titulo", parent=base["Title"], fontSize=18, spaceAfter=4),
        "subtitulo": ParagraphStyle("subtitulo", parent=base["Normal"], fontSize=10.5,
                                     textColor=colors.HexColor("#555555"), alignment=TA_CENTER, spaceAfter=2),
        "h2": ParagraphStyle("h2", parent=base["Heading2"], fontSize=13.5, spaceBefore=16, spaceAfter=6,
                              textColor=colors.HexColor("#1a3d5c")),
        "h3": ParagraphStyle("h3", parent=base["Heading3"], fontSize=10.5, spaceBefore=10, spaceAfter=2,
                              textColor=colors.HexColor("#1a3d5c")),
        "corpo": ParagraphStyle("corpo", parent=base["Normal"], fontSize=10, leading=14.5, spaceAfter=6,
                                 alignment=4),  # justify
        "item": ParagraphStyle("item", parent=base["Normal"], fontSize=10, leading=14),
        "rodape": ParagraphStyle("rodape", parent=base["Normal"], fontSize=7.5,
                                  textColor=colors.HexColor("#888888")),
        "tabela_cab": ParagraphStyle("tabela_cab", parent=base["Normal"], fontSize=9, leading=11.5,
                                      textColor=colors.white, fontName="Helvetica-Bold"),
        "tabela_cel": ParagraphStyle("tabela_cel", parent=base["Normal"], fontSize=9, leading=11.5),
    }
    return estilos


def _split_table_row(linha):
    """'| a | b | c |' -> ['a', 'b', 'c'] (aceita também sem os '|' nas pontas)."""
    s = linha.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def _celula_tabela(texto, estilo_base, estilos):
    """Parágrafo de uma célula de dados — pinta de verde/vermelho quando o texto é uma
    evolução/involução percentual no formato '+12,3%'/'-8,5%'."""
    m = _EVOLUCAO_RE.match(texto.strip())
    cor = "#b91c1c" if m and m.group(1) == "-" else ("#15803d" if m else None)
    corpo = _inline_to_reportlab(texto)
    if cor:
        corpo = f'<font color="{cor}"><b>{corpo}</b></font>'
    return Paragraph(corpo, estilo_base)


def _tabela_flowable(linhas_tabela, estilos):
    """linhas_tabela: lista de linhas cruas de uma tabela markdown (cabeçalho + separador +
    dados, já sem a linha em branco que a encerra). Monta um reportlab Table com a 1ª
    coluna mais larga (costuma ser um rótulo/nome) e as demais em largura igual."""
    cabecalho = _split_table_row(linhas_tabela[0])
    linhas_dados = [_split_table_row(l) for l in linhas_tabela[2:] if l.strip()]
    n_col = len(cabecalho)

    if n_col > 1:
        peso_primeira = 2.0
        largura_primeira = _LARGURA_UTIL * peso_primeira / (peso_primeira + (n_col - 1))
        largura_demais = (_LARGURA_UTIL - largura_primeira) / (n_col - 1)
        col_widths = [largura_primeira] + [largura_demais] * (n_col - 1)
    else:
        col_widths = [_LARGURA_UTIL]

    dados = [[Paragraph(_inline_to_reportlab(c), estilos["tabela_cab"]) for c in cabecalho]]
    for linha in linhas_dados:
        # tolera linha de dados com menos/mais células que o cabeçalho  — completa com célula vazia ou trunca, em vez de estourar o Table
        linha = (linha + [""] * n_col)[:n_col]
        dados.append([_celula_tabela(c, estilos["tabela_cel"], estilos) for c in linha])

    tabela = Table(dados, colWidths=col_widths, repeatRows=1)
    tabela.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1a3d5c")),
        ("BACKGROUND", (0, 1), (-1, -1), colors.white),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f4f6f8")]),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#d0d5db")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    return tabela


def _imagem_flowable(png_bytes, largura_max=_LARGURA_UTIL):
    """PNG (BytesIO) -> reportlab Image, redimensionado pra largura útil da
    página mantendo a proporção original (lido via ImageReader, sem precisar
    de PIL solto)."""
    if png_bytes is None:
        return None
    leitor = ImageReader(png_bytes)
    w_px, h_px = leitor.getSize()
    altura = largura_max * (h_px / w_px)
    png_bytes.seek(0)
    return Image(png_bytes, width=largura_max, height=altura)
