"""Reconciliação bancária (doc. mestre §6.4 e §6.5).

Importa-se o extracto, o sistema propõe as correspondências sem ambiguidade, o utilizador trata do resto e
fecha. O saldo reconciliado (saldo inicial da conta + movimentos conferidos) tem de dar o saldo final do banco;
se não der, a diferença só se aceita com justificação.
"""

import hashlib
import re
from collections import Counter, defaultdict
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.deps import CompanyContext
from app.core.errors import AppError
from app.models import BankStatement, BankStatementLine, ReconciliationMatch, TreasuryAccount, TreasuryMovement
from app.models.base import utcnow
from app.services import events, treasury
from app.services.lookup import get_in_company
from app.services.statement_parser import parse_statement
from app.services.treasury import ZERO, _log, money

EDITABLE = ("in_progress", "with_differences", "validated")
REFERENCE_WINDOW = timedelta(days=30)


def _touch(ctx: CompanyContext, obj) -> None:
    obj.updated_at, obj.updated_by = utcnow(), ctx.user.id


def _editable(ctx: CompanyContext, statement: BankStatement) -> None:
    """Exige um extracto por fechar e reabre a validação: qualquer mudança obriga a validar de novo."""
    if statement.status not in EDITABLE:
        raise AppError("treasury.statement_state", "Este extracto já está fechado ou anulado.", 409)
    statement.status, statement.difference = "in_progress", None
    _touch(ctx, statement)


# ---------------------------------------------------------------------------
# Importação
# ---------------------------------------------------------------------------
def import_statement(db: Session, ctx: CompanyContext, account_id: str, file_name: str, content: bytes,
                     closing_balance: Decimal | None = None, decimal_sep: str | None = None) -> BankStatement:
    account = treasury._active_account(db, ctx, account_id)
    if account.account_type != "bank":
        raise AppError("treasury.not_bank", "Só as contas bancárias têm extractos.", 422, "account_id")
    file_hash = hashlib.sha256(content).hexdigest()
    others = db.scalars(select(BankStatement).where(
        BankStatement.account_id == account.id, BankStatement.status != "cancelled")).all()
    if any(s.file_hash == file_hash for s in others):
        raise AppError("treasury.statement_duplicate", "Este ficheiro já foi importado nesta conta.", 409, "file")

    parsed = parse_statement(content, decimal_sep)
    if parsed.currency and parsed.currency.upper() != account.currency.upper():
        raise AppError("treasury.statement_currency",
                       f"O extracto é em {parsed.currency} e a conta em {account.currency}.", 422, "file")
    if closing_balance is None:
        closing_balance = parsed.closing_balance
    if closing_balance is None:
        raise AppError("treasury.closing_required", "O ficheiro não traz o saldo final: indique-o.", 422, "closing_balance")
    closing = money(closing_balance)
    opening = closing - sum((line.amount for line in parsed.lines), ZERO)

    start, end = parsed.period_start, parsed.period_end
    # O último dia de um extracto pode ser o primeiro do seguinte; mais do que isso repetiria movimentos.
    if any(start < s.period_end and end > s.period_start for s in others):
        raise AppError("treasury.statement_overlap", "Já existe um extracto que cobre parte deste período.", 409, "file")
    before = [s for s in others if s.period_end <= start]
    if before:
        previous = max(before, key=lambda s: (s.period_end, s.created_at))
        if previous.closing_balance != opening:
            raise AppError(
                "treasury.statement_gap",
                f"O saldo inicial ({opening}) não continua o do extracto anterior ({previous.closing_balance}, até "
                f"{previous.period_end:%d/%m/%Y}). Falta um extracto ou o saldo final está errado.", 409, "closing_balance")

    statement = BankStatement(
        tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, account_id=account.id,
        file_name=file_name[:200], file_hash=file_hash, file_format=parsed.file_format, period_start=start,
        period_end=end, opening_balance=opening, closing_balance=closing, status="in_progress", created_by=ctx.user.id,
        lines=[BankStatementLine(line_no=i, line_date=ln.line_date, amount=ln.amount, description=ln.description,
                                 reference=ln.reference, external_id=ln.external_id)
               for i, ln in enumerate(parsed.lines, 1)],
    )
    db.add(statement)
    _touch(ctx, account)  # duas importações simultâneas na mesma conta não podem passar ambas
    db.flush()
    _log(db, ctx, "import", "bank_statement", statement.id,
         {"account": account.code, "file": statement.file_name, "lines": len(statement.lines)})
    return statement


