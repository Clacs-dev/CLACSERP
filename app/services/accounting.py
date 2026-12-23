"""Regras de negócio de Contabilidade (doc. mestre §9, Fase 6 — módulo de evolução).

Lançamentos em partida dobrada (débito = crédito), por diário e período aberto. Lançamentos automáticos
a partir dos eventos de facturação, usando o mapeamento de contas da empresa. As contas, o mapeamento e as
regras de lançamento TÊM DE SER VALIDADOS por um contabilista habilitado em Angola.
"""

from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.clock import today
from app.core.deps import CompanyContext
from app.core.errors import AppError
from app.models import (
    Account,
    AccountingEventLog,
    AccountingPeriod,
    AccountMapping,
    DomainEvent,
    FiscalYear,
    Journal,
    JournalEntry,
    JournalEntryLine,
    Settlement,
)
from app.models.base import utcnow
from app.services import audit, exchange
from app.services.lookup import get_in_company
from app.services.series import allocate_number, ensure_series

CENT = Decimal("0.01")
ZERO = Decimal(0)
CC_EVENTS = ("SalesInvoiceIssued", "SalesCreditNoteIssued", "PurchaseInvoiceValidated",
             "PurchaseReturnConfirmed", "CustomerReceiptConfirmed", "SupplierPaymentExecuted",
             "CustomerReceiptReversed", "SupplierPaymentReversed")
REVERSAL_OF = {"CustomerReceiptReversed": "CustomerReceiptConfirmed", "SupplierPaymentReversed": "SupplierPaymentExecuted"}


def _event_date(p: dict) -> date:
    raw = p.get("issue_date") or p.get("invoice_date") or p.get("return_date") or p.get("date")
    return date.fromisoformat(raw[:10]) if raw else today()


def money(value) -> Decimal:
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def _log(db, ctx, action, entity, entity_id, changes=None, reason=None):
    audit.record(db, action=action, entity=entity, entity_id=entity_id, tenant_id=ctx.company.tenant_id,
                 company_id=ctx.company.id, user_id=ctx.user.id, changes=changes, reason=reason)


def _fiscal_year_open(db: Session, period: AccountingPeriod) -> bool:
    """O exercício é autoritativo: um período só está aberto se o seu exercício também estiver."""
    if period.fiscal_year_id is None:
        return True
    fy = db.get(FiscalYear, period.fiscal_year_id)
    return fy is None or fy.status == "open"


def _open_period(db: Session, ctx: CompanyContext, on: date) -> AccountingPeriod:
    period = db.scalar(select(AccountingPeriod).where(
        AccountingPeriod.company_id == ctx.company.id, AccountingPeriod.start_date <= on, AccountingPeriod.end_date >= on))
    if period is None:
        raise AppError("accounting.no_period", f"Não há período contabilístico para {on.isoformat()}.", 422, "entry_date")
    if period.status != "open":
        raise AppError("accounting.period_closed", f"O período {period.code} está fechado.", 409, "entry_date")
    if not _fiscal_year_open(db, period):
        raise AppError("accounting.fiscal_year_closed", "O exercício desse período está fechado.", 409, "entry_date")
    return period


def _postable(db: Session, ctx: CompanyContext, account_id: str, field: str) -> Account:
    acc = get_in_company(db, Account, account_id, ctx.company.id, "Conta", field)
    if acc.status != "active" or not acc.is_postable:
        raise AppError("accounting.account_not_postable", f"A conta {acc.code} não aceita lançamentos.", 422, field)
    return acc


def _build_lines(db: Session, ctx: CompanyContext, entry: JournalEntry, lines) -> None:
    total_d, total_c = ZERO, ZERO
    for i, ln in enumerate(lines):
        acc = _postable(db, ctx, ln.account_id, f"lines.{i}.account_id")
        debit, credit = money(ln.debit or 0), money(ln.credit or 0)
        if (debit > 0) == (credit > 0):
            raise AppError("accounting.line_side", "Cada linha tem débito OU crédito (um deles > 0).", 422, f"lines.{i}")
        entry.lines.append(JournalEntryLine(account_id=acc.id, account_code=acc.code, debit=debit, credit=credit,
                                            description=ln.description, cost_center=ln.cost_center))
        total_d += debit
        total_c += credit
    if total_d != total_c:
        raise AppError("accounting.unbalanced", f"Débitos ({total_d}) diferentes de créditos ({total_c}).", 422, "lines")
    if total_d == 0:
        raise AppError("accounting.empty", "O lançamento não tem valores.", 422, "lines")
    entry.total_debit, entry.total_credit = total_d, total_c


