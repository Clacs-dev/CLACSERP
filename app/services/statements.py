"""Extracto de conta corrente por cliente ou fornecedor (doc. mestre §5.6).

Junta documentos, recebimentos/pagamentos e estornos por ordem de data, com saldo corrente. Cada moeda tem o
seu extracto: somar moedas diferentes daria um saldo sem significado.

O saldo é o que o parceiro deve (cliente) ou o que se lhe deve (fornecedor). Já desconta os adiantamentos,
por isso é igual à soma dos documentos em aberto menos o que está por aplicar.
"""

from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.clock import today
from app.core.deps import CompanyContext
from app.core.errors import AppError
from app.models import Customer, OpenItem, Settlement, Supplier
from app.services.lookup import get_in_company

ZERO = Decimal(0)
DOC_NAMES = {"FT": "Factura", "FR": "Factura-recibo", "ND": "Nota de débito", "NC": "Nota de crédito",
             "VFT": "Factura de fornecedor", "VDV": "Devolução a fornecedor"}


def _entries(db: Session, ctx: CompanyContext, kind: str, party_id: str) -> list[dict]:
    """Movimentos da conta. `effect` positivo aumenta a dívida, negativo diminui."""
    entries = []
    for item in db.scalars(select(OpenItem).where(
            OpenItem.company_id == ctx.company.id, OpenItem.kind == kind, OpenItem.party_id == party_id)):
        entries.append({
            "date": item.issue_date, "order": 0, "created": item.created_at, "currency": item.currency,
            "doc_type": item.source_doc_type, "doc_number": item.source_doc_number, "source_id": item.source_doc_id,
            "description": DOC_NAMES.get(item.source_doc_type, item.source_doc_type), "due_date": item.due_date,
            "effect": item.original_amount})
    receipt = kind == "receivable"
    name, doc_type = ("Recebimento", "RC") if receipt else ("Pagamento", "PG")
    for s in db.scalars(select(Settlement).where(
            Settlement.company_id == ctx.company.id, Settlement.party_id == party_id,
            Settlement.kind == ("receipt" if receipt else "payment"), Settlement.status.in_(("confirmed", "reversed")))):
        common = {"currency": s.currency, "doc_type": doc_type, "doc_number": s.doc_number, "source_id": s.id,
                  "due_date": None}
        reference = f" ({s.reference})" if s.reference else ""
        entries.append({**common, "date": s.settlement_date, "order": 1, "created": s.created_at,
                        "description": f"{name}{reference}", "effect": -s.amount})
        if s.status == "reversed":
            entries.append({**common, "date": s.reversal_date, "order": 2, "created": s.reversed_at,
                            "description": f"Estorno: {s.reversal_reason}", "effect": s.amount})
    # no mesmo dia: documentos, depois liquidações, depois estornos
    entries.sort(key=lambda e: (e["date"], e["order"], e["created"].replace(tzinfo=None), e["doc_number"] or ""))
    return entries


def account_statement(db: Session, ctx: CompanyContext, kind: str, party_id: str,
                      date_from: date | None = None, date_to: date | None = None) -> dict:
    receivable = kind == "receivable"
    party = get_in_company(db, Customer if receivable else Supplier, party_id, ctx.company.id,
                           "Cliente" if receivable else "Fornecedor")
    date_to = date_to or today()
    date_from = date_from or date(date_to.year, 1, 1)
    if date_from > date_to:
        raise AppError("accounts.bad_period", "A data inicial é posterior à final.", 422, "date_from")

    sections: dict[str, dict] = {}
    for e in _entries(db, ctx, kind, party.id):
        s = sections.setdefault(e["currency"], {
            "currency": e["currency"], "opening_balance": ZERO, "total_debit": ZERO, "total_credit": ZERO,
            "closing_balance": ZERO, "lines": []})
        if e["date"] > date_to:
            continue
        s["closing_balance"] += e["effect"]
        if e["date"] < date_from:
            s["opening_balance"] += e["effect"]
            continue
        # cliente: a dívida cresce a débito; fornecedor: cresce a crédito
        debit_side = (e["effect"] > 0) == receivable
        amount = abs(e["effect"])
        debit, credit = (amount, ZERO) if debit_side else (ZERO, amount)
        s["total_debit"] += debit
        s["total_credit"] += credit
        s["lines"].append({
            "date": e["date"], "doc_type": e["doc_type"], "doc_number": e["doc_number"], "source_id": e["source_id"],
            "description": e["description"], "due_date": e["due_date"], "debit": debit, "credit": credit,
            "balance": s["closing_balance"]})
    # uma moeda só com movimentos posteriores ao período não interessa a este extracto
    used = [s for _, s in sorted(sections.items()) if s["lines"] or s["opening_balance"]]
    return {
        "kind": kind, "party_id": party.id, "party_code": party.code, "party_nif": party.nif,
        "party_name": party.name if receivable else party.legal_name,
        "date_from": date_from, "date_to": date_to, "currencies": used}
