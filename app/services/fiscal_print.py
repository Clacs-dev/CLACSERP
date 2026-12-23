"""Impressão (PDF) de recibos/pagamentos (liquidações) e de facturas de fornecedor,
para o arquivo digital e para envio ao cliente. Reutiliza o estilo de sales_print.
"""

from __future__ import annotations

import io
from decimal import Decimal
from xml.sax.saxutils import escape

from reportlab.lib.pagesizes import A4
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.core.config import get_settings
from app.models import Company
from app.services.sales_print import (
    ACCENT, BORDER, CELL, CELLH, CELLHR, CELLR, LIGHT, NORMAL, RIGHT, SMALL, TITLE, _money,
)

ZERO = Decimal(0)


def _footer(story, fiscal_note: str | None = None):
    s = get_settings()
    cert = s.saft_software_validation_number or "0"
    story.append(Spacer(1, 12))
    story.append(Paragraph(f"Processado por programa validado n.º {cert} — {s.saft_product_id} v{s.saft_product_version}", SMALL))
    if fiscal_note:
        story.append(Paragraph(fiscal_note, SMALL))


def _emit_block(company: Company):
    return [
        Paragraph(f"<b>{company.legal_name}</b>", NORMAL),
        Paragraph(f"NIF: {company.nif or '—'}", SMALL),
        Paragraph(", ".join(p for p in (company.address, company.city) if p) or "—", SMALL),
        Paragraph(f"País: {company.country or 'AO'}", SMALL),
    ]


def build_settlement_pdf(
    company: Company,
    *,
    kind: str,
    doc_number: str,
    date_str: str,
    party_label: str,
    party_name: str,
    party_nif: str | None,
    currency: str,
    amount: Decimal,
    allocated: Decimal,
    method: str | None,
    reference: str | None,
    allocations: list[tuple[str, Decimal]],
) -> bytes:
    """Recibo (kind=receipt, cliente) ou comprovativo de pagamento (kind=payment, fornecedor)."""
    name = "Recibo" if kind == "receipt" else "Comprovativo de pagamento"
    story = []
    head = [
        Paragraph(name, TITLE),
        Paragraph(f"<b>{doc_number or '—'}</b>", RIGHT),
        Paragraph(f"Data: {date_str}", RIGHT),
        Paragraph(f"Moeda: {currency}", RIGHT),
    ]
    top = Table([[_emit_block(company), head]], colWidths=[10.5 * 28.35, 6.3 * 28.35])
    top.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
    story.append(top)
    story.append(Spacer(1, 10))

    story.append(Paragraph(f"<b>{party_label}</b>", NORMAL))
    story.append(Paragraph(party_name or "—", NORMAL))
    story.append(Paragraph(f"NIF: {party_nif or '—'}", SMALL))
    if method:
        story.append(Paragraph(f"Forma de pagamento: {method}" + (f" · Ref.: {reference}" if reference else ""), SMALL))
    story.append(Spacer(1, 10))

    advance = (amount or ZERO) - (allocated or ZERO)
    rows = [[Paragraph("<b>Valor recebido</b>" if kind == "receipt" else "<b>Valor pago</b>", NORMAL),
             Paragraph(f"<b>{_money(amount)} {currency}</b>", RIGHT)]]
    rows.append([Paragraph("Aplicado a documentos", NORMAL), Paragraph(f"{_money(allocated)} {currency}", RIGHT)])
    if advance > 0:
        rows.append([Paragraph("Adiantamento (por aplicar)", NORMAL), Paragraph(f"{_money(advance)} {currency}", RIGHT)])
    tot = Table(rows, colWidths=[6.0 * 28.35, 4.2 * 28.35])
    tot.setStyle(TableStyle([("TOPPADDING", (0, 0), (-1, -1), 1.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5)]))
    story.append(tot)
    story.append(Spacer(1, 8))

    if allocations:
        data = [[Paragraph("Documento", CELLH), Paragraph("Valor", CELLHR)]]
        for doc, val in allocations:
            data.append([Paragraph(doc or "—", CELL), Paragraph(_money(val), CELLR)])
        tbl = Table(data, colWidths=[8.0 * 28.35, 4.0 * 28.35])
        tbl.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), ACCENT),
                                 ("ROWBACKGROUNDS", (0, 1), (-1, -1), [LIGHT, LIGHT]),
                                 ("GRID", (0, 0), (-1, -1), 0.4, BORDER)]))
        story.append(Paragraph("Documentos liquidados:", SMALL))
        story.append(tbl)

    _footer(story)
    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=A4, topMargin=1.6 * 28.35, bottomMargin=1.4 * 28.35,
                      leftMargin=1.8 * 28.35, rightMargin=1.8 * 28.35,
                      title=f"{name} {doc_number or ''}".strip()).build(story)
    return buf.getvalue()


