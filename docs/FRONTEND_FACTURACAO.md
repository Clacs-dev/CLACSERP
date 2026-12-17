# Facturação — guia de integração para o frontend

Resumo dos **avanços de facturação** no backend e do **que falta ligar** no frontend.
Prefixo da API: `/api/v1`. Todos os pedidos precisam de `Authorization: Bearer <token>`
e do header `X-Company-Id: <id da empresa>`.

---

## 1. Avanços (o que o backend já faz)

- **Ciclo completo do documento de venda**: proposta (PP), encomenda (ECL), guia (GR),
  factura (FT), factura-recibo (FR), nota de crédito (NC), nota de débito (ND); conversões,
  duplicação, devoluções de cliente.
- **Assinatura fiscal** (SAF-T AO): cada FT/FR/NC/ND/GR/PP é assinado na emissão (cadeia de
  `Hash`). O frontend **não assina nada** — só mostra o estado.
- **Ficheiro SAF-T (AO)** para a AGT: exportação XML (facturação ou integrado com contabilidade).
- **Impressão legal**: PDF do documento com menções obrigatórias + QR code.

---

## 2. Endpoints a ligar no frontend

### 2.1. Novidades de conformidade (ligar agora)

| Acção | Método / rota | Resposta | Permissão |
|---|---|---|---|
| **Imprimir documento (PDF legal)** | `GET /sales/documents/{id}/pdf` | `application/pdf` (inline) | `sales.documents.read` |
| **Exportar SAF-T (AO)** | `GET /sales/saft?year=2026&month=12&accounting=true` | `application/xml` (download) | `sales.reports.read` |

- `/saft`: `year` obrigatório; `month` opcional (sem mês → ano inteiro);
  `accounting=true` (por omissão) inclui contabilidade (base **I**), `false` = só facturação (base **F**).
- O nome do ficheiro vem em `Content-Disposition`.

### 2.2. Estado da assinatura (já vai no JSON do documento)

`GET /sales/documents/{id}` passou a incluir:

| Campo | Significado |
|---|---|
| `hash` | assinatura do documento (base64). `"0"` ou vazio = **não assinado** |
| `hash_control` | versão da chave usada (`"0"` = programa não validado) |

O frontend pode mostrar **“Assinado”** quando `hash` existe e ≠ `"0"`, e os 4 caracteres de
controlo (posições 1, 11, 21, 31 do `hash`) — tal como aparecem no PDF.

### 2.3. Ciclo do documento (já existentes, para referência)

`GET /sales/documents` (lista) · `GET /sales/documents/{id}` · `POST /sales/documents` ·
`PUT /sales/documents/{id}` · `DELETE …` · `POST …/issue` · `…/approve` · `…/reject` ·
`…/convert` · `…/duplicate` · `…/send` · `…/expire` · `…/decision` · `…/cancel` ·
devoluções em `/sales/returns…` · relatório em `GET /sales/reports/summary`.

---

## 3. O que o frontend precisa de construir/ligar

1. **Botão “Imprimir / PDF”** em cada documento → `GET …/{id}/pdf`. Tratar a resposta como
   **blob** (`responseType: 'blob'`) e abrir num visor / nova aba (`URL.createObjectURL`).
2. **Ecrã “Exportar SAF-T”** (ex.: em Relatórios/Fiscal) com selector de **ano**, **mês**
   (opcional) e um toggle **“incluir contabilidade”** → `GET /sales/saft…`. Resposta como
   **blob** para download do `.xml`.
3. **Indicador de assinatura** no detalhe do documento, a partir de `hash`/`hash_control`
   (badge “Assinado” / “Não assinado” + caracteres de controlo).
4. Garantir que **todos** os pedidos enviam `Authorization` e `X-Company-Id`.
5. Esconder/mostrar os botões conforme as **permissões** do utilizador (ver tabela §2.1).

> Dica: PDF e XML são binários/ficheiros — não tentar fazer `response.json()`; usar blob.

---

## 4. O que falta ligar — **não é frontend**

Para os documentos saírem **realmente assinados e válidos**, falta configuração/processo fora
do frontend (ver `docs/SAF-T_AO.md`):

- **Backend/devops** — definir as variáveis de ambiente:
  `SAFT_PRIVATE_KEY` (chave RSA), `SAFT_SOFTWARE_VALIDATION_NUMBER` (nº de certificação AGT),
  `SAFT_PRODUCT_ID`, `SAFT_PRODUCT_VERSION`. **Sem a chave, `hash = "0"`** (documentos não
  assinados) — o frontend mostrará “Não assinado”.
- **AGT (processo externo)** — certificação do software (obtém o nº `NNNN/AGT/AAAA`).
- **Fiscal (contabilista)** — validar as taxas de IVA e os códigos de isenção da tabela da AGT.
- **QR** — confirmar com a AGT o layout exacto dos campos do QR code.

---

## 5. Estado de conformidade (resumo)

| Requisito AGT | Estado |
|---|---|
| Ficheiro SAF-T (AO) | ✅ backend pronto |
| Assinatura encadeada (Hash) | ✅ backend pronto |
| Impressão legal (PDF + QR) | ✅ backend pronto |
| Mostrar no frontend (PDF, SAF-T, assinatura) | ⏳ **a ligar** |
| Chave/certificação configuradas | ⏳ devops + AGT |
| Códigos de isenção validados | ⚠️ fiscal |