def create_entry(db: Session, ctx: CompanyContext, data) -> JournalEntry:
    journal = get_in_company(db, Journal, data.journal_id, ctx.company.id, "Diário", "journal_id")
    entry = JournalEntry(
        tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, journal_id=journal.id,
        entry_date=data.entry_date or today(), description=data.description, reference=data.reference,
        status="draft", source_type="manual", created_by=ctx.user.id,
    )
    _build_lines(db, ctx, entry, data.lines)
    db.add(entry)
    db.flush()
    _log(db, ctx, "create", "journal_entry", entry.id, {"journal": journal.code, "total": str(entry.total_debit)})
    return entry


def post_entry(db: Session, ctx: CompanyContext, entry: JournalEntry) -> JournalEntry:
    if entry.status == "posted":
        return entry
    if entry.status != "draft":
        raise AppError("accounting.not_draft", "Só se lançam movimentos em rascunho.", 409)
    _open_period(db, ctx, entry.entry_date)
    if entry.total_debit != entry.total_credit or entry.total_debit == 0:
        raise AppError("accounting.unbalanced", "O lançamento não está equilibrado.", 422)
    allocated = allocate_number(db, ensure_series(db, ctx.company.id, ctx.company.tenant_id, "LC", entry.entry_date.year),
                                ctx.company.id)
    entry.number, entry.doc_number = allocated.number, allocated.formatted
    entry.status, entry.posted_at, entry.posted_by = "posted", utcnow(), ctx.user.id
    _log(db, ctx, "post", "journal_entry", entry.id, {"doc_number": entry.doc_number})
    return entry


def cancel_entry(db: Session, ctx: CompanyContext, entry: JournalEntry, reason: str | None) -> JournalEntry:
    if entry.status == "cancelled":
        return entry
    if entry.status != "draft":
        raise AppError("accounting.cannot_cancel", "Um lançamento efectuado não se anula: use um lançamento inverso.", 409)
    entry.status = "cancelled"
    _log(db, ctx, "cancel", "journal_entry", entry.id, None, reason)
    return entry


# ---------------------------------------------------------------------------
# Lançamentos automáticos a partir dos eventos de facturação
# ---------------------------------------------------------------------------
def _mapping(db: Session, ctx: CompanyContext) -> AccountMapping | None:
    return db.scalar(select(AccountMapping).where(AccountMapping.company_id == ctx.company.id))


def _cash_bank(m: AccountMapping, account_type: str | None) -> str | None:
    if account_type == "cash":
        return m.cash_account_id or m.bank_account_id
    return m.bank_account_id or m.cash_account_id


def _event_rate(db: Session, ctx: CompanyContext, event: DomainEvent, on: date) -> Decimal | None:
    """Câmbio do documento para moeda base; None se não houver taxa (o evento fica por lançar)."""
    p = event.payload or {}
    currency, rate = p.get("currency"), p.get("exchange_rate")
    if currency is None and event.aggregate == "settlement":  # eventos anteriores a levarem a moeda
        settlement = db.get(Settlement, event.aggregate_id)
        currency = settlement.currency if settlement else None
    try:
        return exchange.document_rate(db, ctx.company, currency, Decimal(rate) if rate else None, on)
    except AppError:
        return None


