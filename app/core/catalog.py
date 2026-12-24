"""Catálogos fixos: permissões, perfis de sistema e tipos documentais.

Novas permissões de módulos são acrescentadas aqui e sincronizadas na base de dados
no arranque (services/bootstrap.sync_permissions) e pelo scripts/seed.py.
"""

from dataclasses import dataclass, field
from enum import Enum

PERMISSIONS: dict[str, tuple[str, str]] = {
    # código: (módulo, descrição)
    # --- Administração (Fase 0)
    "admin.companies.read": ("admin", "Consultar dados da empresa"),
    "admin.companies.write": ("admin", "Editar dados da empresa"),
    "admin.users.read": ("admin", "Consultar utilizadores da empresa"),
    "admin.series.read": ("admin", "Consultar séries documentais"),
    "admin.series.write": ("admin", "Criar e fechar séries documentais"),
    "admin.audit.read": ("admin", "Consultar trilho de auditoria"),
    "admin.alerts.read": ("admin", "Consultar os alertas por email e os seus envios"),
    "admin.alerts.write": ("admin", "Configurar e enviar alertas por email"),
    # --- Cadastros (Fase 1)
    "masterdata.customers.read": ("masterdata", "Consultar clientes"),
    "masterdata.customers.write": ("masterdata", "Criar e editar clientes"),
    "masterdata.items.read": ("masterdata", "Consultar artigos, impostos, unidades e preços"),
    "masterdata.items.write": ("masterdata", "Criar e editar artigos, categorias e listas de preços"),
    "masterdata.config.write": ("masterdata", "Configurar impostos, unidades e vendedores"),
    # --- Vendas (Fase 1)
    "sales.documents.read": ("sales", "Consultar documentos de venda"),
    "sales.documents.write": ("sales", "Criar e editar rascunhos de venda"),
    "sales.documents.issue": ("sales", "Emitir documentos de venda"),
    "sales.documents.approve": ("sales", "Aprovar documentos acima dos limites"),
    "sales.documents.cancel": ("sales", "Anular propostas, encomendas e guias"),
    "sales.reports.read": ("sales", "Consultar relatórios de vendas"),
    # --- Inventários (Fase 2)
    "inventory.read": ("inventory", "Consultar existências, movimentos e transferências"),
    "inventory.warehouses.write": ("inventory", "Criar e editar armazéns"),
    "inventory.movements.write": ("inventory", "Registar movimentos de stock (rascunho)"),
    "inventory.movements.confirm": ("inventory", "Confirmar e anular movimentos de stock"),
    "inventory.transfers.write": ("inventory", "Criar, expedir e receber transferências"),
    "inventory.counts.write": ("inventory", "Fazer contagens de inventário e aprovar acertos"),
    "inventory.valuation.write": ("inventory", "Mudar o método de custeio das existências"),
    "inventory.levels.write": ("inventory", "Definir o stock mínimo e o nível a repor"),
    # --- Compras (Fase 3)
    "purchasing.read": ("purchasing", "Consultar compras, fornecedores e documentos"),
    "purchasing.suppliers.write": ("purchasing", "Criar e editar fornecedores"),
    "purchasing.suppliers.bank": ("purchasing", "Editar os dados bancários dos fornecedores"),
    "purchasing.requisitions.write": ("purchasing", "Criar, submeter e aprovar requisições"),
    "purchasing.quotations.write": ("purchasing", "Pedir, registar, comparar e seleccionar cotações"),
    "purchasing.orders.write": ("purchasing", "Criar e emitir encomendas a fornecedores"),
    "purchasing.receipts.write": ("purchasing", "Registar e confirmar recepções"),
    "purchasing.invoices.write": ("purchasing", "Registar e validar facturas de fornecedores"),
    "purchasing.returns.write": ("purchasing", "Registar e confirmar devoluções a fornecedores"),
    # --- Contas Correntes (Fase 4)
    "accounts.read": ("accounts", "Consultar contas correntes, documentos em aberto e extractos"),
    "accounts.receipts.write": ("accounts", "Registar recebimentos de clientes e alocá-los"),
    "accounts.payments.write": ("accounts", "Registar pagamentos a fornecedores e alocá-los"),
    "accounts.payments.approve": ("accounts", "Aprovar pagamentos acima do limite"),
    "accounts.settlements.reverse": ("accounts", "Estornar recebimentos e pagamentos"),
    "accounts.collections.write": ("accounts", "Gerir cobranças e lembretes de dívida"),
    # --- Multimoeda / taxas de câmbio
    "exchange.rates.read": ("exchange", "Consultar taxas de câmbio"),
    "exchange.rates.write": ("exchange", "Registar e editar taxas de câmbio"),
    # --- Tesouraria (Fase 5)
    "treasury.read": ("treasury", "Consultar contas, movimentos e saldos de tesouraria"),
    "treasury.accounts.write": ("treasury", "Criar e editar contas bancárias e caixas"),
    "treasury.movements.write": ("treasury", "Registar, confirmar e reconciliar movimentos"),
    "treasury.transfers.write": ("treasury", "Criar e executar transferências internas"),
    "treasury.movements.reverse": ("treasury", "Estornar movimentos e transferências de tesouraria"),
    "treasury.cash.write": ("treasury", "Abrir, conferir e fechar sessões de caixa"),
    "treasury.reconciliation.write": ("treasury", "Importar extractos e reconciliar contas bancárias"),
    # --- Contabilidade (Fase 6)
    "accounting.read": ("accounting", "Consultar plano de contas, lançamentos e relatórios"),
    "accounting.config.write": ("accounting", "Configurar plano de contas, diários, períodos e mapeamento"),
    "accounting.entries.write": ("accounting", "Criar e lançar movimentos contabilísticos"),
    # --- Recursos Humanos (Fase 7)
    "hr.read": ("hr", "Consultar colaboradores e processamentos salariais"),
    "hr.employees.write": ("hr", "Criar e editar colaboradores e componentes atribuídos"),
    "hr.leaves.write": ("hr", "Registar férias, ausências e assiduidade"),
    "hr.leaves.approve": ("hr", "Aprovar férias e ausências"),
    "hr.development.write": ("hr", "Gerir avaliações de desempenho e formação"),
    "hr.config.write": ("hr", "Configurar componentes salariais"),
    "hr.payroll.write": ("hr", "Processar, aprovar e fechar salários"),
    # --- Integrações e BI (Fase 8)
    "bi.read": ("bi", "Consultar indicadores, relatórios consolidados e exportações"),
    "bi.reports.write": ("bi", "Criar e guardar relatórios próprios"),
    # --- Arquivo digital de documentos fiscais (DP 71/23)
    "archive.read": ("archive", "Consultar e exportar o arquivo digital de documentos"),
    "archive.share": ("archive", "Gerar e revogar links públicos de validação de documentos"),
}