def cancel_statement(db: Session, ctx: CompanyContext, statement: BankStatement, reason: str | None) -> BankStatement:
    if statement.status == "cancelled":
        return statement
    _editable(ctx, statement)
    for match_id in db.scalars(select(ReconciliationMatch.id).where(ReconciliationMatch.statement_id == statement.id)).all():
        _release(db, statement, match_id)
    statement.status = "cancelled"
    _log(db, ctx, "cancel", "bank_statement", statement.id, None, reason)
    return statement


# ---------------------------------------------------------------------------
# Correspondências
# ---------------------------------------------------------------------------
def _open_movements(db: Session, account_id: str) -> list[TreasuryMovement]:
    """Movimentos confirmados da conta que ainda não foram conferidos com nenhum extracto."""
    return list(db.scalars(select(TreasuryMovement).where(
        TreasuryMovement.account_id == account_id, TreasuryMovement.status == "confirmed",
        TreasuryMovement.match_id.is_(None)).order_by(TreasuryMovement.movement_date, TreasuryMovement.created_at)))


def _signed(mov: TreasuryMovement) -> Decimal:
    return mov.direction * mov.amount


def _link(db: Session, ctx: CompanyContext, statement: BankStatement, lines, movements, method: str) -> ReconciliationMatch:
    match = ReconciliationMatch(
        tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, statement_id=statement.id, method=method,
        created_by=ctx.user.id)
    db.add(match)
    db.flush()
    for line in lines:
        line.match_id = match.id
    for mov in movements:
        mov.match_id, mov.status, mov.reconciled_at = match.id, "reconciled", utcnow()
    return match


def _release(db: Session, statement: BankStatement, match_id: str) -> None:
    for line in statement.lines:
        if line.match_id == match_id:
            line.match_id = None
    for mov in db.scalars(select(TreasuryMovement).where(TreasuryMovement.match_id == match_id)).all():
        mov.match_id, mov.status, mov.reconciled_at = None, "confirmed", None


def _token(text: str | None) -> str:
    return re.sub(r"[^A-Z0-9]", "", (text or "").upper())


def _same_reference(line: BankStatementLine, mov: TreasuryMovement) -> bool:
    """A referência ou o número do movimento aparece, inteiro, na linha do banco."""
    haystack = re.sub(r"[^A-Z0-9]+", " ", f"{line.reference or ''} {line.description or ''}".upper())
    for ref in (mov.reference, mov.doc_number):
        token = _token(ref)
        if len(token) < 4 or not re.search(r"\d", token):
            continue
        # aceita separadores diferentes («FT A2026/1» = «FTA2026-1») mas não «...1» dentro de «...12»
        if re.search(r"(?<![A-Z0-9])" + r"\s*".join(token) + r"(?![A-Z0-9])", haystack):
            return True
    return False


def auto_match(db: Session, ctx: CompanyContext, statement: BankStatement, tolerance_days: int) -> int:
    """Liga primeiro por valor e referência, depois por valor e data. Havendo mais de uma hipótese, não escolhe."""
    _editable(ctx, statement)
    tolerance = timedelta(days=tolerance_days)
    movements = _open_movements(db, statement.account_id)
    lines = [ln for ln in statement.lines if ln.match_id is None]
    done = 0
    rules = (
        ("reference", lambda ln, m: abs(ln.line_date - m.movement_date) <= REFERENCE_WINDOW and _same_reference(ln, m)),
        ("date_amount", lambda ln, m: abs(ln.line_date - m.movement_date) <= tolerance),
    )
    for method, fits in rules:
        by_amount = defaultdict(list)
        for mov in movements:
            if mov.match_id is None:
                by_amount[_signed(mov)].append(mov)
        options = {ln.id: [m for m in by_amount[ln.amount] if fits(ln, m)] for ln in lines if ln.match_id is None}
        wanted = Counter(m.id for found in options.values() for m in found)
        for line in lines:
            found = options.get(line.id, [])
            if len(found) == 1 and wanted[found[0].id] == 1:
                _link(db, ctx, statement, [line], found, method)
                done += 1
    _log(db, ctx, "auto_match", "bank_statement", statement.id, {"matched": done})
    return done