def _auto_entry(db: Session, ctx: CompanyContext, event: DomainEvent, m: AccountMapping) -> JournalEntry | None:
    p = event.payload or {}
    on = _event_date(p)
    rate = _event_rate(db, ctx, event, on)
    if rate is None:
        return None

    def base_money(field: str) -> Decimal:
        return money(Decimal(p.get(field) or "0") * rate)

    base, tax, total = base_money("tax_base"), base_money("tax_total"), base_money("total")
    if Decimal(p.get("tax_base") or "0") + Decimal(p.get("tax_total") or "0") == Decimal(p.get("total") or "0"):
        total = base + tax  # converter cada parcela pode desviar um cêntimo da conversão do total
    ref = p.get("doc_number")
    if event.event_type == "PurchaseInvoiceValidated":
        journal_id = m.purchases_journal_id
        legs = [(m.purchases_account_id, base, ZERO), (m.vat_recoverable_account_id, tax, ZERO),
                (m.suppliers_account_id, ZERO, total)]
        desc = f"Factura de fornecedor {ref}"
    elif event.event_type == "PurchaseReturnConfirmed":
        # Reverso da factura de compra: debita o fornecedor, credita compras e IVA dedutível.
        journal_id = m.purchases_journal_id
        legs = [(m.suppliers_account_id, total, ZERO), (m.purchases_account_id, ZERO, base),
                (m.vat_recoverable_account_id, ZERO, tax)]
        desc = f"Devolução a fornecedor {ref}"
    elif event.event_type == "SalesCreditNoteIssued":
        retention = base_money("retention_total")
        journal_id = m.sales_journal_id
        legs = [(m.sales_account_id, base, ZERO), (m.vat_payable_account_id, tax, ZERO),
                (m.customers_account_id, ZERO, total - retention),
                (m.retention_receivable_account_id, ZERO, retention)]
        desc = f"Nota de crédito {ref}"
    elif event.event_type == "CustomerReceiptConfirmed":
        amount = base_money("amount")
        journal_id = m.treasury_journal_id or m.sales_journal_id
        legs = [(_cash_bank(m, p.get("account_type")), amount, ZERO), (m.customers_account_id, ZERO, amount)]
        desc = f"Recebimento {ref}"
    elif event.event_type == "SupplierPaymentExecuted":
        amount = base_money("amount")
        journal_id = m.treasury_journal_id or m.purchases_journal_id
        legs = [(m.suppliers_account_id, amount, ZERO), (_cash_bank(m, p.get("account_type")), ZERO, amount)]
        desc = f"Pagamento {ref}"
    elif event.event_type == "CustomerReceiptReversed":
        amount = base_money("amount")
        journal_id = m.treasury_journal_id or m.sales_journal_id
        legs = [(m.customers_account_id, amount, ZERO), (_cash_bank(m, p.get("account_type")), ZERO, amount)]
        desc = f"Estorno do recebimento {ref}"
    elif event.event_type == "SupplierPaymentReversed":
        amount = base_money("amount")
        journal_id = m.treasury_journal_id or m.purchases_journal_id
        legs = [(_cash_bank(m, p.get("account_type")), amount, ZERO), (m.suppliers_account_id, ZERO, amount)]
        desc = f"Estorno do pagamento {ref}"
    else:  # SalesInvoiceIssued
        retention = base_money("retention_total")
        journal_id = m.sales_journal_id
        legs = [(m.customers_account_id, total - retention, ZERO),
                (m.retention_receivable_account_id, retention, ZERO),
                (m.sales_account_id, ZERO, base),
                (m.vat_payable_account_id, ZERO, tax)]
        desc = f"Factura {ref}"

    entry = JournalEntry(
        tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, journal_id=journal_id, entry_date=on,
        description=desc, reference=ref, status="posted", source_type=event.event_type, source_id=event.aggregate_id,
        posted_at=utcnow(), posted_by=ctx.user.id, created_by=ctx.user.id,
    )
    cc = p.get("cost_center")
    total_d = total_c = ZERO
    for account_id, debit, credit in legs:
        if debit == 0 and credit == 0:
            continue
        acc = db.get(Account, account_id) if account_id else None
        if acc is None:
            return None  # mapeamento incompleto: não lança
        entry.lines.append(JournalEntryLine(account_id=acc.id, account_code=acc.code, debit=debit, credit=credit,
                                            description=desc, cost_center=cc))
        total_d += debit
        total_c += credit
    if total_d != total_c or total_d == 0:
        return None
    entry.total_debit, entry.total_credit = total_d, total_c
    allocated = allocate_number(db, ensure_series(db, ctx.company.id, ctx.company.tenant_id, "LC", on.year), ctx.company.id)
    entry.number, entry.doc_number = allocated.number, allocated.formatted
    db.add(entry)
    return entry


def sync(db: Session, ctx: CompanyContext) -> int:
    """Lança os eventos de facturação ainda não contabilizados (consumidor independente, por AccountingEventLog)."""
    m = _mapping(db, ctx)
    if m is None:
        raise AppError("accounting.no_mapping", "Configure primeiro o mapeamento de contas.", 409)
    done = set(db.scalars(select(AccountingEventLog.event_id).where(AccountingEventLog.company_id == ctx.company.id)))
    events = db.scalars(select(DomainEvent).where(
        DomainEvent.company_id == ctx.company.id, DomainEvent.event_type.in_(CC_EVENTS)).order_by(DomainEvent.created_at)).all()
    posted = 0
    by_source = {(ev.event_type, ev.aggregate_id): ev.id for ev in events}
    for ev in events:
        if ev.id in done:
            continue
        original = by_source.get((REVERSAL_OF.get(ev.event_type), ev.aggregate_id))
        if original is not None and original not in done:
            continue  # o estorno só se lança depois do original
        on = _event_date(ev.payload or {})
        period = db.scalar(select(AccountingPeriod).where(
            AccountingPeriod.company_id == ctx.company.id,
            AccountingPeriod.start_date <= on, AccountingPeriod.end_date >= on))
        if period is None or period.status != "open" or not _fiscal_year_open(db, period):
            continue  # sem período/exercício aberto: fica para quando abrir
        entry = _auto_entry(db, ctx, ev, m)
        if entry is None:
            continue
        db.add(AccountingEventLog(company_id=ctx.company.id, event_id=ev.id, entry_id=entry.id, processed_at=utcnow()))
        done.add(ev.id)
        posted += 1
    return posted


