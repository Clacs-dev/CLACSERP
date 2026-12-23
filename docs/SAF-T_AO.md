# SAF-T (AO) · mini-manual AGT

Este documento resume **o que o ERP já faz** e **o que é preciso tratar do lado da AGT / da
empresa** para que o ficheiro SAF-T (facturação ou integrado) seja válido e aceite.

> Base legal: **Decreto Presidencial 312/2018** (regime de facturação e SAF-T, AGT).
> Esquema: `urn:OECD:StandardAuditFile-Tax:AO_1.01_01` (ficheiro `SAFTAO1.01_01.xsd`).

---

## 0. Estado de conformidade de facturação

| Requisito AGT | Estado |
|---|---|
| Ficheiro SAF-T (AO) para a AGT | ✅ feito (`GET /sales/saft`) |
| Hash / assinatura digital encadeada por documento | ✅ feito (na emissão) |
| Impressão legal (PDF com menções obrigatórias + QR) | ✅ feito (`GET /sales/documents/{id}/pdf`) |
| Códigos de isenção segundo a tabela da AGT | ⚠️ campo existe, **valores por validar** |
| Certificação do software pela AGT | ❌ processo regulatório externo (não é código) |

Em código, o sistema está **pronto**. O que falta não depende de desenvolvimento: a
**certificação** junto da AGT e a **validação fiscal** das taxas/códigos de isenção (§2).

---

## 1. O que o ERP já produz

- **Endpoint:** `GET /api/v1/sales/saft?year=2026&month=12&accounting=true`
  (sem `month` → ano inteiro). Devolve o XML `AuditFile` como ficheiro
  `SAFT_AO_<NIF>_<período>.xml`. Permissão: `sales.reports.read`.
  - `accounting=true` (por omissão) → ficheiro **integrado** (base `I`), com contabilidade.
  - `accounting=false` → ficheiro só de **facturação** (base `F`), sem contabilidade.
- **Conteúdo:**
  - `Header` — dados da empresa, exercício, moeda, produtor de software.
  - `MasterFiles` — `GeneralLedgerAccounts` (plano de contas, só em base I), `Customer`
    (clientes), `Supplier` (fornecedores), `Product` (artigos), `TaxTable` (impostos usados).
  - `GeneralLedgerEntries` — lançamentos contabilísticos lançados (só em base I).
  - `SourceDocuments`:
    - `SalesInvoices` — facturas (**FT**), facturas-recibo (**FR**), notas de crédito (**NC**),
      notas de débito (**ND**).
    - `MovementOfGoods` — guias de remessa (**GR**).
    - `WorkingDocuments` — proformas/propostas (**PP**).
    - `Payments` — recibos de clientes (liquidações alocadas a facturas).
    - `PurchaseInvoices` — facturas de fornecedor validadas.
- **Assinatura:** FT/FR/NC/ND, guias (GR) e proformas (PP) recebem, na emissão, um `Hash` RSA
  **encadeado por série** (cadeia: `Data;DataHoraRegisto;NºDoc;TotalComImposto;HashAnterior`,
  assinado em RSA-SHA256). O `Hash` fica gravado no documento e nunca mais muda.
- **Montantes:** sempre na moeda base da empresa (Kz); documentos em moeda estrangeira
  são convertidos pelo câmbio do documento, que fica em `DocumentTotals/Currency`.
- **Impressão legal:** `GET /api/v1/sales/documents/{id}/pdf` devolve o PDF do documento com
  as menções obrigatórias (emitente/adquirente + NIF, descritivo, IVA e isenções, totais,
  retenção), a menção *"Processado por programa validado n.º …"*, os caracteres de controlo
  do `Hash` e um **QR code**. Rascunhos saem marcados *"SEM VALOR FISCAL"*.
  > O layout exacto do QR (ordem/códigos dos campos) deve ser confirmado com a AGT; usa-se um
  > formato de campos à semelhança do modelo em vigor na região.

---

## 2. O que é preciso da parte da AGT / da empresa

Estes pontos **não são código** — dependem de processos externos e de decisões da empresa.

### 2.1. Certificação do software pela AGT  ⚠️ obrigatório
O software de facturação tem de ser **validado/certificado pela AGT** antes de ser usado
em produção. Do processo resulta um **número de validação** com o formato `NNNN/AGT/AAAA`.
- Enquanto não houver certificação, o campo `SoftwareValidationNumber` fica a `0` e o
  `HashControl` a `0` — o ficheiro **não é aceite** pela AGT.
- Depois de certificado, configurar o número (ver §3) e o produtor do software.

### 2.2. Chave privada de assinatura  ⚠️ obrigatório
A assinatura usa uma **chave RSA de 1024 bits** fornecida pela empresa/produtor
(o `Hash` do SAF-T tem no máximo 172 caracteres, o que corresponde a uma assinatura de 1024 bits).
- A chave **tem de ser estável**: se mudar, a cadeia de `Hash` deixa de verificar.
- Guardar a chave privada em segredo (nunca no repositório, nunca no `.env` versionado).
- Gerar uma chave de teste/desenvolvimento:
  ```bash
  openssl genrsa -out saft_private.pem 1024
  openssl rsa -in saft_private.pem -pubout -out saft_public.pem
  ```
  Em produção, a chave e o par público podem ter de ser os registados no processo de
  certificação junto da AGT.

