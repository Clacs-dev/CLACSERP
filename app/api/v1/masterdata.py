"""Cadastros: impostos, unidades, categorias, vendedores, artigos, listas de preços e clientes."""

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel
from sqlalchemy import exists, func, or_, select
from sqlalchemy.orm import Session

from app.services.lookup import ensure_unique_code, get_in_company, snapshot
from app.core.database import get_db
from app.core.deps import CompanyContext, require_permission
from app.core.errors import AppError
from app.models import (
    CostCenter,
    Currency,
    Customer,
    CustomerAddress,
    CustomerContact,
    Item,
    ItemCategory,
    PriceList,
    PriceListItem,
    Project,
    Salesperson,
    SalesDocumentLine,
    TaxCode,
    Unit,
    User,
)
from app.schemas.common import Page
from app.schemas.masterdata import (
    CategoryIn,
    CategoryOut,
    CostCenterIn,
    CostCenterOut,
    CurrencyIn,
    CurrencyOut,
    CustomerIn,
    CustomerListOut,
    CustomerOut,
    CustomerUpdate,
    ItemIn,
    ItemOut,
    ItemUpdate,
    PriceListIn,
    PriceListOut,
    ProjectIn,
    ProjectOut,
    SalespersonIn,
    SalespersonOut,
    TaxCodeIn,
    TaxCodeOut,
    UnitIn,
    UnitOut,
)
from app.services import audit, lots

router = APIRouter(tags=["Cadastros"])

READ_ITEMS = require_permission("masterdata.items.read")
WRITE_ITEMS = require_permission("masterdata.items.write")
WRITE_CONFIG = require_permission("masterdata.config.write")
READ_CUSTOMERS = require_permission("masterdata.customers.read")
WRITE_CUSTOMERS = require_permission("masterdata.customers.write")


def _audit(db: Session, ctx: CompanyContext, action: str, entity: str, entity_id: str, changes: dict | None):
    audit.record(
        db, action=action, entity=entity, entity_id=entity_id, tenant_id=ctx.company.tenant_id,
        company_id=ctx.company.id, user_id=ctx.user.id, changes=changes,
    )


# ---------------------------------------------------------------------------
# Entidades de configuração simples: listar, criar, substituir.
# ---------------------------------------------------------------------------
def _simple_crud(path: str, model, schema_in: type[BaseModel], schema_out, label: str, validate=None, plural=None):
    entity = model.__tablename__
    plural = plural or f"{label}s"

    @router.get(f"/{path}", response_model=list[schema_out], name=f"list_{entity}", summary=f"Listar {plural}")
    def _list(ctx: CompanyContext = Depends(READ_ITEMS), db: Session = Depends(get_db)):
        return db.scalars(select(model).where(model.company_id == ctx.company.id).order_by(model.code)).all()

    @router.post(f"/{path}", response_model=schema_out, status_code=status.HTTP_201_CREATED, name=f"create_{entity}",
                 summary=f"Criar {label}")
    def _create(data: schema_in, ctx: CompanyContext = Depends(WRITE_CONFIG), db: Session = Depends(get_db)):
        ensure_unique_code(db, model, ctx.company.id, data.code, label)
        if validate:
            validate(db, ctx, data, None)
        obj = model(**data.model_dump(), tenant_id=ctx.company.tenant_id, company_id=ctx.company.id,
                    created_by=ctx.user.id, updated_by=ctx.user.id)
        db.add(obj)
        db.flush()
        _audit(db, ctx, "create", entity, obj.id, data.model_dump(mode="json"))
        db.commit()
        return obj

    @router.put(f"/{path}/{{obj_id}}", response_model=schema_out, name=f"update_{entity}",
                summary=f"Atualizar {label}")
    def _update(obj_id: str, data: schema_in, ctx: CompanyContext = Depends(WRITE_CONFIG), db: Session = Depends(get_db)):
        obj = get_in_company(db, model, obj_id, ctx.company.id, label)
        ensure_unique_code(db, model, ctx.company.id, data.code, label, exclude_id=obj.id)
        if validate:
            validate(db, ctx, data, obj)
        new = data.model_dump()
        before = snapshot(obj, new)
        for k, v in new.items():
            setattr(obj, k, v)
        obj.updated_by = ctx.user.id
        _audit(db, ctx, "update", entity, obj.id, audit.diff(before, new))
        db.commit()
        return obj