# Perfis criados em cada organização (doc. mestre §12.1).
SYSTEM_ROLES: dict[str, tuple[str, list[str]]] = {
    "company_admin": ("Administrador da empresa", list(PERMISSIONS)),
    "auditor": ("Auditor", [p for p in PERMISSIONS if p.endswith(".read")]),
    "sales": (
        "Comercial",
        [
            "masterdata.customers.read",
            "masterdata.customers.write",
            "masterdata.items.read",
            "sales.documents.read",
            "sales.documents.write",
            "sales.documents.issue",
            "sales.reports.read",
        ],
    ),
    "sales_manager": (
        "Director comercial",
        [
            "masterdata.customers.read",
            "masterdata.customers.write",
            "masterdata.items.read",
            "masterdata.items.write",
            "sales.documents.read",
            "sales.documents.write",
            "sales.documents.issue",
            "sales.documents.approve",
            "sales.documents.cancel",
            "sales.reports.read",
            "archive.read",
            "archive.share",
        ],
    ),
    "warehouse": (
        "Operador de armazém",
        [
            "masterdata.items.read",
            "inventory.read",
            "inventory.movements.write",
            "inventory.movements.confirm",
            "inventory.transfers.write",
            "inventory.counts.write",
            "inventory.levels.write",
        ],
    ),
    "purchasing": (
        "Comprador",
        [
            "masterdata.items.read",
            "inventory.read",
            "inventory.levels.write",
            "purchasing.read",
            "purchasing.suppliers.write",
            "purchasing.requisitions.write",
            "purchasing.quotations.write",
            "purchasing.orders.write",
            "purchasing.receipts.write",
            "purchasing.invoices.write",
            "purchasing.returns.write",
        ],
    ),
    "finance": (
        "Financeiro / tesouraria",
        [
            "sales.documents.read",
            "sales.reports.read",
            "purchasing.read",
            "purchasing.suppliers.bank",
            "accounts.read",
            "accounts.receipts.write",
            "accounts.payments.write",
            "accounts.collections.write",
            "exchange.rates.read",
            "exchange.rates.write",
            "treasury.read",
            "treasury.accounts.write",
            "treasury.movements.write",
            "treasury.transfers.write",
            "treasury.cash.write",
            "treasury.reconciliation.write",
            "accounting.read",
            "archive.read",
            "archive.share",
        ],
    ),
    "accountant": (
        "Contabilista",
        [
            "accounts.read",
            "exchange.rates.read",
            "treasury.read",
            "accounting.read",
            "accounting.config.write",
            "accounting.entries.write",
        ],
    ),
    "hr": (
        "Recursos Humanos",
        [
            "hr.read",
            "hr.employees.write",
            "hr.leaves.write",
            "hr.leaves.approve",
            "hr.development.write",
            "hr.config.write",
            "hr.payroll.write",
        ],
    ),
}