def build_purchase_invoice_pdf(company: Company, invoice, supplier) -> bytes:
    """Registo interno (PDF) de uma factura de fornecedor (VFT) para o arquivo."""
    story = []
    head = [
        Paragraph("Factura de fornecedor", TITLE),
        Paragraph(f"<b>{invoice.doc_number or '—'}</b>", RIGHT),
        Paragraph(f"N.º do fornecedor: {invoice.supplier_invoice_number}", RIGHT),
        Paragraph(f"Data: {invoice.invoice_date:%d/%m/%Y}", RIGHT),
        Paragraph(f"Moeda: {invoice.currency}", RIGHT),
    ]
    top = Table([[_emit_block(company), head]], colWidths=[10.5 * 28.35, 6.3 * 28.35])
    top.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
    story.append(top)
    story.append(Spacer(1, 10))

    story.append(Paragraph("<b>Fornecedor</b>", NORMAL))
    story.append(Paragraph(supplier.legal_name or "—", NORMAL))
    story.append(Paragraph(f"NIF: {supplier.nif or '—'}", SMALL))
    if supplier.address or supplier.city:
        story.append(Paragraph(", ".join(p for p in (supplier.address, supplier.city) if p), SMALL))
    story.append(Spacer(1, 10))

    header = ["#", "Código", "Descrição", "Qtd", "Preço unit.", "IVA%", "Base"]
    data = [[Paragraph(h, CELLHR if h in ("Qtd", "Preço unit.", "IVA%", "Base") else CELLH) for h in header]]
    for i, ln in enumerate(invoice.lines, 1):
        data.append([
            Paragraph(str(i), CELL), Paragraph(ln.item_code, CELL), Paragraph(ln.description, CELL),
            Paragraph(f"{ln.quantity:g}", CELLR), Paragraph(_money(ln.unit_price), CELLR),
            Paragraph(f"{ln.tax_rate:g}", CELLR), Paragraph(_money(ln.base_amount), CELLR),
        ])
    tbl = Table(data, repeatRows=1, colWidths=[0.8 * 28.35, 2.2 * 28.35, 5.6 * 28.35, 1.3 * 28.35, 2.3 * 28.35, 1.0 * 28.35, 2.4 * 28.35])
    tbl.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), ACCENT),
                             ("ROWBACKGROUNDS", (0, 1), (-1, -1), [LIGHT, LIGHT]),
                             ("GRID", (0, 0), (-1, -1), 0.4, BORDER), ("VALIGN", (0, 0), (-1, -1), "TOP")]))
    story.append(tbl)
    story.append(Spacer(1, 8))

    tot = [("Base tributável", invoice.tax_base), ("IVA", invoice.tax_total), ("Total", invoice.total)]
    tot_rows = [[Paragraph(f"<b>{lbl}</b>" if lbl == "Total" else lbl, NORMAL),
                 Paragraph(f"{_money(val)} {invoice.currency}", RIGHT)] for lbl, val in tot]
    tt = Table(tot_rows, colWidths=[6.0 * 28.35, 4.2 * 28.35])
    tt.setStyle(TableStyle([("LINEABOVE", (0, -1), (-1, -1), 0.6, ACCENT)]))
    story.append(tt)

    _footer(story, "Registo interno da factura recebida do fornecedor (arquivo — DP 71/23, art. 26.º).")
    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=A4, topMargin=1.6 * 28.35, bottomMargin=1.4 * 28.35,
                      leftMargin=1.8 * 28.35, rightMargin=1.8 * 28.35,
                      title=f"VFT {invoice.doc_number or ''}".strip()).build(story)
    return buf.getvalue()


MONTHS = ("Janeiro", "Fevereiro", "Março", "Abril", "Maio", "Junho", "Julho", "Agosto", "Setembro", "Outubro",
          "Novembro", "Dezembro")
PAYSLIP_WARNING = {"draft": "RASCUNHO — processamento ainda não aprovado", "cancelled": "ANULADO"}