def _validate_tax(db: Session, ctx: CompanyContext, data: TaxCodeIn, obj: TaxCode | None):
    if obj is not None and data.rate != obj.rate:
        used = db.scalar(select(exists().where(SalesDocumentLine.tax_code_id == obj.id)))
        if used:
            raise AppError(
                "tax_codes.in_use", "Imposto já usado em documentos: crie um novo código para a nova taxa.", 409, "rate"
            )


def _validate_category(db: Session, ctx: CompanyContext, data: CategoryIn, obj: ItemCategory | None):
    if data.parent_id:
        get_in_company(db, ItemCategory, data.parent_id, ctx.company.id, "Categoria-mãe", "parent_id")
        if obj is not None and data.parent_id == obj.id:
            raise AppError("item_categories.cycle", "Uma categoria não pode ser mãe de si própria.", 422, "parent_id")


def _validate_salesperson(db: Session, ctx: CompanyContext, data: SalespersonIn, obj):
    if data.user_id:
        user = db.get(User, data.user_id)
        if user is None or user.tenant_id != ctx.company.tenant_id:
            raise AppError("users.not_found", "Utilizador não encontrado.", 422, "user_id")


def _validate_currency(db: Session, ctx: CompanyContext, data: CurrencyIn, obj: Currency | None):
    # A moeda base tem de existir e estar sempre activa.
    if data.code.upper() == (ctx.company.base_currency or "").upper() and data.status != "active":
        raise AppError("currencies.base_active", "A moeda base da empresa tem de estar activa.", 422, "status")


_simple_crud("tax-codes", TaxCode, TaxCodeIn, TaxCodeOut, "imposto", _validate_tax, plural="impostos")
_simple_crud("currencies", Currency, CurrencyIn, CurrencyOut, "moeda", _validate_currency, plural="moedas")
_simple_crud("units", Unit, UnitIn, UnitOut, "unidade", plural="unidades")
_simple_crud("item-categories", ItemCategory, CategoryIn, CategoryOut, "categoria", _validate_category,
             plural="categorias de artigo")
_simple_crud("salespersons", Salesperson, SalespersonIn, SalespersonOut, "vendedor", _validate_salesperson,
             plural="vendedores")
_simple_crud("cost-centers", CostCenter, CostCenterIn, CostCenterOut, "centro de custo", plural="centros de custo")
_simple_crud("projects", Project, ProjectIn, ProjectOut, "projecto", plural="projectos")


# ---------------------------------------------------------------------------
# Artigos
# ---------------------------------------------------------------------------
def _check_item_refs(db: Session, ctx: CompanyContext, values: dict) -> None:
    cid = ctx.company.id
    if values.get("unit_id"):
        unit = get_in_company(db, Unit, values["unit_id"], cid, "Unidade", "unit_id")
        if unit.status != "active":
            raise AppError("units.inactive", "Unidade inactiva.", 422, "unit_id")
    if values.get("tax_code_id"):
        tax = get_in_company(db, TaxCode, values["tax_code_id"], cid, "Imposto", "tax_code_id")
        if tax.status != "active":
            raise AppError("tax_codes.inactive", "Imposto inactivo.", 422, "tax_code_id")
    if values.get("category_id"):
        get_in_company(db, ItemCategory, values["category_id"], cid, "Categoria", "category_id")


@router.get("/items", response_model=Page[ItemOut], summary="Listar artigos")
def list_items(
    q: str | None = Query(None, description="Código, descrição ou código de barras"),
    item_type: str | None = None,
    category_id: str | None = None,
    status_: str | None = Query(None, alias="status"),
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=200),
    ctx: CompanyContext = Depends(READ_ITEMS),
    db: Session = Depends(get_db),
):
    query = select(Item).where(Item.company_id == ctx.company.id)
    if q:
        like = f"%{q}%"
        query = query.where(or_(Item.code.ilike(like), Item.description.ilike(like), Item.barcode == q))
    if item_type:
        query = query.where(Item.item_type == item_type)
    if category_id:
        query = query.where(Item.category_id == category_id)
    if status_:
        query = query.where(Item.status == status_)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    items = db.scalars(query.order_by(Item.code).offset((page - 1) * size).limit(size)).all()
    return Page(items=[ItemOut.build(i) for i in items], total=total, page=page, size=size)


