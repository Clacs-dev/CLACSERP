"""Previsão de caixa (doc. mestre §6): o que deve entrar e sair, por período e por moeda.

Parte do saldo actual das contas activas e soma:
- facturas de clientes, na data de vencimento ou, se houver promessa de pagamento, na data prometida;
- facturas de fornecedores, no vencimento; as já vencidas contam como a pagar hoje;
- movimentos de tesouraria em rascunho e adiantamentos a fornecedores à espera de aprovação;
- previsões registadas à mão (salários, rendas...) e, a pedido, as encomendas por facturar.

É prudente: a dívida vencida de clientes, sem promessa, não entra no saldo previsto e mostra-se à parte.
As notas de crédito e os adiantamentos descontam primeiro nos documentos mais antigos do mesmo parceiro.
"""

import calendar
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.clock import today
from app.core.deps import CompanyContext
from app.core.errors import AppError
from app.models import (
    ForecastItem,
    OpenItem,
    PurchaseOrder,
    Settlement,
    TreasuryAccount,
    TreasuryMovement,
)
from app.services import currency as currency_svc
from app.services import promises
from app.services.accounts import _log, money

ZERO = Decimal(0)


def create_item(db: Session, ctx: CompanyContext, data) -> ForecastItem:
    currency = (data.currency or ctx.company.base_currency).upper()
    if currency != ctx.company.base_currency.upper() and currency_svc.get_active(db, ctx.company.id, currency) is None:
        raise AppError("treasury.forecast_currency", f"A moeda {currency} não está registada nesta empresa.", 422, "currency")
    if data.end_date and (data.recurrence == "once" or data.end_date < data.first_date):
        raise AppError("treasury.forecast_dates", "A data final só se usa nas previsões mensais e não pode ser anterior à inicial.",
                       422, "end_date")
    item = ForecastItem(tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, created_by=ctx.user.id,
                        **{**data.model_dump(), "currency": currency})
    db.add(item)
    db.flush()
    _log(db, ctx, "create", "forecast_item", item.id, {"description": item.description, "amount": str(item.amount)})
    return item


def delete_item(db: Session, ctx: CompanyContext, item: ForecastItem) -> None:
    _log(db, ctx, "delete", "forecast_item", item.id, {"description": item.description, "amount": str(item.amount)})
    db.delete(item)


def _occurrences(item: ForecastItem, start: date, end: date):
    if item.recurrence == "once":
        if start <= item.first_date <= end:
            yield item.first_date
        return
    year, month = max((item.first_date.year, item.first_date.month), (start.year, start.month))
    while (year, month) <= (end.year, end.month):
        on = date(year, month, min(item.first_date.day, calendar.monthrange(year, month)[1]))
        if max(start, item.first_date) <= on <= min(end, item.end_date or end):
            yield on
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)


def _open_documents(db: Session, ctx: CompanyContext, kind: str):
    """Documentos por liquidar com o valor que falta, já descontados os créditos do parceiro (o mais antigo primeiro)."""
    credits: dict[tuple, Decimal] = defaultdict(lambda: ZERO)
    documents = []
    for item in db.scalars(select(OpenItem).where(
            OpenItem.company_id == ctx.company.id, OpenItem.kind == kind, OpenItem.status != "settled")):
        balance = item.original_amount - item.settled_amount
        if balance < 0:
            credits[item.party_id, item.currency] -= balance
        elif balance > 0:
            documents.append((item, balance))
    for s in db.scalars(select(Settlement).where(
            Settlement.company_id == ctx.company.id, Settlement.status == "confirmed",
            Settlement.kind == ("receipt" if kind == "receivable" else "payment"))):
        credits[s.party_id, s.currency] += s.amount - s.allocated_amount
    documents.sort(key=lambda d: (d[0].due_date or d[0].issue_date, d[0].issue_date))
    for item, balance in documents:
        key = (item.party_id, item.currency)
        used = min(balance, credits[key])
        credits[key] -= used
        if balance > used:
            yield item, balance - used


