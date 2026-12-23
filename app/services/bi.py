"""Integrações e BI (doc. mestre §15, Fase 8).

Camada de leitura sobre os módulos já existentes: indicadores consolidados, série mensal de vendas,
exportação de dados em CSV e vista dos eventos de integração (outbox). Não cria modelos próprios.
As somas de valores são feitas em Python (o SQLite guarda NUMERIC como texto — §13.1).
"""

import csv
import io
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.catalog import SALES_DOC_TYPES
from app.core.clock import today
from app.core.deps import CompanyContext
from app.core.errors import AppError
from app.models import (
    Customer,
    DomainEvent,
    Item,
    JournalEntry,
    OpenItem,
    PayrollRun,
    PurchaseInvoice,
    SalesDocument,
    StockBalance,
    Supplier,
    TreasuryAccount,
)
from app.services import accounts as accounts_svc
from app.services import lots, replenishment

ZERO = Decimal(0)


def _base(value: Decimal, doc) -> Decimal:
    return accounts_svc.money(value * doc.exchange_rate)


def _overdue(item: OpenItem) -> bool:
    return bool(item.due_date and item.due_date < today() and (item.original_amount - item.settled_amount) > 0)


def dashboard(db: Session, ctx: CompanyContext) -> dict:
    cid = ctx.company.id
    year = today().year
    jan1, dec31 = date(year, 1, 1), date(year, 12, 31)

    # Vendas (documentos fiscais do ano, NC a subtrair)
    counted = [k for k, v in SALES_DOC_TYPES.items() if v.sign != 0]
    sdocs = db.scalars(select(SalesDocument).where(
        SalesDocument.company_id == cid, SalesDocument.doc_type.in_(counted),
        SalesDocument.number.is_not(None), SalesDocument.status != "cancelled",
        SalesDocument.issue_date.between(jan1, dec31))).all()
    sales_total = sum((SALES_DOC_TYPES[d.doc_type].sign * _base(d.total, d) for d in sdocs), ZERO)

    # Compras (facturas validadas do ano)
    pinv = db.scalars(select(PurchaseInvoice).where(
        PurchaseInvoice.company_id == cid, PurchaseInvoice.status == "validated",
        PurchaseInvoice.invoice_date.between(jan1, dec31))).all()
    purchases_total = sum((_base(p.total, p) for p in pinv), ZERO)

    # Contas correntes
    recv = db.scalars(select(OpenItem).where(OpenItem.company_id == cid, OpenItem.kind == "receivable")).all()
    pay = db.scalars(select(OpenItem).where(OpenItem.company_id == cid, OpenItem.kind == "payable")).all()
    missing_rates: set[str] = set()

    def total(items) -> Decimal:
        acc = ZERO
        for i in items:
            try:
                acc += accounts_svc.balance_in_base(db, ctx.company, i)
            except AppError:  # sem taxa: fica fora da soma, mas à vista em `missing_rates`
                missing_rates.add(i.currency)
        return acc

    recv_bal, recv_over = total(recv), total([i for i in recv if _overdue(i)])
    pay_bal, pay_over = total(pay), total([i for i in pay if _overdue(i)])

    # Tesouraria (saldo por moeda)
    accounts = db.scalars(select(TreasuryAccount).where(
        TreasuryAccount.company_id == cid, TreasuryAccount.status == "active")).all()
    treasury_by_ccy: dict[str, Decimal] = {}
    for a in accounts:
        treasury_by_ccy[a.currency] = treasury_by_ccy.get(a.currency, ZERO) + a.current_balance

    # Inventário (valor ao custo médio)
    balances = db.scalars(select(StockBalance).where(StockBalance.company_id == cid)).all()
    stock_value = sum((b.quantity * b.avg_cost for b in balances), ZERO)
    items_with_stock = sum(1 for b in balances if b.quantity > 0)

    alerts = lots.expiry_alerts(db, cid)
    low = replenishment.status(db, cid)

    # RH (último processamento)
    last_run = db.scalar(select(PayrollRun).where(PayrollRun.company_id == cid)
                         .order_by(PayrollRun.year.desc(), PayrollRun.month.desc()))

    return {
        "year": year,
        "currency": ctx.company.base_currency,
        "missing_rates": sorted(missing_rates),
        "sales": {"documents": len(sdocs), "net_total": sales_total},
        "purchases": {"invoices": len(pinv), "total": purchases_total},
        "receivables": {"open": recv_bal, "overdue": recv_over},
        "payables": {"open": pay_bal, "overdue": pay_over},
        "treasury": {"accounts": len(accounts),
                     "balances": [{"currency": c, "balance": v} for c, v in sorted(treasury_by_ccy.items())]},
        "inventory": {"items_with_stock": items_with_stock, "stock_value": stock_value,
                      "low_stock": len(low), "out_of_stock": sum(r["out_of_stock"] for r in low),
                      "expired_lots": sum(a["expired"] for a in alerts),
                      "expiring_lots": sum(not a["expired"] for a in alerts)},
        "payroll": ({"period": f"{last_run.year}-{last_run.month:02d}", "net_total": last_run.total_net}
                    if last_run else None),
        "pending_events": db.scalar(select(DomainEvent.id).where(
            DomainEvent.company_id == cid, DomainEvent.processed_at.is_(None)).limit(1)) is not None,
    }


