"""Regras de negócio de Tesouraria (doc. mestre §6, Fase 5).

Contas (bancos e caixas) com saldo; movimentos confirmados afectam o saldo; transferências internas
movem dinheiro entre contas; reconciliação marca o movimento como conferido com o extracto.
Caixas não podem ficar negativas (os bancos admitem descoberto). Sessões de caixa em `cash.py`;
importação de extractos e reconciliação bancária em `reconciliation.py`.
"""

from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.clock import today
from app.core.deps import CompanyContext
from app.core.errors import AppError
from app.models import CashSession, TreasuryAccount, TreasuryMovement, TreasuryTransfer
from app.models.base import utcnow
from app.services import audit
from app.services.lookup import ensure_unique_code, get_in_company
from app.services.series import allocate_number, ensure_series

CENT = Decimal("0.01")
ZERO = Decimal(0)


def money(value: Decimal) -> Decimal:
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def _log(db, ctx, action, entity, entity_id, changes=None, reason=None):
    audit.record(db, action=action, entity=entity, entity_id=entity_id, tenant_id=ctx.company.tenant_id,
                 company_id=ctx.company.id, user_id=ctx.user.id, changes=changes, reason=reason)


def _num(db, ctx, doc_type, year):
    return allocate_number(db, ensure_series(db, ctx.company.id, ctx.company.tenant_id, doc_type, year), ctx.company.id)


# ---------------------------------------------------------------------------
# Contas
# ---------------------------------------------------------------------------
def require_currency(expected: str, actual: str, message: str, field: str | None = None) -> None:
    """Os valores não são convertidos: só se junta dinheiro da mesma moeda."""
    if expected.upper() != actual.upper():
        raise AppError("treasury.currency_mismatch", message, 422, field)


def create_account(db: Session, ctx: CompanyContext, data) -> TreasuryAccount:
    ensure_unique_code(db, TreasuryAccount, ctx.company.id, data.code, "conta")
    account = TreasuryAccount(
        tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, created_by=ctx.user.id,
        current_balance=money(data.opening_balance or ZERO), **data.model_dump(),
    )
    account.currency = account.currency.upper()
    db.add(account)
    db.flush()
    _log(db, ctx, "create", "treasury_account", account.id, {"code": account.code, "type": account.account_type})
    return account


def update_account(db: Session, ctx: CompanyContext, account: TreasuryAccount, data) -> TreasuryAccount:
    ensure_unique_code(db, TreasuryAccount, ctx.company.id, data.code, "conta", exclude_id=account.id)
    if active_session(db, account.id) and (data.status != "active" or data.account_type != "cash"):
        raise AppError("treasury.session_active", "Feche primeiro a sessão desta caixa.", 409, "status")
    # o saldo inicial e o actual não se alteram por aqui (só código, nome, dados bancários, estado)
    exclude = {"opening_balance", "opening_date"}
    if "requires_session" not in data.model_fields_set:
        exclude.add("requires_session")  # omitir o campo não pode desligar o controlo
    exclude.add("currency")
    if "currency" in data.model_fields_set and data.currency.upper() != account.currency.upper():
        if db.scalar(select(TreasuryMovement.id).where(TreasuryMovement.account_id == account.id).limit(1)):
            raise AppError("treasury.currency_locked", "A conta já tem movimentos: a moeda não se altera.", 409, "currency")
        account.currency = data.currency.upper()
    for field, value in data.model_dump(exclude=exclude).items():
        setattr(account, field, value)
    account.updated_by = ctx.user.id
    _log(db, ctx, "update", "treasury_account", account.id, {"code": account.code})
    return account


def _active_account(db: Session, ctx: CompanyContext, account_id: str, field: str = "account_id") -> TreasuryAccount:
    account = get_in_company(db, TreasuryAccount, account_id, ctx.company.id, "Conta de tesouraria", field)
    if account.status != "active":
        raise AppError("treasury.account_inactive", f"A conta {account.code} não está activa.", 422, field)
    return account


def active_session(db: Session, account_id: str) -> CashSession | None:
    """Sessão aberta ou em conferência da caixa, se houver."""
    return db.scalar(select(CashSession).where(CashSession.account_id == account_id, CashSession.status != "closed"))