# Tipos documentais com numeração por série (§4.3, §7). Sujeito a validação fiscal/AGT (§18.2).
DOCUMENT_TYPES: dict[str, str] = {
    "PP": "Proforma / proposta",
    "ECL": "Encomenda de cliente",
    "GR": "Guia de remessa",
    "FT": "Factura",
    "FR": "Factura-recibo",
    "NC": "Nota de crédito",
    "ND": "Nota de débito",
    "RC": "Recibo",
    "REQ": "Requisição interna",
    "PCT": "Pedido de cotação",
    "ECF": "Encomenda a fornecedor",
    "VGR": "Recepção de mercadoria",
    "VFT": "Factura de fornecedor",
    "VDV": "Devolução a fornecedor",
    "MOV": "Movimento de stock",
    "TRF": "Transferência de stock",
    "DVC": "Devolução de cliente",
}


# Enum dos códigos de tipo documental (para validação e dropdown no Swagger).
DocumentTypeCode = Enum("DocumentTypeCode", {code: code for code in DOCUMENT_TYPES})


@dataclass(frozen=True)
class SalesDocType:
    name: str
    fiscal: bool  # documento fiscal: nunca anulado directamente, rectifica-se com NC/ND
    sign: int  # efeito em vendas: +1 factura, -1 crédito, 0 não conta
    issued_status: str
    targets: tuple[str, ...] = field(default=())  # tipos em que pode ser convertido
    requires_source: bool = False
    requires_reason: bool = False


SALES_DOC_TYPES: dict[str, SalesDocType] = {
    "PP": SalesDocType("Proforma / proposta", False, 0, "issued", ("ECL", "FT", "FR")),
    "ECL": SalesDocType("Encomenda de cliente", False, 0, "approved", ("GR", "FT", "FR")),
    "GR": SalesDocType("Guia de remessa", True, 0, "issued", ("FT",)),
    "FT": SalesDocType("Factura", True, 1, "issued", ("NC", "ND")),
    "FR": SalesDocType("Factura-recibo", True, 1, "issued", ("NC",)),
    "NC": SalesDocType("Nota de crédito", True, -1, "issued", requires_source=True, requires_reason=True),
    "ND": SalesDocType("Nota de débito", True, 1, "issued", requires_reason=True),
}

# Valores por defeito de cada nova empresa. TAXAS A VALIDAR com especialista fiscal (§18.2).
DEFAULT_TAX_CODES = [
    # (código, nome, taxa, código de isenção, motivo)
    ("IVA14", "IVA taxa geral", "14", None, None),
    ("IVA7", "IVA taxa reduzida", "7", None, None),
    ("IVA5", "IVA taxa reduzida", "5", None, None),
    ("ISE", "Isento", "0", "M00", "Motivo de isenção a definir"),
]
DEFAULT_CURRENCIES = [
    # (código, nome, símbolo, casas decimais)
    ("AOA", "Kwanza", "Kz", 2),
    ("USD", "Dólar dos Estados Unidos", "$", 2),
    ("EUR", "Euro", "€", 2),
]
DEFAULT_UNITS = [
    ("UN", "Unidade", 0),
    ("KG", "Quilograma", 3),
    ("L", "Litro", 3),
    ("M", "Metro", 2),
    ("CX", "Caixa", 0),
    ("H", "Hora", 2),
    ("SRV", "Serviço", 0),
]

# Plano de contas e diários por defeito (Fase 6). SIMPLIFICADO — A VALIDAR por contabilista (§9).
DEFAULT_ACCOUNTS = [
    # (código, designação, natureza, conta de movimento)
    ("11", "Caixa", "asset", True),
    ("12", "Depósitos à ordem", "asset", True),
    ("31", "Clientes", "asset", True),
    ("32", "Fornecedores", "liability", True),
    ("3431", "Estado — IVA a pagar", "liability", True),
    ("3432", "Estado — IVA a recuperar", "asset", True),
    ("61", "Custo das existências / compras", "expense", True),
    ("71", "Vendas e prestações de serviços", "income", True),
]
DEFAULT_JOURNALS = [
    ("VD", "Diário de vendas", "sales"),
    ("CP", "Diário de compras", "purchases"),
    ("TZ", "Diário de tesouraria", "treasury"),
    ("OD", "Operações diversas", "general"),
]
# Mapeamento (por código de conta) usado nos lançamentos automáticos.
DEFAULT_ACCOUNT_MAPPING = {
    "customers": "31", "suppliers": "32", "sales": "71", "purchases": "61",
    "vat_payable": "3431", "vat_recoverable": "3432",
}
