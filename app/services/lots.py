"""Lotes, números de série e validades (doc. mestre §8).

Cada artigo diz como é rastreado (`Item.tracking`): `none`, `lot` (lote) ou `serial` (número de série: um lote
de uma só unidade). Nos artigos rastreados, a soma dos saldos por lote é sempre igual ao saldo do armazém,
porque todas as entradas e saídas passam por `move()`.

As linhas dos documentos guardam os lotes em `lots`: [{code, quantity, expiry_date, manufactured_on}].
Nas saídas por lote podem vir vazios: saem primeiro os que expiram antes (FEFO). Os números de série
indicam-se sempre, porque só quem expede sabe que unidade saiu.
"""

from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.clock import today
from app.core.deps import CompanyContext
from app.core.errors import AppError
from app.models import Item, LotBalance, StockBalance, StockLot, StockMovementLine, StockMovementLot
from app.models.base import utcnow
from app.services import audit, locations

ZERO = Decimal(0)


# ---------------------------------------------------------------------------
# Lotes indicados pelo utilizador
# ---------------------------------------------------------------------------
def _get(pick, name: str):
    return pick.get(name) if isinstance(pick, dict) else getattr(pick, name, None)


def _as_date(value) -> date | None:
    return date.fromisoformat(value) if isinstance(value, str) else value


def as_json(code: str, quantity: Decimal, expiry_date: date | None = None, manufactured_on: date | None = None) -> dict:
    return {
        "code": code, "quantity": str(quantity),
        "expiry_date": expiry_date.isoformat() if expiry_date else None,
        "manufactured_on": manufactured_on.isoformat() if manufactured_on else None,
    }


def total(picks: list[dict] | None) -> Decimal:
    return sum((Decimal(p["quantity"]) for p in picks or []), ZERO)


def check(item: Item, quantity: Decimal, picks, *, required: bool, field: str = "lots") -> list[dict] | None:
    """Valida os lotes indicados para uma linha e devolve-os em formato guardável (None se não vierem)."""
    if item.tracking == "none":
        if picks:
            raise AppError("inventory.lots_not_tracked", f"O artigo {item.code} não é gerido por lote nem número de série.", 422, field)
        return None
    if not picks:
        if required and quantity > 0:
            what = "os números de série" if item.tracking == "serial" else "os lotes"
            raise AppError("inventory.lots_required", f"{item.code}: indique {what}.", 422, field)
        return None
    out, seen = [], set()
    for p in picks:
        code, qty = _get(p, "code").strip(), Decimal(_get(p, "quantity"))
        if not code or qty <= 0:
            raise AppError("inventory.bad_lot", f"{item.code}: cada lote exige código e quantidade positiva.", 422, field)
        if code in seen:
            raise AppError("inventory.lot_repeated", f"{item.code}: o lote/série {code} está repetido.", 422, field)
        if item.tracking == "serial" and qty != 1:
            raise AppError("inventory.serial_quantity", f"{item.code}: o número de série {code} corresponde a uma só unidade.", 422, field)
        seen.add(code)
        out.append(as_json(code, qty, _as_date(_get(p, "expiry_date")), _as_date(_get(p, "manufactured_on"))))
    if total(out) != quantity:
        raise AppError("inventory.lots_quantity", f"{item.code}: os lotes somam {total(out)} e a linha tem {quantity}.", 422, field)
    return out


def find(db: Session, item: Item, code: str) -> StockLot | None:
    return db.scalar(select(StockLot).where(
        StockLot.company_id == item.company_id, StockLot.item_id == item.id, StockLot.code == code))


def check_new(db: Session, item: Item, picks: list[dict] | None, *, field: str = "lots", refuse_expired: bool = False) -> None:
    """Regras de entrada: validade obrigatória quando o artigo a exige e coerente com a do lote já conhecido."""
    for p in picks or []:
        lot, given = find(db, item, p["code"]), _as_date(p["expiry_date"])
        if lot is not None and lot.expiry_date and given and lot.expiry_date != given:
            raise AppError("inventory.lot_expiry_mismatch",
                           f"{item.code}: o lote {lot.code} já existe com validade {lot.expiry_date:%d/%m/%Y}.", 409, field)
        expiry = given or (lot.expiry_date if lot else None)
        if item.expiry_control and expiry is None:
            raise AppError("inventory.expiry_required", f"{item.code}: indique a validade do lote {p['code']}.", 422, field)
        if refuse_expired and expiry and expiry < today():
            raise AppError("inventory.lot_expired", f"{item.code}: o lote {p['code']} expirou em {expiry:%d/%m/%Y}.", 409, field)