def _session_for(db: Session, account: TreasuryAccount) -> CashSession | None:
    """Sessão em que o movimento fica registado. Recusa se a caixa estiver fechada ou em conferência.

    Corre sempre depois de carregar a conta: abrir e conferir também alteram a versão da conta, por isso
    uma conferência simultânea provoca `concurrency.conflict` em vez de um movimento por contar.
    """
    if account.account_type != "cash":
        return None
    session = active_session(db, account.id)
    if session is not None and session.status == "counting":
        raise AppError("treasury.cash_counting", f"A caixa {account.code} está em conferência.", 409)
    if session is None and account.requires_session:
        raise AppError("treasury.cash_closed", f"A caixa {account.code} está fechada: abra uma sessão.", 409)
    return session


def _apply(account: TreasuryAccount, direction: int, amount: Decimal) -> None:
    new_balance = account.current_balance + direction * amount
    if direction < 0 and account.account_type == "cash" and new_balance < 0:
        raise AppError("treasury.insufficient_funds",
                       f"Saldo insuficiente na caixa {account.code}: {account.current_balance}, saída {amount}.", 409)
    account.current_balance = new_balance


# ---------------------------------------------------------------------------
# Movimentos
# ---------------------------------------------------------------------------
def create_movement(db: Session, ctx: CompanyContext, data) -> TreasuryMovement:
    account = _active_account(db, ctx, data.account_id)
    if data.amount <= 0:
        raise AppError("treasury.bad_amount", "O valor tem de ser superior a zero.", 422, "amount")
    direction = 1 if data.direction == "in" else -1
    mov = TreasuryMovement(
        tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, account_id=account.id, direction=direction,
        category=data.category or "manual", status="draft", movement_date=data.movement_date or today(),
        amount=money(data.amount), description=data.description, counterparty=data.counterparty,
        reference=data.reference, source_type="manual", created_by=ctx.user.id,
    )
    db.add(mov)
    db.flush()
    _log(db, ctx, "create", "treasury_movement", mov.id, {"account_id": account.id, "amount": str(mov.amount)})
    return mov


def confirm_movement(db: Session, ctx: CompanyContext, mov: TreasuryMovement) -> TreasuryMovement:
    if mov.status in ("confirmed", "reconciled"):
        return mov
    if mov.status != "draft":
        raise AppError("treasury.not_draft", "Só se confirmam movimentos em rascunho.", 409)
    account = db.get(TreasuryAccount, mov.account_id)
    session = _session_for(db, account)
    _apply(account, mov.direction, mov.amount)
    mov.cash_session_id = session.id if session else None
    allocated = _num(db, ctx, "TM", mov.movement_date.year)
    mov.number, mov.doc_number = allocated.number, allocated.formatted
    mov.status, mov.confirmed_at, mov.confirmed_by = "confirmed", utcnow(), ctx.user.id
    _log(db, ctx, "confirm", "treasury_movement", mov.id, {"doc_number": mov.doc_number})
    return mov


def cancel_movement(db: Session, ctx: CompanyContext, mov: TreasuryMovement, reason: str | None) -> TreasuryMovement:
    if mov.status == "reversed":
        return mov
    if mov.status != "draft":
        raise AppError("treasury.cannot_cancel",
                       "Um movimento confirmado não se anula: registe um movimento de sentido contrário.", 409)
    mov.status = "reversed"
    _log(db, ctx, "cancel", "treasury_movement", mov.id, None, reason)
    return mov


def reconcile_movement(db: Session, ctx: CompanyContext, mov: TreasuryMovement) -> TreasuryMovement:
    if mov.status == "reconciled":
        return mov
    if mov.status != "confirmed":
        raise AppError("treasury.not_confirmed", "Só se reconciliam movimentos confirmados.", 409)
    mov.status, mov.reconciled_at = "reconciled", utcnow()
    _log(db, ctx, "reconcile", "treasury_movement", mov.id, None)
    return mov


# ---------------------------------------------------------------------------
# Transferências internas (inclui depósitos e levantamentos)
# ---------------------------------------------------------------------------
def _same_currency_transfer(src: TreasuryAccount, dst: TreasuryAccount) -> None:
    require_currency(src.currency, dst.currency, f"A conta {src.code} é em {src.currency} e a {dst.code} em "
                     f"{dst.currency}: a transferência não faz câmbio.", "dest_account_id")