def _lines(statement: BankStatement, line_ids: list[str]) -> list[BankStatementLine]:
    by_id = {ln.id: ln for ln in statement.lines}
    lines = []
    for line_id in dict.fromkeys(line_ids):
        line = by_id.get(line_id)
        if line is None:
            raise AppError("treasury.line_not_found", "Linha que não faz parte deste extracto.", 422, "line_ids")
        if line.match_id:
            raise AppError("treasury.already_matched", f"A linha {line.line_no} já está conferida.", 409, "line_ids")
        lines.append(line)
    return lines


def manual_match(db: Session, ctx: CompanyContext, statement: BankStatement, data) -> ReconciliationMatch:
    """Liga linhas e movimentos escolhidos à mão. Podem ser vários de cada lado, desde que a soma seja igual.

    Sem linhas, os movimentos têm de se anular entre si: é o caso de um engano e do seu estorno, que o banco
    nunca chegou a ver.
    """
    _editable(ctx, statement)
    lines = _lines(statement, data.line_ids)
    movements = []
    for mid in dict.fromkeys(data.movement_ids):
        mov = get_in_company(db, TreasuryMovement, mid, ctx.company.id, "Movimento", "movement_ids")
        if mov.account_id != statement.account_id:
            raise AppError("treasury.wrong_account", "O movimento é de outra conta.", 422, "movement_ids")
        if mov.match_id:
            raise AppError("treasury.already_matched", f"O movimento {mov.doc_number} já está conferido.", 409, "movement_ids")
        if mov.status != "confirmed":
            raise AppError("treasury.not_confirmed", "Só se reconciliam movimentos confirmados.", 409, "movement_ids")
        movements.append(mov)
    bank, books = sum((ln.amount for ln in lines), ZERO), sum((_signed(m) for m in movements), ZERO)
    if bank != books:
        raise AppError("treasury.match_amount", f"As somas não coincidem: banco {bank}, movimentos {books}.", 409)
    match = _link(db, ctx, statement, lines, movements, "manual" if lines else "netted")
    _log(db, ctx, "match", "bank_statement", statement.id, {"match": match.id, "amount": str(bank)})
    return match


def movement_from_line(db: Session, ctx: CompanyContext, statement: BankStatement, line_id: str, data) -> ReconciliationMatch:
    """Regista um movimento que só o banco conhecia (comissão, juro…) e dá logo a linha por conferida."""
    _editable(ctx, statement)
    line = _lines(statement, [line_id])[0]
    account = treasury._active_account(db, ctx, statement.account_id)
    mov = treasury._post(
        db, ctx, account, 1 if line.amount > 0 else -1, abs(line.amount), data.category,
        data.description or line.description or "Movimento do banco", line.id, (line.reference or "")[:60] or None,
        source_type="bank_statement", movement_date=line.line_date)
    db.flush()
    match = _link(db, ctx, statement, [line], [mov], "bank_origin")
    _log(db, ctx, "bank_movement", "bank_statement", statement.id, {"movement": mov.doc_number, "category": data.category})
    return match


def unmatch(db: Session, ctx: CompanyContext, statement: BankStatement, match_id: str) -> BankStatement:
    """Desfaz uma correspondência. Um movimento criado a partir do banco mantém-se: o dinheiro mexeu mesmo."""
    _editable(ctx, statement)
    match = db.get(ReconciliationMatch, match_id)
    if match is None or match.statement_id != statement.id:
        raise AppError("treasury.match_not_found", "Correspondência não encontrada neste extracto.", 404)
    _release(db, statement, match_id)
    _log(db, ctx, "unmatch", "bank_statement", statement.id, {"match": match_id})
    return statement