# ---------------------------------------------------------------------------
# Entradas e saídas
# ---------------------------------------------------------------------------
def _lot_balance(db: Session, item: Item, warehouse_id: str, lot: StockLot, user_id: str) -> LotBalance:
    bal = db.scalar(select(LotBalance).where(LotBalance.warehouse_id == warehouse_id, LotBalance.lot_id == lot.id))
    if bal is None:
        bal = LotBalance(tenant_id=item.tenant_id, company_id=item.company_id, warehouse_id=warehouse_id,
                         item_id=item.id, lot_id=lot.id, quantity=ZERO, created_by=user_id)
        db.add(bal)
        db.flush()
    return bal


def _unusable_reason(lot: StockLot) -> str | None:
    if lot.status == "blocked":
        return "blocked"
    return "expired" if lot.expiry_date and lot.expiry_date < today() else None


def _fefo(db: Session, item: Item, warehouse_id: str, quantity: Decimal) -> list[tuple[StockLot, Decimal]]:
    """Escolhe os lotes a expedir: primeiro o que expira antes; sem validade, o mais antigo."""
    rows = db.execute(select(StockLot, LotBalance).join(LotBalance, LotBalance.lot_id == StockLot.id).where(
        LotBalance.warehouse_id == warehouse_id, LotBalance.item_id == item.id, LotBalance.quantity > 0)).all()
    usable = sorted((r for r in rows if _unusable_reason(r[0]) is None),
                    key=lambda r: (r[0].expiry_date or date.max, r[0].created_at, r[0].code))
    chosen, missing = [], quantity
    for lot, bal in usable:
        if missing <= 0:
            break
        take = min(bal.quantity, missing)
        chosen.append((lot, take))
        missing -= take
    if missing > 0:
        raise AppError(
            "inventory.lots_insufficient",
            f"{item.code}: só há {quantity - missing} em lotes utilizáveis, pedido {quantity} "
            "(os lotes expirados ou bloqueados não contam).", 409)
    return chosen


def _take(db: Session, item: Item, picks: list[dict], sale: bool) -> list[tuple[StockLot, Decimal]]:
    chosen = []
    for p in picks:
        lot = find(db, item, p["code"])
        if lot is None:
            raise AppError("inventory.lot_not_found", f"{item.code}: o lote/série {p['code']} não existe.", 422, "lots")
        reason = _unusable_reason(lot) if sale else None
        if reason == "blocked":
            raise AppError("inventory.lot_blocked", f"{item.code}: o lote {lot.code} está bloqueado ({lot.block_reason}).", 409, "lots")
        if reason == "expired":
            raise AppError("inventory.lot_expired", f"{item.code}: o lote {lot.code} expirou em {lot.expiry_date:%d/%m/%Y}.", 409, "lots")
        chosen.append((lot, Decimal(p["quantity"])))
    return chosen


def _receive(db: Session, ctx: CompanyContext, item: Item, picks: list[dict]) -> list[tuple[StockLot, Decimal]]:
    chosen = []
    for p in picks:
        lot = find(db, item, p["code"])
        if lot is None:
            lot = StockLot(tenant_id=item.tenant_id, company_id=item.company_id, item_id=item.id, code=p["code"],
                           status="active", created_by=ctx.user.id)
            db.add(lot)
        lot.expiry_date = lot.expiry_date or _as_date(p["expiry_date"])
        lot.manufactured_on = lot.manufactured_on or _as_date(p["manufactured_on"])
        db.flush()
        if item.tracking == "serial":
            if db.scalar(select(LotBalance.id).where(LotBalance.lot_id == lot.id, LotBalance.quantity > 0).limit(1)):
                raise AppError("inventory.serial_in_stock", f"{item.code}: o número de série {lot.code} já está em stock.", 409, "lots")
            lot.updated_at = utcnow()  # muda a versão: duas entradas simultâneas da mesma série dão conflito
        chosen.append((lot, Decimal(p["quantity"])))
    return chosen