def create_transfer(db: Session, ctx: CompanyContext, data) -> TreasuryTransfer:
    src = _active_account(db, ctx, data.source_account_id, "source_account_id")
    dst = _active_account(db, ctx, data.dest_account_id, "dest_account_id")
    if src.id == dst.id:
        raise AppError("treasury.same_account", "A origem e o destino têm de ser diferentes.", 422, "dest_account_id")
    _same_currency_transfer(src, dst)
    if data.amount <= 0:
        raise AppError("treasury.bad_amount", "O valor tem de ser superior a zero.", 422, "amount")
    transfer = TreasuryTransfer(
        tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, source_account_id=src.id, dest_account_id=dst.id,
        amount=money(data.amount), fee=money(data.fee or ZERO), transfer_date=data.transfer_date or today(),
        status="draft", reference=data.reference, notes=data.notes, created_by=ctx.user.id,
    )
    db.add(transfer)
    db.flush()
    _log(db, ctx, "create", "treasury_transfer", transfer.id, {"amount": str(transfer.amount)})
    return transfer


def execute_transfer(db: Session, ctx: CompanyContext, transfer: TreasuryTransfer) -> TreasuryTransfer:
    if transfer.status == "executed":
        return transfer
    if transfer.status != "draft":
        raise AppError("treasury.transfer_state", "Só se executa uma transferência em rascunho.", 409)
    src = db.get(TreasuryAccount, transfer.source_account_id)
    dst = db.get(TreasuryAccount, transfer.dest_account_id)
    _same_currency_transfer(src, dst)  # rascunhos antigos ou conta alterada entretanto
    ref = f"TRF {transfer.id[:8]}"
    _post(db, ctx, src, -1, transfer.amount + transfer.fee, "transfer", f"Transferência p/ {dst.code}", transfer.id, ref)
    _post(db, ctx, dst, 1, transfer.amount, "transfer", f"Transferência de {src.code}", transfer.id, ref)
    allocated = _num(db, ctx, "TT", transfer.transfer_date.year)
    transfer.number, transfer.doc_number = allocated.number, allocated.formatted
    transfer.status, transfer.executed_at = "executed", utcnow()
    _log(db, ctx, "execute", "treasury_transfer", transfer.id, {"doc_number": transfer.doc_number})
    return transfer


def cancel_transfer(db: Session, ctx: CompanyContext, transfer: TreasuryTransfer, reason: str | None) -> TreasuryTransfer:
    if transfer.status == "cancelled":
        return transfer
    if transfer.status != "draft":
        raise AppError("treasury.transfer_state", "Só se anula uma transferência em rascunho.", 409)
    transfer.status = "cancelled"
    _log(db, ctx, "cancel", "treasury_transfer", transfer.id, None, reason)
    return transfer


def reversal_day(original: date, requested: date | None) -> date:
    """Data do estorno: hoje por omissão, nunca antes do original nem no futuro."""
    on = requested or today()
    if on < original:
        raise AppError("treasury.reversal_date", "O estorno não pode ter data anterior à do original.", 422, "reversal_date")
    if on > today():
        raise AppError("treasury.reversal_date", "O estorno não pode ter data futura.", 422, "reversal_date")
    return on


def _reverse_posting(db: Session, ctx: CompanyContext, mov: TreasuryMovement, reason: str, on: date,
                     amount: Decimal | None = None) -> TreasuryMovement:
    """Lança o movimento inverso e liga os dois. O original não se altera: ambos contam no saldo."""
    account = db.get(TreasuryAccount, mov.account_id)
    inverse = _post(db, ctx, account, -mov.direction, mov.amount if amount is None else amount, mov.category,
                    f"Estorno de {mov.doc_number}: {reason}"[:300], mov.id, mov.reference, source_type="reversal",
                    counterparty=mov.counterparty, movement_date=on)
    db.flush()
    inverse.reverses_id, mov.reversed_by_id = mov.id, inverse.id
    return inverse


def reverse_movement(db: Session, ctx: CompanyContext, mov: TreasuryMovement, reason: str,
                     on: date | None = None) -> TreasuryMovement:
    """Estorna um movimento manual confirmado e devolve o movimento inverso."""
    if mov.reversed_by_id:
        return db.get(TreasuryMovement, mov.reversed_by_id)  # idempotente
    if mov.status not in ("confirmed", "reconciled"):
        raise AppError("treasury.not_confirmed", "Só se estornam movimentos confirmados; um rascunho anula-se.", 409)
    origin = {"settlement": "Estorne o recebimento ou pagamento que lhe deu origem.",
              "transfer": "Estorne a transferência que lhe deu origem.",
              "cash_session": "O acerto de fecho de caixa não se estorna: registe um movimento de correcção.",
              "reversal": "Um estorno não se estorna: registe de novo o movimento."}.get(mov.source_type)
    if origin:
        raise AppError("treasury.cannot_reverse", origin, 409)
    inverse = _reverse_posting(db, ctx, mov, reason, reversal_day(mov.movement_date, on))
    _log(db, ctx, "reverse", "treasury_movement", mov.id, {"reversal": inverse.doc_number}, reason)
    return inverse


