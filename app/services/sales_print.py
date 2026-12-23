"""Impressão legal de documentos de venda (factura/factura-recibo/NC/ND/guia/proforma).

Gera um PDF com as menções obrigatórias de facturação (emitente + NIF, adquirente + NIF,
descritivo, IVA e isenções, totais, retenção), a menção de programa validado, os caracteres
de controlo da assinatura (Hash) e um QR code. Base legal: regime de facturação AGT (DP 312/2018).

A composição exacta do QR deve ser confirmada com a AGT (ver docs/SAF-T_AO.md); usa-se aqui um
formato de campos à semelhança do modelo em vigor na região.
"""

from __future__ import annotations

import io
from datetime import date
from decimal import Decimal
from xml.sax.saxutils import escape

from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.platypus import (Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle)

from app.core.catalog import SALES_DOC_TYPES
from app.core.config import get_settings
from app.models import Company, SalesDocument

ZERO = Decimal(0)
# Facturas e documentos equivalentes (DP 292/18, art. 4.º): levam 2.ª via, contravalor
# em moeda nacional e, nas NC/ND, a menção de rectificação.
EQUIVALENTS = ("FT", "FR", "NC", "ND")
INK = colors.HexColor("#1f2933")
ACCENT = colors.HexColor("#0b5d8f")
LIGHT = colors.HexColor("#eef2f6")
BORDER = colors.HexColor("#c7d0d9")

_ss = getSampleStyleSheet()
NORMAL = ParagraphStyle("n", parent=_ss["BodyText"], fontSize=9, leading=12, textColor=INK)
SMALL = ParagraphStyle("s", parent=NORMAL, fontSize=7.5, leading=9.5, textColor=colors.HexColor("#52606d"))
TITLE = ParagraphStyle("t", parent=_ss["Title"], fontSize=16, textColor=ACCENT, alignment=2, spaceAfter=0)
RIGHT = ParagraphStyle("r", parent=NORMAL, alignment=2)
CELL = ParagraphStyle("c", parent=NORMAL, fontSize=8.2, leading=10)
CELLR = ParagraphStyle("cr", parent=CELL, alignment=2)
CELLH = ParagraphStyle("ch", parent=CELL, textColor=colors.white, fontName="Helvetica-Bold")
CELLHR = ParagraphStyle("chr", parent=CELLH, alignment=2)


def _money(v: Decimal) -> str:
    return f"{(v or ZERO):,.2f}"


def _lots_text(line) -> str:
    """Lotes ou números de série expedidos (só as guias os têm)."""
    if not line.lots:
        return ""
    parts = []
    for p in line.lots:
        qty = Decimal(p["quantity"])
        text = escape(p["code"]) + (f" × {qty.normalize():f}" if qty != 1 else "")
        if p.get("expiry_date"):
            text += f" (val. {date.fromisoformat(p['expiry_date']):%d/%m/%Y})"
        parts.append(text)
    return f"<br/><font size='6.5'>Lote/Série: {'; '.join(parts)}</font>"


def _hash4(doc: SalesDocument) -> str:
    h = doc.hash or ""
    if h and h != "0" and len(h) >= 31:
        return h[0] + h[10] + h[20] + h[30]
    return h or "0"


def _qr_data(company: Company, doc: SalesDocument) -> str:
    s = get_settings()
    return "*".join([
        f"A:{company.nif or '999999999'}",
        f"B:{doc.customer_nif or '999999999'}",
        "C:AO",
        f"D:{doc.doc_type}",
        "E:N",
        f"F:{doc.issue_date:%Y%m%d}",
        f"G:{doc.doc_number or '-'}",
        f"N:{_money(doc.tax_total)}",
        f"O:{_money(doc.total)}",
        f"Q:{_hash4(doc)}",
        f"R:{s.saft_software_validation_number or '0'}",
    ])


def _qr(data: str, size: float = 2.8 * cm) -> Drawing:
    widget = QrCodeWidget(data)
    b = widget.getBounds()
    w, h = b[2] - b[0], b[3] - b[1]
    d = Drawing(size, size, transform=[size / w, 0, 0, size / h, 0, 0])
    d.add(widget)
    return d


def _tax_summary(doc: SalesDocument):
    rows: dict[str, list[Decimal]] = {}
    for ln in doc.lines:
        key = f"{ln.tax_rate:g}%" if not ln.exemption_code else f"Isento ({ln.exemption_code})"
        acc = rows.setdefault(key, [ZERO, ZERO])
        acc[0] += ln.base_amount
        acc[1] += ln.tax_amount
    return rows