def move(db: Session, ctx: CompanyContext, item: Item | None, warehouse_id: str, line: StockMovementLine, picks,
         *, sale: bool = False, refuse_expired: bool = False, places: list[dict] | None = None) -> list[dict] | None:
    """Aplica aos lotes e às localizações a entrada/saída de `line`, já aplicada ao saldo do armazém."""
    if item is None:
        return None
    used = _move_lots(db, ctx, item, warehouse_id, line, picks, sale=sale, refuse_expired=refuse_expired)
    locations.apply(db, item, warehouse_id, line, places)
    return used


def _move_lots(db: Session, ctx: CompanyContext, item: Item, warehouse_id: str, line: StockMovementLine, picks,
               *, sale: bool, refuse_expired: bool) -> list[dict] | None:
    """Aplica aos lotes a entrada/saída de `line` (já aplicada ao saldo do armazém) e regista-os nela.

    `sale`: saída para uso normal, que não pode levar lotes expirados ou bloqueados. Os acertos, devoluções a
    fornecedor e transferências podem, se os indicarem, porque é assim que se retiram de circulação."""
    inbound = line.direction > 0
    picks = check(item, line.quantity, picks, required=inbound or item.tracking == "serial")
    if item.tracking == "none":
        return None
    if inbound:
        check_new(db, item, picks, refuse_expired=refuse_expired)
        chosen = _receive(db, ctx, item, picks)
    else:
        chosen = _take(db, item, picks, sale) if picks else _fefo(db, item, warehouse_id, line.quantity)
    used = []
    for lot, qty in chosen:
        bal = _lot_balance(db, item, warehouse_id, lot, ctx.user.id)
        novo = bal.quantity + line.direction * qty
        if novo < 0:
            raise AppError("inventory.insufficient_stock",
                           f"Stock insuficiente de {item.code}, lote/série {lot.code}: existem {bal.quantity}, pedido {qty}.", 409)
        bal.quantity = novo
        line.lot_moves.append(StockMovementLot(lot_id=lot.id, quantity=qty))
        used.append(as_json(lot.code, qty, lot.expiry_date, lot.manufactured_on))
    line.lots = used
    db.flush()  # a sessão não faz autoflush: a linha seguinte tem de ver estes saldos
    return used


# ---------------------------------------------------------------------------
# Consultas
# ---------------------------------------------------------------------------
def snapshot(db: Session, warehouse_id: str, item_id: str) -> list[dict]:
    """Lotes com saldo do artigo no armazém (fotografia para a contagem)."""
    rows = db.execute(select(StockLot, LotBalance.quantity).join(LotBalance, LotBalance.lot_id == StockLot.id).where(
        LotBalance.warehouse_id == warehouse_id, LotBalance.item_id == item_id, LotBalance.quantity > 0)
        .order_by(StockLot.code)).all()
    return [as_json(lot.code, qty, lot.expiry_date, lot.manufactured_on) for lot, qty in rows]


def unusable(db: Session, company_id: str, warehouse_id: str | None = None, item_id: str | None = None) -> dict[tuple[str, str], Decimal]:
    """Quantidade em lotes expirados ou bloqueados, por (armazém, artigo): existe, mas não se pode vender."""
    query = select(StockLot, LotBalance).join(LotBalance, LotBalance.lot_id == StockLot.id).where(
        LotBalance.company_id == company_id, LotBalance.quantity > 0,
        (StockLot.status == "blocked") | (StockLot.expiry_date < today()))
    if warehouse_id:
        query = query.where(LotBalance.warehouse_id == warehouse_id)
    if item_id:
        query = query.where(LotBalance.item_id == item_id)
    out: dict[tuple[str, str], Decimal] = {}
    for _, bal in db.execute(query):
        key = (bal.warehouse_id, bal.item_id)
        out[key] = out.get(key, ZERO) + bal.quantity
    return out