@router.get("/items/{item_id}", response_model=ItemOut, summary="Consultar artigo")
def get_item(item_id: str, ctx: CompanyContext = Depends(READ_ITEMS), db: Session = Depends(get_db)):
    return ItemOut.build(get_in_company(db, Item, item_id, ctx.company.id, "Artigo"))


@router.post("/items", response_model=ItemOut, status_code=status.HTTP_201_CREATED, summary="Criar artigo")
def create_item(data: ItemIn, ctx: CompanyContext = Depends(WRITE_ITEMS), db: Session = Depends(get_db)):
    ensure_unique_code(db, Item, ctx.company.id, data.code, "artigo")
    values = data.model_dump()
    _check_item_refs(db, ctx, values)
    lots.check_item_config(db, None, values)
    item = Item(**values, tenant_id=ctx.company.tenant_id, company_id=ctx.company.id,
                created_by=ctx.user.id, updated_by=ctx.user.id)
    db.add(item)
    db.flush()
    _audit(db, ctx, "create", "item", item.id, data.model_dump(mode="json"))
    db.commit()
    db.refresh(item)
    return ItemOut.build(item)


@router.patch("/items/{item_id}", response_model=ItemOut, summary="Editar artigo")
def update_item(item_id: str, data: ItemUpdate, ctx: CompanyContext = Depends(WRITE_ITEMS), db: Session = Depends(get_db)):
    item = get_in_company(db, Item, item_id, ctx.company.id, "Artigo")
    changes = data.model_dump(exclude_unset=True)
    _check_item_refs(db, ctx, changes)
    lots.check_item_config(db, item, changes)
    before = snapshot(item, changes)
    for k, v in changes.items():
        setattr(item, k, v)
    item.updated_by = ctx.user.id
    _audit(db, ctx, "update", "item", item.id, audit.diff(before, changes))
    db.commit()
    db.refresh(item)
    return ItemOut.build(item)


# ---------------------------------------------------------------------------
# Listas de preços
# ---------------------------------------------------------------------------
def _price_lines(db: Session, ctx: CompanyContext, data: PriceListIn) -> list[PriceListItem]:
    seen: set[str] = set()
    lines = []
    for i, p in enumerate(data.prices):
        if p.item_id in seen:
            raise AppError("price_lists.duplicate_item", "Artigo repetido na lista.", 422, f"prices.{i}.item_id")
        seen.add(p.item_id)
        get_in_company(db, Item, p.item_id, ctx.company.id, "Artigo", f"prices.{i}.item_id")
        lines.append(PriceListItem(**p.model_dump()))
    return lines


@router.get("/price-lists", response_model=list[PriceListOut], summary="Listar listas de preços")
def list_price_lists(ctx: CompanyContext = Depends(READ_ITEMS), db: Session = Depends(get_db)):
    return db.scalars(select(PriceList).where(PriceList.company_id == ctx.company.id).order_by(PriceList.code)).all()


@router.post("/price-lists", response_model=PriceListOut, status_code=status.HTTP_201_CREATED,
             summary="Criar lista de preços")
def create_price_list(data: PriceListIn, ctx: CompanyContext = Depends(WRITE_ITEMS), db: Session = Depends(get_db)):
    ensure_unique_code(db, PriceList, ctx.company.id, data.code, "lista de preços")
    pl = PriceList(**data.model_dump(exclude={"prices"}), prices=_price_lines(db, ctx, data),
                   tenant_id=ctx.company.tenant_id, company_id=ctx.company.id,
                   created_by=ctx.user.id, updated_by=ctx.user.id)
    db.add(pl)
    db.flush()
    _audit(db, ctx, "create", "price_list", pl.id, data.model_dump(mode="json"))
    db.commit()
    return pl


@router.put("/price-lists/{price_list_id}", response_model=PriceListOut, summary="Substituir lista de preços")
def replace_price_list(price_list_id: str, data: PriceListIn, ctx: CompanyContext = Depends(WRITE_ITEMS), db: Session = Depends(get_db)):
    pl = get_in_company(db, PriceList, price_list_id, ctx.company.id, "Lista de preços")
    ensure_unique_code(db, PriceList, ctx.company.id, data.code, "lista de preços", exclude_id=pl.id)
    before = {**snapshot(pl, ("code", "name", "currency", "status")), "prices": len(pl.prices)}
    for k, v in data.model_dump(exclude={"prices"}).items():
        setattr(pl, k, v)
    pl.prices = []
    db.flush()  # remove as linhas antigas antes de inserir (restrição única artigo/lista)
    pl.prices = _price_lines(db, ctx, data)
    pl.updated_by = ctx.user.id
    after = {**data.model_dump(mode="json", exclude={"prices"}), "prices": len(data.prices)}
    _audit(db, ctx, "update", "price_list", pl.id, audit.diff(before, after))
    db.commit()
    return pl