def reverse_transfer(db: Session, ctx: CompanyContext, transfer: TreasuryTransfer, reason: str, on: date | None = None,
                     refund_fee: bool = True) -> TreasuryTransfer:
    """Devolve o dinheiro à origem. Com refund_fee=False, os encargos continuam a ser um custo."""
    if transfer.status == "reversed":
        return transfer
    if transfer.status != "executed":
        raise AppError("treasury.transfer_state", "Só se estorna uma transferência executada.", 409)
    on = reversal_day(transfer.transfer_date, on)
    legs = db.scalars(select(TreasuryMovement).where(
        TreasuryMovement.company_id == ctx.company.id, TreasuryMovement.source_type == "transfer",
        TreasuryMovement.source_id == transfer.id).order_by(TreasuryMovement.direction.desc())).all()
    for leg in legs:  # primeiro sai do destino, que é onde o dinheiro pode já não existir
        amount = transfer.amount if leg.direction < 0 and not refund_fee else leg.amount
        _reverse_posting(db, ctx, leg, reason, on, amount)
    transfer.status, transfer.reversed_at, transfer.reversal_reason = "reversed", utcnow(), reason
    _log(db, ctx, "reverse", "treasury_transfer", transfer.id, {"refund_fee": refund_fee}, reason)
    return transfer


# ---------------------------------------------------------------------------
# Movimento confirmado interno (usado por transferências e liquidações)
# ---------------------------------------------------------------------------
def _post(db: Session, ctx: CompanyContext, account: TreasuryAccount, direction: int, amount: Decimal,
          category: str, description: str, source_id: str, reference: str | None,
          source_type: str = "transfer", counterparty: str | None = None, movement_date=None,
          session: CashSession | None = None) -> TreasuryMovement:
    """`session` só se indica no acerto de fecho, que é lançado com a caixa em conferência."""
    session = session or _session_for(db, account)
    _apply(account, direction, money(amount))
    movement_date = movement_date or today()
    allocated = _num(db, ctx, "TM", movement_date.year)
    mov = TreasuryMovement(
        tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, account_id=account.id, direction=direction,
        category=category, status="confirmed", movement_date=movement_date, amount=money(amount), description=description,
        cash_session_id=session.id if session else None,
        counterparty=counterparty, reference=reference, source_type=source_type, source_id=source_id,
        number=allocated.number, doc_number=allocated.formatted, confirmed_at=utcnow(), confirmed_by=ctx.user.id,
    )
    db.add(mov)
    return mov


def settlement_account(db: Session, ctx: CompanyContext, account_id: str, currency: str) -> TreasuryAccount:
    """Conta activa e na moeda da liquidação."""
    account = _active_account(db, ctx, account_id)
    require_currency(account.currency, currency,
                     f"A conta {account.code} é em {account.currency} e a liquidação em {currency}.", "account_id")
    return account


def post_settlement(db: Session, ctx: CompanyContext, account_id: str, kind: str, amount: Decimal, currency: str,
                    counterparty: str | None, settlement_id: str, reference: str | None) -> TreasuryMovement | None:
    """Movimento de tesouraria de um recebimento (entra) ou pagamento (sai). Idempotente por liquidação."""
    exists = db.scalar(select(TreasuryMovement.id).where(
        TreasuryMovement.company_id == ctx.company.id, TreasuryMovement.source_type == "settlement",
        TreasuryMovement.source_id == settlement_id))
    if exists:
        return None
    account = settlement_account(db, ctx, account_id, currency)
    direction = 1 if kind == "receipt" else -1
    category = "receipt" if kind == "receipt" else "payment"
    return _post(db, ctx, account, direction, amount, category,
                 "Recebimento" if kind == "receipt" else "Pagamento", settlement_id, reference,
                 source_type="settlement", counterparty=counterparty)


def reverse_settlement_posting(db: Session, ctx: CompanyContext, settlement_id: str, reason: str, on: date) -> None:
    """Estorna o movimento de uma liquidação, se ela mexeu em dinheiro."""
    mov = db.scalar(select(TreasuryMovement).where(
        TreasuryMovement.company_id == ctx.company.id, TreasuryMovement.source_type == "settlement",
        TreasuryMovement.source_id == settlement_id))
    if mov is not None and not mov.reversed_by_id:
        _reverse_posting(db, ctx, mov, reason, on)