def expiry_alerts(db: Session, company_id: str, days: int | None = None, warehouse_id: str | None = None) -> list[dict]:
    """Lotes com stock já expirados ou que expiram no prazo (o pedido, senão o de aviso de cada artigo)."""
    query = (
        select(StockLot, LotBalance, Item, StockBalance.avg_cost)
        .join(LotBalance, LotBalance.lot_id == StockLot.id).join(Item, Item.id == StockLot.item_id)
        .join(StockBalance, (StockBalance.company_id == LotBalance.company_id)
              & (StockBalance.warehouse_id == LotBalance.warehouse_id) & (StockBalance.item_id == LotBalance.item_id))
        .where(LotBalance.company_id == company_id, LotBalance.quantity > 0, StockLot.expiry_date.is_not(None))
    )
    if warehouse_id:
        query = query.where(LotBalance.warehouse_id == warehouse_id)
    if days is not None:
        query = query.where(StockLot.expiry_date <= today() + timedelta(days=days))
    out = []
    for lot, bal, item, cost in db.execute(query.order_by(StockLot.expiry_date, StockLot.code)):
        left = (lot.expiry_date - today()).days
        if days is None and left > item.expiry_alert_days:
            continue
        out.append({
            "lot_id": lot.id, "code": lot.code, "item_id": item.id, "item_code": item.code,
            "description": item.description, "warehouse_id": bal.warehouse_id, "quantity": bal.quantity,
            "value": (bal.quantity * cost).quantize(Decimal("0.01")), "expiry_date": lot.expiry_date,
            "days_left": left, "expired": left < 0, "status": lot.status,
        })
    return out


# ---------------------------------------------------------------------------
# Gestão do lote e do rastreio do artigo
# ---------------------------------------------------------------------------
def _log(db: Session, ctx: CompanyContext, action: str, lot: StockLot, changes: dict | None, reason: str) -> None:
    audit.record(db, action=action, entity="stock_lot", entity_id=lot.id, tenant_id=ctx.company.tenant_id,
                 company_id=ctx.company.id, user_id=ctx.user.id, changes=changes, reason=reason)


def set_blocked(db: Session, ctx: CompanyContext, lot: StockLot, blocked: bool, reason: str) -> StockLot:
    if (lot.status == "blocked") == blocked:
        return lot
    lot.status, lot.block_reason = ("blocked", reason) if blocked else ("active", None)
    lot.updated_by = ctx.user.id
    _log(db, ctx, "block" if blocked else "unblock", lot, {"code": lot.code}, reason)
    return lot


def correct_expiry(db: Session, ctx: CompanyContext, lot: StockLot, expiry_date: date, reason: str) -> StockLot:
    before = lot.expiry_date
    if before == expiry_date:
        return lot
    lot.expiry_date, lot.updated_by = expiry_date, ctx.user.id
    _log(db, ctx, "update", lot, {"expiry_date": [before.isoformat() if before else None, expiry_date.isoformat()]}, reason)
    return lot


def check_item_config(db: Session, item: Item | None, values: dict) -> None:
    """Valida o rastreio de um artigo novo (`item` None) ou alterado. Só muda com stock zero em todos os
    armazéns: de outro modo ficariam unidades sem lote, ou lotes sem unidades."""
    def final(name, default):
        return values[name] if name in values else (getattr(item, name) if item else default)

    for name in ("tracking", "expiry_control", "expiry_alert_days"):
        if name in values and values[name] is None:
            raise AppError("masterdata.required", "Este campo não pode ficar vazio.", 422, name)
    tracking, expiry = final("tracking", "none"), final("expiry_control", False)
    if tracking != "none" and final("item_type", "merchandise") == "service":
        raise AppError("masterdata.service_tracking", "Um serviço não tem lotes nem números de série.", 422, "tracking")
    if expiry and tracking == "none":
        raise AppError("masterdata.expiry_needs_lot", "O controlo de validade exige gestão por lote ou número de série.", 422, "expiry_control")
    if item is None or (tracking == item.tracking and expiry == item.expiry_control):
        return
    if db.scalar(select(StockBalance.id).where(StockBalance.company_id == item.company_id, StockBalance.item_id == item.id,
                                               StockBalance.quantity > 0).limit(1)):
        raise AppError("masterdata.tracking_with_stock",
                       "Só se muda a gestão por lote, série ou validade com stock zero: dê saída por acerto, mude o artigo "
                       "e volte a dar entrada com os lotes.", 409, "tracking")