# ---------------------------------------------------------------------------
# Validação e fecho
# ---------------------------------------------------------------------------
def reconciled_balance(db: Session, statement: BankStatement) -> Decimal:
    """Saldo inicial da conta + movimentos conferidos até ao fim deste extracto."""
    account = db.get(TreasuryAccount, statement.account_id)
    earlier = select(ReconciliationMatch.id).join(
        BankStatement, BankStatement.id == ReconciliationMatch.statement_id).where(
        BankStatement.account_id == statement.account_id, BankStatement.status != "cancelled",
        or_(BankStatement.period_end < statement.period_end,
            (BankStatement.period_end == statement.period_end) & (BankStatement.created_at <= statement.created_at)))
    movements = db.scalars(select(TreasuryMovement).where(
        TreasuryMovement.account_id == statement.account_id,
        or_(TreasuryMovement.match_id.in_(earlier),
            # marcados à mão, sem extracto (movimentos anteriores à primeira importação)
            (TreasuryMovement.match_id.is_(None)) & (TreasuryMovement.status == "reconciled")
            & (TreasuryMovement.movement_date <= statement.period_end)))).all()
    return account.opening_balance + sum((_signed(m) for m in movements), ZERO)


def validate_statement(db: Session, ctx: CompanyContext, statement: BankStatement) -> BankStatement:
    _editable(ctx, statement)
    pending = sum(1 for ln in statement.lines if ln.match_id is None)
    if pending:
        raise AppError("treasury.lines_pending", f"Faltam conferir {pending} linha(s) do extracto.", 409)
    statement.difference = statement.closing_balance - reconciled_balance(db, statement)
    statement.status = "with_differences" if statement.difference else "validated"
    _log(db, ctx, "validate", "bank_statement", statement.id, {"difference": str(statement.difference)})
    return statement


def close_statement(db: Session, ctx: CompanyContext, statement: BankStatement, reason: str | None) -> BankStatement:
    if statement.status == "closed":
        return statement
    if statement.status not in ("validated", "with_differences"):
        raise AppError("treasury.statement_state", "Valide a reconciliação antes de a fechar.", 409)
    reason = (reason or "").strip() or None
    # um extracto anterior pode ter mudado depois da validação
    difference = statement.closing_balance - reconciled_balance(db, statement)
    if difference != statement.difference:
        raise AppError("treasury.revalidate", "Os movimentos conferidos mudaram: valide de novo.", 409)
    if difference and not reason:
        raise AppError("treasury.reason_required", f"Há uma diferença de {difference}: indique a justificação.", 422, "reason")
    statement.status, statement.closed_at, statement.closed_by = "closed", utcnow(), ctx.user.id
    statement.difference_reason = reason
    events.emit(db, ctx.company, "BankStatementReconciled", "bank_statement", statement.id, {
        "account_id": statement.account_id, "period_end": statement.period_end.isoformat(),
        "closing_balance": str(statement.closing_balance), "difference": str(difference)})
    _log(db, ctx, "close", "bank_statement", statement.id, {"difference": str(difference)}, reason)
    return statement


def statement_view(db: Session, statement: BankStatement) -> dict:
    """Extracto com as linhas, o que falta conferir e os movimentos do ERP que o banco ainda não mostra."""
    view = {c.key: getattr(statement, c.key) for c in BankStatement.__table__.columns}
    outstanding = [] if statement.status == "cancelled" else [
        m for m in _open_movements(db, statement.account_id) if m.movement_date <= statement.period_end]
    view.update(
        lines=statement.lines, pending_lines=sum(1 for ln in statement.lines if ln.match_id is None),
        reconciled_balance=reconciled_balance(db, statement), outstanding_movements=outstanding)
    return view