def _flows(db: Session, ctx: CompanyContext, start: date, end: date, include_orders: bool):
    """Gera (moeda, data, valor com sinal, origem); data None = dívida vencida de clientes, fora do saldo."""
    promised = promises.pending_by_item(db, ctx.company.id)
    for item, balance in _open_documents(db, ctx, "receivable"):
        for on, amount in promised.get(item.id, []):
            amount = min(amount, balance)
            balance -= amount
            if amount:
                yield item.currency, on, amount, "promises"
        if balance:
            due = item.due_date or item.issue_date
            yield item.currency, due if due >= start else None, balance, "receivables"
    for item, balance in _open_documents(db, ctx, "payable"):
        yield item.currency, max(item.due_date or item.issue_date, start), -balance, "payables"
    # um pagamento por aprovar já conta pelas facturas que vai liquidar; só falta a parte que é adiantamento
    for s in db.scalars(select(Settlement).where(
            Settlement.company_id == ctx.company.id, Settlement.status == "pending_approval")):
        advance = s.amount - sum((a.amount for a in s.allocations), ZERO)
        if advance > 0:
            yield s.currency, max(s.settlement_date, start), -advance, "pending_payments"
    for mov, currency in db.execute(select(TreasuryMovement, TreasuryAccount.currency).join(
            TreasuryAccount, TreasuryMovement.account_id == TreasuryAccount.id).where(
            TreasuryMovement.company_id == ctx.company.id, TreasuryMovement.status == "draft",
            TreasuryAccount.status == "active")):
        yield currency, max(mov.movement_date, start), mov.amount * mov.direction, "draft_movements"
    for item in db.scalars(select(ForecastItem).where(ForecastItem.company_id == ctx.company.id)):
        for on in _occurrences(item, start, end):
            yield item.currency, on, item.amount * item.direction, "planned"
    if include_orders:
        for order in db.scalars(select(PurchaseOrder).where(
                PurchaseOrder.company_id == ctx.company.id,
                PurchaseOrder.status.in_(("approved", "partially_received", "received")))):
            pending = sum(((ln.base_amount + ln.tax_amount) * max(ln.quantity - ln.qty_invoiced, ZERO) / ln.quantity
                           for ln in order.lines), ZERO)
            if money(pending):
                due = max(order.expected_date or order.order_date, start) + timedelta(days=order.payment_terms_days)
                yield order.currency, due, -money(pending), "orders"


def _periods(start: date, end: date, period: str) -> list[tuple[date, date]]:
    out, first = [], start
    while first <= end:
        if period == "day":
            last = first
        elif period == "week":
            last = first + timedelta(days=6 - first.weekday())  # semana de segunda a domingo
        else:
            last = date(first.year, first.month, calendar.monthrange(first.year, first.month)[1])
        out.append((first, min(last, end)))
        first = last + timedelta(days=1)
    return out


def cash_forecast(db: Session, ctx: CompanyContext, days: int = 90, period: str = "week",
                  include_orders: bool = False) -> dict:
    start = today()
    end = start + timedelta(days=days - 1)
    opening: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for account in db.scalars(select(TreasuryAccount).where(
            TreasuryAccount.company_id == ctx.company.id, TreasuryAccount.status == "active")):
        opening[account.currency] += account.current_balance
    overdue: dict[str, Decimal] = defaultdict(lambda: ZERO)
    daily: dict[tuple, dict] = defaultdict(lambda: defaultdict(lambda: ZERO))  # (moeda, dia) → (origem, é entrada) → valor
    currencies = set(opening)
    for currency, on, amount, source in _flows(db, ctx, start, end, include_orders):
        if on is None:
            overdue[currency] += amount
        elif on <= end:
            daily[currency, on][source, amount > 0] += amount
        else:
            continue
        currencies.add(currency)

    result = []
    for currency in sorted(currencies):
        balance, rows, negative_on = opening[currency], [], None
        for first, last in _periods(start, end, period):
            row = {"start": first, "end": last, "inflow": ZERO, "outflow": ZERO, "by_source": defaultdict(lambda: ZERO)}
            for offset in range((last - first).days + 1):
                on = first + timedelta(days=offset)
                for (source, incoming), amount in daily.get((currency, on), {}).items():
                    row["by_source"][source] += amount
                    balance += amount
                    row["inflow" if incoming else "outflow"] += abs(amount)
                if balance < 0 and negative_on is None:
                    negative_on = on
            rows.append({**row, "balance": balance})
        result.append({"currency": currency, "opening_balance": opening[currency], "closing_balance": balance,
                       "overdue_receivables": overdue[currency], "first_negative_date": negative_on, "periods": rows})
    return {"date_from": start, "date_to": end, "period": period, "includes_orders": include_orders, "currencies": result}