# ---------------------------------------------------------------------------
# Relatórios
# ---------------------------------------------------------------------------
def trial_balance(db: Session, ctx: CompanyContext, date_from: date | None, date_to: date | None) -> list[dict]:
    query = select(JournalEntryLine, JournalEntry).join(JournalEntry, JournalEntryLine.entry_id == JournalEntry.id).where(
        JournalEntry.company_id == ctx.company.id, JournalEntry.status == "posted")
    if date_from:
        query = query.where(JournalEntry.entry_date >= date_from)
    if date_to:
        query = query.where(JournalEntry.entry_date <= date_to)
    acc: dict[str, dict] = {}
    for line, _ in db.execute(query).all():
        a = acc.setdefault(line.account_id, {"code": line.account_code, "debit": ZERO, "credit": ZERO})
        a["debit"] += line.debit
        a["credit"] += line.credit
    names = dict(db.execute(select(Account.id, Account.name).where(Account.company_id == ctx.company.id)).all())
    rows = [{"account_id": aid, "account_code": v["code"], "account_name": names.get(aid),
             "debit": v["debit"], "credit": v["credit"], "balance": v["debit"] - v["credit"]}
            for aid, v in acc.items()]
    rows.sort(key=lambda r: r["account_code"] or "")
    return rows


def _ledger_accounts(db: Session, ctx: CompanyContext, account: Account) -> list[Account]:
    """A própria conta; numa conta agregadora, também todas as que lhe pertencem (pela ligação ou pelo código)."""
    if account.is_postable:
        return [account]
    found, pending = {account.id: account}, [account]
    everything = db.scalars(select(Account).where(Account.company_id == ctx.company.id)).all()
    while pending:
        parent = pending.pop()
        for a in everything:
            if a.id not in found and (a.parent_id == parent.id or a.code.startswith(account.code)):
                found[a.id] = a
                pending.append(a)
    return list(found.values())


def account_ledger(db: Session, ctx: CompanyContext, account_id: str, date_from: date | None,
                   date_to: date | None) -> dict:
    """Extracto (razão) de uma conta: saldo anterior, movimentos efectuados e saldo corrente (débito − crédito).

    As contas de proveitos e custos recomeçam em cada exercício: o saldo anterior só conta desde o seu início.
    """
    account = get_in_company(db, Account, account_id, ctx.company.id, "Conta", "account_id")
    date_to = date_to or today()
    first_month = ctx.company.fiscal_year_start_month or 1

    def year_start(on: date) -> date:
        return date(on.year if on.month >= first_month else on.year - 1, first_month, 1)

    date_from = date_from or year_start(date_to)
    if date_from > date_to:
        raise AppError("accounting.bad_period", "A data inicial é posterior à final.", 422, "date_from")
    accounts = {a.id: a for a in _ledger_accounts(db, ctx, account)}
    rows = db.execute(
        select(JournalEntry.id, JournalEntry.entry_date, JournalEntry.doc_number, JournalEntry.reference,
               JournalEntry.description, JournalEntry.source_type, JournalEntry.source_id,
               JournalEntryLine.account_id, JournalEntryLine.description.label("line_description"),
               JournalEntryLine.debit, JournalEntryLine.credit, JournalEntryLine.cost_center)
        .join(JournalEntry, JournalEntryLine.entry_id == JournalEntry.id)
        .where(JournalEntry.company_id == ctx.company.id, JournalEntry.status == "posted",
               JournalEntry.entry_date <= date_to, JournalEntryLine.account_id.in_(accounts))
        .order_by(JournalEntry.entry_date, JournalEntry.number, JournalEntryLine.id)).all()
    opening = total_debit = total_credit = ZERO
    restart = year_start(date_from)
    period = []
    for r in rows:
        if r.entry_date >= date_from:
            period.append(r)
        elif accounts[r.account_id].nature not in ("income", "expense") or r.entry_date >= restart:
            opening += r.debit - r.credit
    balance, lines = opening, []
    for r in period:
        balance += r.debit - r.credit
        total_debit += r.debit
        total_credit += r.credit
        lines.append({
            "entry_id": r.id, "date": r.entry_date, "doc_number": r.doc_number, "reference": r.reference,
            "account_code": accounts[r.account_id].code, "description": r.line_description or r.description,
            "source_type": r.source_type, "source_id": r.source_id, "cost_center": r.cost_center,
            "debit": r.debit, "credit": r.credit, "balance": balance})
    return {"account_id": account.id, "account_code": account.code, "account_name": account.name,
            "nature": account.nature, "date_from": date_from, "date_to": date_to, "opening_balance": opening,
            "total_debit": total_debit, "total_credit": total_credit, "closing_balance": balance, "lines": lines}