### 2.3. Validação fiscal das taxas e isenções  ⚠️ a confirmar com contabilista
- As taxas de IVA por omissão (14%, 7%, 5%, isento) e os **códigos de isenção**
  (`TaxExemptionCode`, ex.: `M00`) têm de ser confirmados com um especialista fiscal e
  alinhados com a **tabela oficial da AGT**.
- O mapeamento actual para `TaxCode` do SAF-T é: isento → `ISE`, 14% → `NOR`,
  entre 0 e 14% → `RED`, restantes → `OUT`. Confirmar se é o esperado pela AGT.

### 2.4. Dados cadastrais completos
- **NIF da empresa** válido (10 a 15 dígitos) e **morada** (`Header`).
- Clientes com **NIF** (consumidor final usa `999999999`) e morada de facturação.
- Artigos com código e descrição.

### 2.5. Submissão periódica
- O ficheiro de facturação é, em regra, **mensal**. A empresa gera o SAF-T do mês e
  submete-o no portal da AGT dentro do prazo legal.

---

## 3. Configuração técnica (variáveis de ambiente)

Definir no serviço (ou `.env`, **nunca versionado**):

| Variável | Significado | Exemplo |
|---|---|---|
| `SAFT_PRIVATE_KEY` | Chave privada RSA em PEM (texto) | `-----BEGIN RSA PRIVATE KEY-----...` |
| `SAFT_PRIVATE_KEY_PATH` | Em alternativa, caminho para o `.pem` | `/etc/clacs/saft_private.pem` |
| `SAFT_KEY_VERSION` | Versão da chave → campo `HashControl` | `1` |
| `SAFT_SOFTWARE_VALIDATION_NUMBER` | Nº de certificação AGT | `1234/AGT/2026` |
| `SAFT_PRODUCT_ID` | `nome do produto/produtor` | `CLACS ERP/CLACS` |
| `SAFT_PRODUCT_VERSION` | Versão do produto | `1.0` |
| `SAFT_TAX_ENTITY` | Estabelecimento a que respeita o ficheiro | `Sede` |
| `SAFT_PRODUCT_COMPANY_TAX_ID` | NIF do produtor do software | `5000000000` |

> Sem `SAFT_PRIVATE_KEY`/`SAFT_PRIVATE_KEY_PATH`, os documentos são emitidos com `Hash="0"`
> (ficheiro **não válido** para a AGT), mas o resto do sistema funciona — útil em testes.

---

## 4. Verificar o ficheiro gerado

Validar contra o esquema oficial (recomendado em CI, requer o XSD e `xmllint`):
```bash
xmllint --noout --schema SAFTAO1.01_01.xsd SAFT_AO_5000000000_202612.xml
```
O XSD oficial deve ser obtido junto da AGT. (Existe uma cópia comunitária em
`github.com/assoft-portugal/SAF-T-AO`, marcada como "em desenvolvimento" — confirmar sempre
a versão em vigor com a AGT.)

---

## 5. Limitações e ressalvas da versão actual

Todos os blocos do SAF-T (AO) estão implementados (SalesInvoices, MovementOfGoods,
WorkingDocuments, Payments, PurchaseInvoices, GeneralLedgerEntries e GeneralLedgerAccounts).
Ressalvas conhecidas, a afinar com a AGT/contabilista:

- **Validação por XSD** não é automática (o `lxml` não é dependência); fica como passo de CI
  com o XSD oficial (ver §4).
- **Códigos de imposto** mapeados por regra (isento→`ISE`, 14%→`NOR`, 0<r<14%→`RED`, resto→`OUT`);
  confirmar com a tabela oficial da AGT.
- **`GeneralLedgerEntries`** só traz os lançamentos com estado `posted`; a contabilização é
  feita a pedido (`POST /accounting/sync`). Os saldos de abertura/fecho das contas calculam-se
  dos lançamentos lançados.
- **`PurchaseInvoices`** usam `Hash="0"` (são documentos recebidos do fornecedor, não assinados
  por nós) e não detalham linhas (o esquema não as prevê neste bloco).
- **`Payments`** só exporta recibos (`receipt`) confirmados **com alocação** a facturas;
  adiantamentos puros (sem alocação) ficam de fora.
- **`WithholdingTax`** (retenção na fonte) sai em cada factura e nota de crédito, uma entrada por tipo
  de imposto (`retention_tax_type` do artigo ou da linha). Sem tipo indicado sai como `II`
  (Imposto Industrial): confirmar com o especialista fiscal.
- **Moedas** no `Header` limitadas a `AOA`/`USD` (restrição do próprio esquema).
- **Ano fiscal** assumido igual ao ano civil (Jan–Dez) no período exportado.
- `GroupingCode` (conta-pai) e `CustomerID/SupplierID` ao nível da transação do razão ficam por
  preencher (opcionais no esquema).
