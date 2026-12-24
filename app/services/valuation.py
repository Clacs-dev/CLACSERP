"""Custeio das existências: custo médio ponderado ou FIFO (doc. mestre §8.5).

No FIFO cada entrada abre uma camada com o seu custo e as saídas gastam primeiro as mais antigas. As camadas são por
artigo e armazém e seguem a ordem de entrada, não os lotes. O `avg_cost` do saldo fica igual a valor / quantidade.

As camadas acertam-se sozinhas com o saldo: o stock que ainda não as tem (o que existia ao mudar para FIFO) conta
como a camada mais antiga, ao custo médio da altura.
"""

from decimal import Decimal

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, object_session

from app.core.clock import today
from app.core.deps import CompanyContext
from app.models import Company, CostLayer, StockBalance, Warehouse
from app.services import audit

ZERO = Decimal(0)


def _find(db: Session, bal: StockBalance) -> list[CostLayer]:
    return sorted(db.scalars(select(CostLayer).where(
        CostLayer.warehouse_id == bal.warehouse_id, CostLayer.item_id == bal.item_id)), key=lambda x: x.position)


def _add(db: Session, bal: StockBalance, layers: list[CostLayer], qty: Decimal, cost: Decimal, first: bool) -> None:
    position = (layers[0].position - 1 if first else layers[-1].position + 1) if layers else 0
    layer = CostLayer(tenant_id=bal.tenant_id, company_id=bal.company_id, warehouse_id=bal.warehouse_id, item_id=bal.item_id,
                      position=position, quantity=qty, unit_cost=cost, received_on=today())
    db.add(layer)
    layers.insert(0 if first else len(layers), layer)


def _layers(db: Session, bal: StockBalance) -> list[CostLayer]:
    layers = _find(db, bal)
    missing = bal.quantity - sum((x.quantity for x in layers), ZERO)
    if missing < 0:  # camadas que já não correspondem ao stock: recomeça de uma só
        for x in layers:
            db.delete(x)
        layers, missing = [], bal.quantity
    if missing > 0:
        _add(db, bal, layers, missing, bal.avg_cost, first=True)
    return layers


def apply(bal: StockBalance, direction: int, qty: Decimal, unit_cost: Decimal, *, returned: bool = False) -> Decimal:
    """Aplica ao saldo uma entrada ou saída já validada e devolve o custo unitário usado.

    `returned`: mercadoria que volta por anulação da saída. No FIFO retoma o lugar de mais antiga, que era o seu."""
    if not qty:
        return unit_cost if direction > 0 else bal.avg_cost
    db = object_session(bal)
    if db.get(Company, bal.company_id).stock_valuation != "fifo":
        if direction > 0:
            bal.avg_cost = (bal.quantity * bal.avg_cost + qty * unit_cost) / (bal.quantity + qty)
        bal.quantity += direction * qty
        return unit_cost if direction > 0 else bal.avg_cost
    layers = _layers(db, bal)
    if direction > 0:
        _add(db, bal, layers, qty, unit_cost, first=returned)
        used = unit_cost
    else:
        value, left = ZERO, qty
        while left > 0:
            layer = layers[0]
            take = min(layer.quantity, left)
            value, left = value + take * layer.unit_cost, left - take
            layer.quantity -= take
            if not layer.quantity:
                db.delete(layers.pop(0))
        used = value / qty
    bal.quantity += direction * qty
    if bal.quantity:
        bal.avg_cost = sum((x.quantity * x.unit_cost for x in layers), ZERO) / bal.quantity
    db.flush()  # a sessão não faz autoflush: o movimento seguinte tem de ver estas camadas
    return used


def set_method(db: Session, ctx: CompanyContext, method: str, reason: str) -> None:
    """Muda o método daqui para a frente. O valor do stock não muda nesse momento, nem o custo das saídas passadas."""
    before = ctx.company.stock_valuation
    if before == method:
        return
    db.execute(delete(CostLayer).where(CostLayer.company_id == ctx.company.id))
    ctx.company.stock_valuation = method
    audit.record(db, action="update", entity="stock_valuation", entity_id=ctx.company.id, tenant_id=ctx.company.tenant_id,
                 company_id=ctx.company.id, user_id=ctx.user.id, changes={"method": [before, method]}, reason=reason)


def report(db: Session, company: Company, warehouse_id: str | None = None) -> dict:
    query = select(StockBalance, Warehouse.code).join(Warehouse, Warehouse.id == StockBalance.warehouse_id).where(
        StockBalance.company_id == company.id)
    if warehouse_id:
        query = query.where(StockBalance.warehouse_id == warehouse_id)
    totals: dict[str, dict] = {}
    for bal, code in db.execute(query.order_by(Warehouse.code)):
        row = totals.setdefault(bal.warehouse_id, {"warehouse_id": bal.warehouse_id, "warehouse_code": code, "value": ZERO})
        row["value"] += bal.quantity * bal.avg_cost
    for row in totals.values():
        row["value"] = row["value"].quantize(Decimal("0.01"))
    return {"method": company.stock_valuation, "total": sum((r["value"] for r in totals.values()), ZERO),
            "warehouses": list(totals.values())}


def layers_of(db: Session, company: Company, item_id: str, warehouse_id: str | None = None) -> list[dict]:
    """Camadas do artigo, da mais antiga para a mais recente. Só leitura: o stock ainda sem camada aparece sem data."""
    if company.stock_valuation != "fifo":
        return []
    query = select(StockBalance).where(StockBalance.company_id == company.id, StockBalance.item_id == item_id,
                                       StockBalance.quantity > 0)
    if warehouse_id:
        query = query.where(StockBalance.warehouse_id == warehouse_id)
    out = []
    for bal in db.scalars(query):
        layers = _find(db, bal)
        missing = bal.quantity - sum((x.quantity for x in layers), ZERO)
        if missing > 0:
            out.append({"warehouse_id": bal.warehouse_id, "received_on": None, "quantity": missing, "unit_cost": bal.avg_cost})
        out += [{"warehouse_id": x.warehouse_id, "received_on": x.received_on, "quantity": x.quantity, "unit_cost": x.unit_cost}
                for x in layers]
    return out