def build_payslip_pdf(company: Company, run, slip, employee) -> bytes:
    """Recibo de vencimento de um colaborador."""
    head = [Paragraph("Recibo de vencimento", TITLE),
            Paragraph(f"<b>{MONTHS[run.month - 1]} de {run.year}</b>", RIGHT),
            Paragraph(f"Data de processamento: {run.run_date:%d/%m/%Y}", RIGHT)]
    top = Table([[_emit_block(company), head]], colWidths=[10.5 * 28.35, 6.3 * 28.35])
    top.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
    story = [top, Spacer(1, 10)]
    if run.status in PAYSLIP_WARNING:
        story += [Paragraph(f"<b>{PAYSLIP_WARNING[run.status]}</b>", NORMAL), Spacer(1, 8)]
    job = " · ".join(p for p in (employee.position, employee.department) if p)
    story += [Paragraph("<b>Colaborador</b>", NORMAL),
              Paragraph(escape(f"{slip.employee_code} · {slip.employee_name}"), NORMAL)]
    if job:
        story.append(Paragraph(escape(job), SMALL))
    if employee.national_id:
        story.append(Paragraph(f"Documento de identificação: {escape(employee.national_id)}", SMALL))
    story.append(Spacer(1, 10))

    rows = [[Paragraph("Código", CELLH), Paragraph("Descrição", CELLH), Paragraph("Abonos", CELLHR),
             Paragraph("Descontos", CELLHR)]]
    order = {"base": 0, "earning": 1, "deduction": 2}
    for ln in sorted(slip.lines, key=lambda x: (order.get(x.kind, 3), x.code)):
        deduction = ln.kind == "deduction"
        rows.append([Paragraph(escape(ln.code), CELL), Paragraph(escape(ln.name), CELL),
                     Paragraph("" if deduction else _money(ln.amount), CELLR),
                     Paragraph(_money(ln.amount) if deduction else "", CELLR)])
    rows.append([Paragraph("", CELL), Paragraph("<b>Totais</b>", CELL), Paragraph(f"<b>{_money(slip.gross)}</b>", CELLR),
                 Paragraph(f"<b>{_money(slip.deductions)}</b>", CELLR)])
    table = Table(rows, repeatRows=1, colWidths=[w * 28.35 for w in (2.8, 7.6, 3.4, 3.4)])
    table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), ACCENT), ("GRID", (0, 0), (-1, -1), 0.4, BORDER),
                               ("BACKGROUND", (0, -1), (-1, -1), LIGHT)]))
    sign = Table([[Paragraph("O colaborador", SMALL), "", Paragraph("Pela empresa", SMALL)]],
                 colWidths=[w * 28.35 for w in (7.0, 3.2, 7.0)])
    sign.setStyle(TableStyle([("LINEABOVE", (0, 0), (0, 0), 0.6, BORDER), ("LINEABOVE", (2, 0), (2, 0), 0.6, BORDER)]))
    story += [table, Spacer(1, 10),
              Paragraph(f"<b>Líquido a receber: {_money(slip.net)} {employee.currency}</b>", RIGHT), Spacer(1, 50), sign]
    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=A4, topMargin=1.6 * 28.35, bottomMargin=1.4 * 28.35, leftMargin=1.8 * 28.35,
                      rightMargin=1.8 * 28.35, title="Recibo de vencimento").build(story)
    return buf.getvalue()


def build_quotation_request_pdf(company: Company, request) -> bytes:
    """Pedido de cotação para enviar a fornecedores. Não mostra os outros convidados nem os pesos da comparação."""
    head = [Paragraph("Pedido de cotação", TITLE), Paragraph(f"<b>{request.doc_number or 'RASCUNHO'}</b>", RIGHT),
            Paragraph(f"Data: {request.request_date:%d/%m/%Y}", RIGHT),
            Paragraph(f"<b>Responder até: {request.deadline:%d/%m/%Y}</b>", RIGHT)]
    top = Table([[_emit_block(company), head]], colWidths=[10.0 * 28.35, 6.8 * 28.35])
    top.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
    story = [top, Spacer(1, 8)]
    contact = " · ".join(p for p in (company.email, company.phone) if p)
    if contact:
        story.append(Paragraph(f"Contacto: {escape(contact)}", SMALL))
    if request.delivery_location:
        story.append(Paragraph(f"Local de entrega: {escape(request.delivery_location)}", NORMAL))
    story.append(Spacer(1, 8))
    rows = [[Paragraph(h, CELLHR if h == "Quantidade" else CELLH) for h in ("#", "Código", "Descrição", "Especificação", "Quantidade")]]
    for ln in request.lines:
        rows.append([Paragraph(str(ln.line_no), CELL), Paragraph(escape(ln.item_code), CELL), Paragraph(escape(ln.description), CELL),
                     Paragraph(escape(ln.specification or ""), CELL), Paragraph(f"{ln.quantity.normalize():f}", CELLR)])
    table = Table(rows, repeatRows=1, colWidths=[w * 28.35 for w in (0.9, 2.6, 5.6, 5.4, 2.5)])
    table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), ACCENT), ("GRID", (0, 0), (-1, -1), 0.4, BORDER),
                               ("VALIGN", (0, 0), (-1, -1), "TOP")]))
    story += [table, Spacer(1, 10)]
    if request.terms:
        story += [Paragraph("<b>Condições</b>", NORMAL), Paragraph(escape(request.terms).replace("\n", "<br/>"), NORMAL), Spacer(1, 8)]
    story.append(Paragraph("Na proposta, indique preço unitário sem imposto, moeda, prazo de entrega, garantia, "
                           "condições de pagamento e validade.", SMALL))
    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=A4, topMargin=1.6 * 28.35, bottomMargin=1.4 * 28.35, leftMargin=1.8 * 28.35,
                      rightMargin=1.8 * 28.35, title="Pedido de cotação").build(story)
    return buf.getvalue()