def sales_monthly(db: Session, ctx: CompanyContext, year: int) -> list[dict]:
    counted = [k for k, v in SALES_DOC_TYPES.items() if v.sign != 0]
    docs = db.scalars(select(SalesDocument).where(
        SalesDocument.company_id == ctx.company.id, SalesDocument.doc_type.in_(counted),
        SalesDocument.number.is_not(None), SalesDocument.status != "cancelled",
        SalesDocument.issue_date.between(date(year, 1, 1), date(year, 12, 31)))).all()
    totals = [ZERO] * 12
    for d in docs:
        totals[d.issue_date.month - 1] += SALES_DOC_TYPES[d.doc_type].sign * _base(d.total, d)
    return [{"month": m + 1, "total": totals[m]} for m in range(12)]


# ---------------------------------------------------------------------------
# Exportação CSV
# ---------------------------------------------------------------------------
_EXPORTS = {
    "customers": (Customer, ["code", "name", "nif", "email", "status"]),
    "suppliers": (Supplier, ["code", "legal_name", "nif", "email", "status"]),
    "items": (Item, ["code", "description", "item_type", "sale_price", "status"]),
    "open-items": (OpenItem, ["kind", "party_name", "source_doc_number", "issue_date", "due_date",
                              "original_amount", "settled_amount", "status"]),
    "stock": (StockBalance, ["warehouse_id", "item_id", "quantity", "reserved", "avg_cost"]),
    "journal-entries": (JournalEntry, ["doc_number", "entry_date", "description", "total_debit", "total_credit", "status"]),
}


def export_datasets() -> list[str]:
    return sorted(_EXPORTS)


def export_csv(db: Session, ctx: CompanyContext, dataset: str) -> str:
    if dataset not in _EXPORTS:
        return ""
    model, fields = _EXPORTS[dataset]
    rows = db.scalars(select(model).where(model.company_id == ctx.company.id)).all()
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";")
    writer.writerow(fields)
    for r in rows:
        writer.writerow([_csv_value(getattr(r, f, None)) for f in fields])
    return buf.getvalue()


def _csv_value(v) -> str:
    if v is None:
        return ""
    if isinstance(v, (date,)):
        return v.isoformat()
    return str(v)


def events(db: Session, ctx: CompanyContext, limit: int, only_pending: bool) -> list[dict]:
    query = select(DomainEvent).where(DomainEvent.company_id == ctx.company.id)
    if only_pending:
        query = query.where(DomainEvent.processed_at.is_(None))
    rows = db.scalars(query.order_by(DomainEvent.created_at.desc()).limit(limit)).all()
    return [{
        "id": e.id, "event_type": e.event_type, "aggregate": e.aggregate, "aggregate_id": e.aggregate_id,
        "created_at": e.created_at.isoformat() if e.created_at else None,
        "processed_at": e.processed_at.isoformat() if e.processed_at else None,
    } for e in rows]