# ---------------------------------------------------------------------------
# Clientes
# ---------------------------------------------------------------------------
def _check_customer_refs(db: Session, ctx: CompanyContext, values: dict) -> None:
    if values.get("price_list_id"):
        get_in_company(db, PriceList, values["price_list_id"], ctx.company.id, "Lista de preços", "price_list_id")
    if values.get("salesperson_id"):
        get_in_company(db, Salesperson, values["salesperson_id"], ctx.company.id, "Vendedor", "salesperson_id")


def _children(data) -> dict:
    out = {}
    if data.contacts is not None:
        out["contacts"] = [CustomerContact(**c.model_dump()) for c in data.contacts]
    if data.addresses is not None:
        out["addresses"] = [CustomerAddress(**a.model_dump()) for a in data.addresses]
    return out


@router.get("/customers", response_model=Page[CustomerListOut], summary="Listar clientes")
def list_customers(
    q: str | None = Query(None, description="Código, nome, NIF, email ou telefone"),
    status_: str | None = Query(None, alias="status"),
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=200),
    ctx: CompanyContext = Depends(READ_CUSTOMERS),
    db: Session = Depends(get_db),
):
    query = select(Customer).where(Customer.company_id == ctx.company.id)
    if q:
        like = f"%{q}%"
        query = query.where(
            or_(Customer.code.ilike(like), Customer.name.ilike(like), Customer.nif.ilike(like),
                Customer.email.ilike(like), Customer.phone.ilike(like))
        )
    if status_:
        query = query.where(Customer.status == status_)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    items = db.scalars(query.order_by(Customer.name).offset((page - 1) * size).limit(size)).all()
    return Page(items=items, total=total, page=page, size=size)


@router.get("/customers/{customer_id}", response_model=CustomerOut, summary="Consultar cliente")
def get_customer(customer_id: str, ctx: CompanyContext = Depends(READ_CUSTOMERS), db: Session = Depends(get_db)):
    return get_in_company(db, Customer, customer_id, ctx.company.id, "Cliente")


@router.post("/customers", response_model=CustomerOut, status_code=status.HTTP_201_CREATED, summary="Criar cliente")
def create_customer(data: CustomerIn, ctx: CompanyContext = Depends(WRITE_CUSTOMERS), db: Session = Depends(get_db)):
    ensure_unique_code(db, Customer, ctx.company.id, data.code, "cliente")
    values = data.model_dump(exclude={"contacts", "addresses"})
    _check_customer_refs(db, ctx, values)
    customer = Customer(**values, **_children(data), tenant_id=ctx.company.tenant_id, company_id=ctx.company.id,
                        created_by=ctx.user.id, updated_by=ctx.user.id)
    db.add(customer)
    db.flush()
    _audit(db, ctx, "create", "customer", customer.id, data.model_dump(mode="json", exclude={"contacts", "addresses"}))
    db.commit()
    return customer


@router.patch("/customers/{customer_id}", response_model=CustomerOut, summary="Editar cliente")
def update_customer(customer_id: str, data: CustomerUpdate, ctx: CompanyContext = Depends(WRITE_CUSTOMERS), db: Session = Depends(get_db)):
    customer = get_in_company(db, Customer, customer_id, ctx.company.id, "Cliente")
    changes = data.model_dump(exclude_unset=True, exclude={"contacts", "addresses"})
    _check_customer_refs(db, ctx, changes)
    before = snapshot(customer, changes)
    for k, v in changes.items():
        setattr(customer, k, v)
    for k, v in _children(data).items():
        setattr(customer, k, v)
        changes[k] = f"{len(v)} registo(s)"
    customer.updated_by = ctx.user.id
    _audit(db, ctx, "update", "customer", customer.id, audit.diff(before, changes))
    db.commit()
    db.refresh(customer)
    return customer