def build_statement_pdf(company: Company, data: dict) -> bytes:
    """Extracto de conta corrente (documento informativo, sem valor fiscal)."""
    receivable = data["kind"] == "receivable"
    head = [Paragraph("Extracto de conta", TITLE),
            Paragraph(f"De {data['date_from']:%d/%m/%Y} a {data['date_to']:%d/%m/%Y}", RIGHT)]
    top = Table([[_emit_block(company), head]], colWidths=[10.5 * 28.35, 6.3 * 28.35])
    top.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
    story = [top, Spacer(1, 10), Paragraph(f"<b>{'Cliente' if receivable else 'Fornecedor'}</b>", NORMAL),
             Paragraph(escape(f"{data['party_code']} · {data['party_name']}"), NORMAL),
             Paragraph(f"NIF: {escape(data['party_nif'] or '—')}", SMALL), Spacer(1, 10)]
    if not data["currencies"]:
        story.append(Paragraph("Sem movimentos nem saldo neste período.", NORMAL))
    for sec in data["currencies"]:
        def row(cells):
            return [Paragraph(escape(c), CELL if i < 4 else CELLR) for i, c in enumerate(cells)]
        rows = [[Paragraph(h, CELLH if i < 4 else CELLHR) for i, h in enumerate(
            ("Data", "Documento", "Descrição", "Vencimento", "Débito", "Crédito", "Saldo"))]]
        rows.append(row(("", "", "Saldo anterior", "", "", "", _money(sec["opening_balance"]))))
        for ln in sec["lines"]:
            rows.append(row((
                f"{ln['date']:%d/%m/%Y}", ln["doc_number"] or "—", ln["description"],
                f"{ln['due_date']:%d/%m/%Y}" if ln["due_date"] else "", _money(ln["debit"]) if ln["debit"] else "",
                _money(ln["credit"]) if ln["credit"] else "", _money(ln["balance"]))))
        rows.append(row(("", "", "Totais do período", "", _money(sec["total_debit"]), _money(sec["total_credit"]),
                         _money(sec["closing_balance"]))))
        table = Table(rows, repeatRows=1, colWidths=[w * 28.35 for w in (2.0, 2.7, 4.1, 2.4, 2.1, 2.1, 2.2)])
        table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), ACCENT), ("GRID", (0, 0), (-1, -1), 0.4, BORDER),
                                   ("BACKGROUND", (0, 1), (-1, 1), LIGHT), ("BACKGROUND", (0, -1), (-1, -1), LIGHT),
                                   ("VALIGN", (0, 0), (-1, -1), "TOP")]))
        balance = sec["closing_balance"]
        if balance == 0:
            meaning = "Conta saldada"
        elif receivable:
            meaning = "A pagar pelo cliente" if balance > 0 else "A favor do cliente"
        else:
            meaning = "A pagar ao fornecedor" if balance > 0 else "A favor da empresa"
        story += [Paragraph(f"Moeda: {sec['currency']}", SMALL), Spacer(1, 3), table, Spacer(1, 6),
                  Paragraph(f"<b>{meaning}: {_money(abs(balance))} {sec['currency']}</b>", RIGHT), Spacer(1, 12)]
    _footer(story, "Documento informativo, sem valor fiscal.")
    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=A4, topMargin=1.6 * 28.35, bottomMargin=1.4 * 28.35, leftMargin=1.7 * 28.35,
                      rightMargin=1.7 * 28.35, title="Extracto de conta").build(story)
    return buf.getvalue()