# ---------------------------------------------------------------------------
# Demonstrações financeiras (Balanço e Demonstração de Resultados)
# ---------------------------------------------------------------------------
def _aggregate(db: Session, ctx: CompanyContext, date_from: date | None, date_to: date | None) -> dict:
    """Soma débitos/créditos por conta (lançamentos efectuados) no intervalo dado."""
    query = select(JournalEntryLine, JournalEntry).join(
        JournalEntry, JournalEntryLine.entry_id == JournalEntry.id).where(
        JournalEntry.company_id == ctx.company.id, JournalEntry.status == "posted")
    if date_from:
        query = query.where(JournalEntry.entry_date >= date_from)
    if date_to:
        query = query.where(JournalEntry.entry_date <= date_to)
    acc: dict[str, dict] = {}
    for line, _ in db.execute(query).all():
        a = acc.setdefault(line.account_id, {"debit": ZERO, "credit": ZERO})
        a["debit"] += line.debit
        a["credit"] += line.credit
    return acc


def _meta(db: Session, ctx: CompanyContext) -> dict:
    rows = db.execute(select(Account.id, Account.code, Account.name, Account.nature).where(
        Account.company_id == ctx.company.id)).all()
    return {r[0]: {"code": r[1], "name": r[2], "nature": r[3]} for r in rows}


def _section(agg: dict, meta: dict, natures: tuple[str, ...], credit_positive: bool) -> tuple[list[dict], Decimal]:
    lines, total = [], ZERO
    for aid, v in agg.items():
        info = meta.get(aid)
        if not info or info["nature"] not in natures:
            continue
        amount = (v["credit"] - v["debit"]) if credit_positive else (v["debit"] - v["credit"])
        if amount == 0:
            continue
        lines.append({"account_code": info["code"], "account_name": info["name"], "amount": amount})
        total += amount
    lines.sort(key=lambda r: r["account_code"] or "")
    return lines, money(total)


def financial_statements(db: Session, ctx: CompanyContext, date_from: date | None, date_to: date | None) -> dict:
    """Demonstração de Resultados (no período) e Balanço (acumulado até `date_to`)."""
    meta = _meta(db, ctx)
    period = _aggregate(db, ctx, date_from, date_to)
    cumulative = _aggregate(db, ctx, None, date_to)

    revenues, total_rev = _section(period, meta, ("income",), credit_positive=True)
    expenses, total_exp = _section(period, meta, ("expense",), credit_positive=False)
    net_result = money(total_rev - total_exp)

    assets, total_assets = _section(cumulative, meta, ("asset",), credit_positive=False)
    liabilities, total_liab = _section(cumulative, meta, ("liability",), credit_positive=True)
    equity, total_equity = _section(cumulative, meta, ("equity",), credit_positive=True)
    _, cum_rev = _section(cumulative, meta, ("income",), credit_positive=True)
    _, cum_exp = _section(cumulative, meta, ("expense",), credit_positive=False)
    result_cumulative = money(cum_rev - cum_exp)  # resultado do exercício, vai ao capital próprio
    total_liab_equity = money(total_liab + total_equity + result_cumulative)

    return {
        "date_from": date_from, "date_to": date_to or today(),
        "income_statement": {
            "revenues": revenues, "expenses": expenses,
            "total_revenues": total_rev, "total_expenses": total_exp, "net_result": net_result,
        },
        "balance_sheet": {
            "assets": assets, "liabilities": liabilities, "equity": equity,
            "total_assets": total_assets, "total_liabilities": total_liab, "total_equity": total_equity,
            "result_for_period": result_cumulative, "total_liabilities_equity": total_liab_equity,
            "balanced": total_assets == total_liab_equity,
        },
    }