def build_document_pdf(
    company: Company,
    doc: SalesDocument,
    *,
    source: SalesDocument | None = None,
    reprint: bool = False,
) -> bytes:
    """Compõe o PDF legal.

    source: documento rectificado (obrigatório na menção das NC/ND — DP 292/18, art. 9.º, n.º 5).
    reprint: quando verdadeiro, imprime a menção «2.ª via, em conformidade com o original»
             (DP 292/18, art. 8.º, n.º 5).
    """
    s = get_settings()
    cfg = SALES_DOC_TYPES.get(doc.doc_type)
    name = cfg.name if cfg else doc.doc_type
    fiscal = bool(doc.doc_number)
    cur = doc.currency or company.base_currency
    base_cur = company.base_currency or "AOA"
    rate = doc.exchange_rate or Decimal(1)
    # Contravalor em moeda nacional (câmbio 1 {cur} = {rate} {base}); DP 292/18, art. 11.º, n.º 1, d).
    show_base = doc.doc_type in EQUIVALENTS and cur != base_cur

    story = []
    # Cabeçalho: emitente (esq.) + título/nº (dir.)
    emit = [
        Paragraph(f"<b>{company.legal_name}</b>", NORMAL),
        Paragraph(f"NIF: {company.nif or '—'}", SMALL),
        Paragraph(", ".join(p for p in (company.address, company.city) if p) or "—", SMALL),
        Paragraph(f"País: {company.country or 'AO'}", SMALL),
    ]
    head = [
        Paragraph(name, TITLE),
        Paragraph(f"<b>{doc.doc_number or 'RASCUNHO'}</b>", RIGHT),
        Paragraph(f"Data: {doc.issue_date:%d/%m/%Y}", RIGHT),
        Paragraph(f"Moeda: {cur}", RIGHT),
    ]
    top = Table([[emit, head]], colWidths=[10.5 * cm, 6.3 * cm])
    top.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
    story.append(top)
    story.append(Spacer(1, 8))
    if not fiscal:
        story.append(Paragraph("<b>RASCUNHO — SEM VALOR FISCAL</b>", RIGHT))
        story.append(Spacer(1, 4))
    # 2.ª via nas reimpressões (DP 292/18, art. 8.º, n.º 5).
    if reprint and fiscal and doc.doc_type in EQUIVALENTS:
        story.append(Paragraph("<b>2.ª via, em conformidade com o original</b>", RIGHT))
        story.append(Spacer(1, 4))

    # Menção de rectificação/anulação nas NC/ND (DP 292/18, art. 9.º, n.º 5).
    if doc.doc_type in ("NC", "ND"):
        if source is not None and source.doc_number:
            cfg_src = SALES_DOC_TYPES.get(source.doc_type)
            src_name = cfg_src.name if cfg_src else source.doc_type
            story.append(Paragraph(
                f"<b>Documento de anulação ou rectificação</b> — rectifica "
                f"{src_name} {source.doc_number} de {source.issue_date:%d/%m/%Y}.", NORMAL))
        else:
            story.append(Paragraph("<b>Documento de anulação ou rectificação</b>", NORMAL))
        story.append(Paragraph(
            "O adquirente deve tomar conhecimento desta rectificação.", SMALL))
        story.append(Spacer(1, 6))

    # Adquirente
    story.append(Paragraph("<b>Adquirente</b>", NORMAL))
    story.append(Paragraph(doc.customer_name or "—", NORMAL))
    story.append(Paragraph(f"NIF: {doc.customer_nif or 'Consumidor final'}", SMALL))
    if doc.customer_address:
        story.append(Paragraph(doc.customer_address, SMALL))
    # Local em que os bens foram colocados à disposição / serviços prestados
    # (DP 292/18, art. 11.º, n.º 1, g).
    local = doc.delivery_address or ", ".join(p for p in (company.address, company.city) if p)
    if doc.doc_type in ("FT", "FR", "GR"):
        story.append(Paragraph(f"Local de fornecimento: {local or '—'}", SMALL))
    story.append(Spacer(1, 8))

    # Linhas
    header = ["#", "Código", "Descrição", "Qtd", "Un", "Preço unit.", "Desc.%", "IVA%", "Total"]
    data = [[Paragraph(h, CELLHR if h in ("Qtd", "Preço unit.", "Desc.%", "IVA%", "Total") else CELLH) for h in header]]
    for ln in doc.lines:
        data.append([
            Paragraph(str(ln.line_no), CELL),
            Paragraph(ln.item_code, CELL),
            Paragraph(ln.description + _lots_text(ln), CELL),
            Paragraph(f"{ln.quantity:g}", CELLR),
            Paragraph(ln.unit_code, CELL),
            Paragraph(_money(ln.unit_price), CELLR),
            Paragraph(f"{ln.discount_pct:g}", CELLR),
            Paragraph(f"{ln.tax_rate:g}", CELLR),
            Paragraph(_money(ln.line_total), CELLR),
        ])
    tbl = Table(data, repeatRows=1, colWidths=[
        0.8 * cm, 2.2 * cm, 5.4 * cm, 1.3 * cm, 1.0 * cm, 2.3 * cm, 1.2 * cm, 1.0 * cm, 2.4 * cm])
    tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), ACCENT),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, LIGHT]),
        ("GRID", (0, 0), (-1, -1), 0.4, BORDER),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 2.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
    ]))
    story.append(tbl)
    story.append(Spacer(1, 8))

    # Resumo de IVA + totais
    tax_rows = [[Paragraph("Taxa", CELLH), Paragraph("Base", CELLHR), Paragraph("IVA", CELLHR)]]
    for key, (base, iva) in _tax_summary(doc).items():
        tax_rows.append([Paragraph(key, CELL), Paragraph(_money(base), CELLR), Paragraph(_money(iva), CELLR)])
    tax_tbl = Table(tax_rows, colWidths=[3.0 * cm, 2.6 * cm, 2.6 * cm])
    tax_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), ACCENT),
        ("GRID", (0, 0), (-1, -1), 0.4, BORDER),
    ]))

    tot = [("Total ilíquido", doc.gross_total), ("Desconto", doc.discount_total),
           ("Base tributável", doc.tax_base), ("IVA", doc.tax_total), ("Total", doc.total)]
    if doc.retention_total and doc.retention_total > 0:
        tot += [("Retenção na fonte", doc.retention_total), ("Total a pagar (líquido)", doc.net_total)]
    tot_rows = [[Paragraph(f"<b>{lbl}</b>" if lbl.startswith("Total a pagar") or lbl == "Total" else lbl, NORMAL),
                 Paragraph(f"{_money(val)} {cur}", RIGHT)] for lbl, val in tot]
    tot_tbl = Table(tot_rows, colWidths=[4.0 * cm, 4.2 * cm])
    tot_tbl.setStyle(TableStyle([
        ("LINEABOVE", (0, -1), (-1, -1), 0.6, ACCENT),
        ("TOPPADDING", (0, 0), (-1, -1), 1.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5),
    ]))
    story.append(Table([[tax_tbl, tot_tbl]], colWidths=[8.4 * cm, 8.4 * cm],
                       style=TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")])))
    story.append(Spacer(1, 6))

    # Contravalor em moeda nacional nas facturas em moeda estrangeira
    # (DP 292/18, art. 11.º, n.º 1, d). Câmbio fixado na emissão.
    if show_base:
        conv = [("Base tributável", doc.tax_base), ("IVA", doc.tax_total), ("Total", doc.total)]
        if doc.retention_total and doc.retention_total > 0:
            conv += [("Retenção na fonte", doc.retention_total), ("Total a pagar (líquido)", doc.net_total)]
        story.append(Paragraph(
            f"Valores em {base_cur} (câmbio 1 {cur} = {_money(rate)} {base_cur}):", SMALL))
        conv_rows = [[Paragraph(lbl, CELL), Paragraph(f"{_money((val or ZERO) * rate)} {base_cur}", CELLR)]
                     for lbl, val in conv]
        conv_tbl = Table(conv_rows, colWidths=[4.0 * cm, 4.2 * cm])
        conv_tbl.setStyle(TableStyle([
            ("TOPPADDING", (0, 0), (-1, -1), 1.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5),
        ]))
        story.append(conv_tbl)
        story.append(Spacer(1, 6))

    # Motivos de isenção
    seen = set()
    for ln in doc.lines:
        if ln.exemption_code and ln.exemption_code not in seen:
            seen.add(ln.exemption_code)
            story.append(Paragraph(f"Isenção {ln.exemption_code}: {ln.exemption_reason or '—'}", SMALL))
    if doc.reason:
        story.append(Paragraph(f"Motivo: {doc.reason}", SMALL))
    story.append(Spacer(1, 10))

    # Rodapé legal + QR
    cert = s.saft_software_validation_number or "0"
    legal = [
        Paragraph(f"{_hash4(doc)} — Processado por programa validado n.º {cert}", SMALL),
        Paragraph(f"{s.saft_product_id} v{s.saft_product_version}", SMALL),
    ]
    if not fiscal:
        legal.append(Paragraph("Documento sem valor fiscal (não emitido).", SMALL))
    footer = Table([[legal, _qr(_qr_data(company, doc))]], colWidths=[13.0 * cm, 3.8 * cm])
    footer.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "BOTTOM"), ("ALIGN", (1, 0), (1, 0), "RIGHT")]))
    story.append(footer)

    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=A4, topMargin=1.6 * cm, bottomMargin=1.4 * cm,
                      leftMargin=1.8 * cm, rightMargin=1.8 * cm,
                      title=f"{name} {doc.doc_number or ''}".strip()).build(story)
    return buf.getvalue()
