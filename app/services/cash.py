"""Sessões de caixa (doc. mestre §6.4): abertura com fundo, reforço e sangria, conferência e fecho.

O saldo da caixa continua a ser o da conta de tesouraria. A sessão diz quem respondeu por ela, entre que
momentos, e que diferença se encontrou ao contar o dinheiro.
"""

from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.clock import today
from app.core.deps import CompanyContext
from app.core.errors import AppError
from app.models import CashSession, TreasuryAccount, TreasuryMovement, TreasuryTransfer
from app.models.base import utcnow
from app.schemas.treasury import TransferIn
from app.services import treasury
from app.services.treasury import ZERO, _log, money


def _touch(ctx: CompanyContext, account: TreasuryAccount) -> None:
    """Muda a versão da conta, para chocar com movimentos simultâneos na mesma caixa."""
    account.updated_at, account.updated_by = utcnow(), ctx.user.id


def open_session(db: Session, ctx: CompanyContext, data) -> CashSession:
    account = treasury._active_account(db, ctx, data.account_id)
    if account.account_type != "cash":
        raise AppError("treasury.not_cash", "Só as caixas têm sessões.", 422, "account_id")
    if treasury.active_session(db, account.id):
        raise AppError("treasury.session_active", f"A caixa {account.code} já tem uma sessão por fechar.", 409)
    amount = money(data.opening_amount)
    if amount != account.current_balance:
        raise AppError(
            "treasury.opening_mismatch",
            f"O fundo contado ({amount}) não coincide com o saldo da caixa ({account.current_balance}). "
            "Registe um movimento ou uma transferência para o acertar antes de abrir.", 409, "opening_amount")
    allocated = treasury._num(db, ctx, "SCX", today().year)
    session = CashSession(
        tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, account_id=account.id, status="open",
        number=allocated.number, doc_number=allocated.formatted, opened_at=utcnow(), opened_by=ctx.user.id,
        opening_amount=amount, notes=data.notes, created_by=ctx.user.id,
    )
    db.add(session)
    _touch(ctx, account)
    db.flush()
    _log(db, ctx, "open", "cash_session", session.id, {"account": account.code, "opening_amount": str(amount)})
    return session


def move_cash(db: Session, ctx: CompanyContext, session: CashSession, data, direction: int) -> TreasuryTransfer:
    """Reforço (+1, entra dinheiro de outra conta) ou sangria (−1, sai para outra conta)."""
    if session.status != "open":
        raise AppError("treasury.session_state", "A sessão de caixa não está aberta.", 409)
    src, dst = (data.other_account_id, session.account_id) if direction > 0 else (session.account_id, data.other_account_id)
    transfer = treasury.create_transfer(db, ctx, TransferIn(
        source_account_id=src, dest_account_id=dst, amount=data.amount, reference=data.reference,
        notes=data.notes or ("Reforço de caixa" if direction > 0 else "Sangria de caixa")))
    return treasury.execute_transfer(db, ctx, transfer)


def count_session(db: Session, ctx: CompanyContext, session: CashSession, data) -> CashSession:
    """Regista o dinheiro contado e põe a caixa em conferência. Pode repetir-se até ao fecho."""
    if session.status not in ("open", "counting"):
        raise AppError("treasury.session_state", "A sessão de caixa já está fechada.", 409)
    counted = data.counted_amount
    if data.denominations:
        total = sum((d.value * d.quantity for d in data.denominations), ZERO)
        if counted is not None and money(counted) != money(total):
            raise AppError("treasury.count_mismatch",
                           f"As notas e moedas somam {money(total)}, mas foi indicado {money(counted)}.", 422, "counted_amount")
        counted = total
    if counted is None:
        raise AppError("treasury.count_required", "Indique o valor contado ou as notas e moedas.", 422, "counted_amount")
    account = db.get(TreasuryAccount, session.account_id)
    session.status = "counting"
    session.expected_amount = account.current_balance
    session.counted_amount = money(counted)
    session.difference = session.counted_amount - session.expected_amount
    session.denominations = [d.model_dump(mode="json") for d in data.denominations] or None
    session.counted_by = ctx.user.id
    _touch(ctx, account)
    _log(db, ctx, "count", "cash_session", session.id,
         {"expected": str(session.expected_amount), "counted": str(session.counted_amount)})
    return session


def resume_session(db: Session, ctx: CompanyContext, session: CashSession) -> CashSession:
    """Desiste da conferência e volta a aceitar movimentos."""
    if session.status == "open":
        return session
    if session.status != "counting":
        raise AppError("treasury.session_state", "A sessão de caixa já está fechada.", 409)
    session.status = "open"
    session.expected_amount = session.counted_amount = session.counted_by = session.denominations = None
    session.difference = ZERO
    _log(db, ctx, "resume", "cash_session", session.id)
    return session


def close_session(db: Session, ctx: CompanyContext, session: CashSession, reason: str | None) -> CashSession:
    """Fecha com o valor contado. Uma diferença exige justificação e gera o movimento que acerta a caixa."""
    if session.status == "closed":
        return session
    if session.status != "counting":
        raise AppError("treasury.session_state", "Conte o dinheiro antes de fechar a caixa.", 409)
    reason = (reason or "").strip() or None
    if session.difference != 0:
        if not reason:
            raise AppError("treasury.reason_required",
                           f"Há uma diferença de {session.difference}: indique a justificação.", 422, "reason")
        account = db.get(TreasuryAccount, session.account_id)
        mov = treasury._post(
            db, ctx, account, 1 if session.difference > 0 else -1, abs(session.difference), "cash_difference",
            "Sobra de caixa" if session.difference > 0 else "Quebra de caixa", session.id, session.doc_number,
            source_type="cash_session", session=session)
        db.flush()
        session.difference_movement_id, session.difference_reason = mov.id, reason
    session.status, session.closed_at, session.closed_by = "closed", utcnow(), ctx.user.id
    _log(db, ctx, "close", "cash_session", session.id, {"difference": str(session.difference)}, reason)
    return session


def session_view(db: Session, session: CashSession) -> dict:
    """Sessão com os totais dos seus movimentos (o acerto de fecho não conta como entrada nem saída)."""
    movements = db.scalars(select(TreasuryMovement).where(
        TreasuryMovement.cash_session_id == session.id, TreasuryMovement.category != "cash_difference")).all()
    total_in: Decimal = sum((m.amount for m in movements if m.direction > 0), ZERO)
    total_out: Decimal = sum((m.amount for m in movements if m.direction < 0), ZERO)
    view = {c.key: getattr(session, c.key) for c in CashSession.__table__.columns}
    view.update(total_in=total_in, total_out=total_out)
    if view["expected_amount"] is None:
        view["expected_amount"] = session.opening_amount + total_in - total_out
    return view
