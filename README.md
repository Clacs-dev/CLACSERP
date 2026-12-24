# CLACS ERP — Backend (API)

API do CLACS ERP em **Python + FastAPI + SQLAlchemy 2 + Alembic**, com **SQLite**.
Segue o *Documento Mestre de Especificação Funcional e Técnica v1.0* (02/12/2026).

## Estado: Fases 0–8 concluídas (§17.1) — todas as fases do plano de implementação

Fundação, Vendas, Inventários, Compras, Contas Correntes, Tesouraria, Contabilidade, RH e Integrações/BI.
Os módulos de evolução (Contabilidade, RH) e a integração fiscal AGT ficam numa baseline técnica a validar
com profissionais (contabilista/fiscalista) em Angola; cada fase tem sub-itens deixados para "fase b".

### Fase 0 — Fundação

| Área | Endpoints (`/api/v1`) |
|---|---|
| Autenticação (JWT) | `POST /auth/token`, `POST /auth/refresh`, `GET /auth/me`, `POST /auth/accept-invite`, `POST /auth/forgot-password`, `POST /auth/reset-password` |
| Empresas | `GET/POST /companies`, `GET/PATCH /companies/current`, `PATCH /companies/{id}` |
| Utilizadores e acessos | `GET/POST /users`, `POST /users/invite`, `GET/PATCH /users/{id}`, `POST/DELETE /users/{id}/assignments` |
| Perfis e permissões | `GET /permissions`, `GET/POST /roles`, `PATCH /roles/{id}` |
| Séries documentais | `GET /document-types`, `GET/POST /series`, `PATCH /series/{id}`, `POST /series/{id}/close` |
| Auditoria | `GET /audit-logs` |
| Dois passos (2FA) | `POST /auth/2fa/verify`, `GET /auth/2fa`, `POST /auth/2fa/setup`, `/confirm`, `/recovery-codes`, `/disable`, `POST /users/{id}/2fa/reset`, `GET/PUT /organization/security` |
| Alertas por email | `GET /alerts/types`, `GET/POST /alerts/rules`, `PUT/DELETE /alerts/rules/{id}`, `GET …/preview`, `POST …/send`, `GET /alerts/runs` |
| Sistema | `GET /health`, `GET /system/status` (administrador), `GET /metrics` (Prometheus, fora de `/api/v1`, com `METRICS_TOKEN`) |

**Autenticação em dois passos.** Quem não a activar entra como sempre.
- **Activar:** `POST /auth/2fa/setup` (com a senha) devolve a chave e um QR para a aplicação do telemóvel; `POST /auth/2fa/confirm` com o primeiro código activa, devolve 10 códigos de recuperação (só aparecem uma vez) e uma sessão nova.
- **Entrar:** `POST /auth/token` passa a devolver `two_factor_required: true` e um `two_factor_token` (10 min) em vez da sessão; envia-se esse token e o código a `POST /auth/2fa/verify`. **O frontend tem de tratar este caso** antes de alguém activar.
- Cada código serve uma vez; 5 erros seguidos obrigam a esperar 15 minutos. As sessões abertas só com a senha deixam de se renovar.
- **Obrigar toda a organização:** `PUT /organization/security`. Quem ainda não activou recebe `two_factor_setup_required: true` e usa o `two_factor_token` como Bearer em `setup` e `confirm`.
- A chave fica cifrada com a `SECRET_KEY`: se esta mudar, só se entra com um código de recuperação (ou o administrador retira o segundo passo).

**Alertas por email.** Cada regra escolhe tipos (stock mínimo, validades, contratos, certificados, dívidas vencidas, promessas falhadas), destinatários, dia e hora de Luanda. Sem nada a avisar, não sai email. Um envio falhado repete-se até 3 vezes, só para quem não recebeu. Precisa de `SMTP_*`. Quem configura só pode enviar dados que pode consultar.

### Fase 1 — Cadastros e Vendas

| Área | Endpoints (`/api/v1`) |
|---|---|
| Configuração | `GET/POST/PUT /tax-codes`, `/units`, `/item-categories`, `/salespersons` |
| Artigos | `GET/POST /items`, `GET/PATCH /items/{id}` (pesquisa `q`, paginação) |
| Listas de preços | `GET/POST /price-lists`, `PUT /price-lists/{id}` |
| Clientes | `GET/POST /customers`, `GET/PATCH /customers/{id}` (contactos e moradas de entrega) |
| Documentos de venda | `GET/POST /sales/documents`, `GET/PUT/DELETE /sales/documents/{id}` |
| Ciclo do documento | `POST .../issue`, `.../approve`, `.../reject`, `.../convert`, `.../decision`, `.../cancel` |
| Relatório | `GET /sales/reports/summary?group_by=customer\|item\|salesperson\|month\|doc_type` |

**Tipos:** PP proforma, ECL encomenda, GR guia, FT factura, FR factura-recibo, NC nota de crédito, ND nota de débito.
Conversões: PP→ECL/FT/FR, ECL→GR/FT/FR (parciais), GR→FT, FT→NC/ND, FR→NC.

**Regras principais:**
- Totais sempre calculados no servidor: por linha, arredondados a 2 casas; IVA sobre a base depois do desconto.
- Rascunho → emitir. Desconto de linha acima de `companies.max_discount_pct` (10% por defeito) fica *pendente de aprovação*, sem número; aprova quem tem `sales.documents.approve` e não foi quem submeteu.
- Emitir é idempotente: repetir a chamada devolve o mesmo número.
- Datas: não futuras; numa série fiscal, não anteriores ao último documento emitido; ano = exercício da série.
- Documentos fiscais emitidos (FT, FR, NC, ND) não se editam nem se anulam: corrigem-se com NC/ND. A NC usa sempre o preço, o desconto e o imposto da factura e não pode creditar mais do que foi facturado.
- PP, ECL e GR podem ser anulados com motivo, se não tiverem documentos emitidos a partir deles; anular uma guia devolve a quantidade à encomenda.
- Os dados fiscais do cliente são copiados no momento da emissão.
- Cada emissão grava um evento na tabela `domain_events` (outbox), que Inventários e Contas Correntes vão consumir.

**Valores por defeito de cada empresa:** IVA 14%, 7%, 5% e Isento (M00); unidades UN, KG, L, M, CX, H, SRV; armazéns PRINCIPAL (por defeito) e TRANSITO. **As taxas e os códigos de isenção têm de ser validados por um especialista fiscal.**

**Retenção na fonte:** o artigo (ou a linha) indica a taxa e, em `retention_tax_type`, o imposto retido com os códigos do SAF-T: `II`, `IRT`, `IPU`, `IAC`, `IS`, `IVA` ou `OU`. Sem indicação, o SAF-T declara `II` (Imposto Industrial). **A validar por um especialista fiscal.**

### Fase 2 — Inventários

| Área | Endpoints (`/api/v1`) |
|---|---|
| Armazéns | `GET/POST /inventory/warehouses`, `PATCH /inventory/warehouses/{id}` |
| Existências | `GET /inventory/stock` (físico, reservado, disponível, custo médio) |
| Kardex | `GET /inventory/stock/kardex?item_id=` |
| Movimentos | `GET/POST /inventory/movements`, `POST .../confirm`, `.../cancel` (in, out, adjustment_in, adjustment_out) |
| Transferências | `GET/POST /inventory/transfers`, `POST .../dispatch`, `.../receive`, `.../cancel` |
| Reservas | `GET /inventory/reservations` |
| Custeio | `GET/PUT /inventory/valuation`, `GET /inventory/valuation/layers?item_id=` |
| Localizações | `GET/POST /inventory/locations`, `PATCH .../{id}`, `GET .../stock`, `POST .../moves`, `GET/PUT .../defaults` |
| Importação (Excel ou CSV) | `GET /imports/{dados}/template`, `POST /imports/{dados}` |

**Regras principais:**
- Valorização por **custo médio ponderado** (por omissão) ou **FIFO**, à escolha da empresa: ver «Custeio».
- **Disponível = físico − reservado.** Não se permite stock negativo (a saída/guia é bloqueada se o físico não chegar).
- Só os movimentos **confirmados** afectam os saldos. Um movimento confirmado não se anula: corrige-se com um movimento de sentido contrário.
- Numeração atómica por série (`MOV`, `TRF`), criada automaticamente por exercício.
- **Integração com Vendas** (na mesma transacção da emissão, pelos eventos de §11.4): emitir a **encomenda (ECL)** reserva o stock disponível; emitir a **guia (GR)** dá baixa física e liberta a reserva; **anular a guia** repõe o stock e volta a reservar na encomenda.
- Transferências entre armazéns passam pelo armazém de **trânsito** (expedir → receber), levando o custo da origem ao destino.

**Inventário físico (contagens):** `GET/POST /inventory/counts`, `POST .../record`, `.../approve`, `.../cancel`. Abre-se uma contagem (fotografa o stock do sistema sem o alterar), registam-se as quantidades contadas e, ao **aprovar** (outro utilizador: quem registou quantidades com diferença não pode aprovar o acerto), gera-se o movimento de acerto que corrige a quantidade (o custo médio mantém-se) — §8.4/§17.3.

**Lotes, números de série e validades (§8):** cada artigo define `tracking` (`none`, `lot` ou `serial`), `expiry_control` (validade obrigatória) e `expiry_alert_days`.

| Área | Endpoints (`/api/v1`) |
|---|---|
| Lotes e séries com saldo por armazém | `GET /inventory/lots?item_id=&warehouse_id=&code=&in_stock=` |
| Rasto (fornecedor → armazém → cliente) | `GET /inventory/lots/{id}` |
| Validades a expirar | `GET /inventory/lots/expiring?days=` (sem `days`: o prazo de aviso de cada artigo) |
| Bloquear, desbloquear, corrigir validade | `POST /inventory/lots/{id}/block`, `.../unblock`, `PATCH .../expiry` (com motivo) |

- As linhas de movimentos, transferências, recepções, guias, devoluções e contagens aceitam `lots: [{code, quantity, expiry_date, manufactured_on}]`; a soma tem de ser igual à quantidade da linha. Depois de confirmadas, mostram os lotes que se moveram.
- **Entradas** exigem sempre os lotes. A recepção de compras recusa lotes já expirados. Um número de série só pode estar em stock uma vez em toda a empresa.
- **Saídas:** sem lotes indicados, saem primeiro os que expiram antes (FEFO). Os números de série têm de ser indicados.
- Lotes **expirados ou bloqueados** não se vendem nem contam para o disponível (`unusable` nas existências). Retiram-se por acerto, transferência ou devolução a fornecedor, indicando-os. No próprio dia da validade o lote ainda se vende.
- Anular uma guia repõe os mesmos lotes. A devolução de cliente usa os da guia de origem; se houver mais do que um possível, têm de ser indicados na inspecção.
- A contagem compara lote a lote: gera acerto mesmo quando o total bate certo mas os lotes não.
- A gestão por lote, série ou validade só se altera com **stock zero** do artigo em todos os armazéns.
- Os lotes não alteram a valorização: o custo é o médio ou o FIFO do artigo no armazém, saia o lote que sair.

**Stock mínimo e reposição (§8):** `GET/PUT /inventory/stock-levels`, `DELETE .../{id}`, `GET /inventory/replenishment`, `POST /purchasing/requisitions/replenishment`.

- Define-se por artigo e armazém o mínimo (`min_quantity`) e o nível a repor (`max_quantity`, superior ao mínimo). Permissão `inventory.levels.write`.
- O aviso surge quando o **disponível** chega ao mínimo. A proposta desconta o que já vem a caminho: encomendas a fornecedor por receber (rascunhos incluídos), transferências expedidas e requisições pendentes com armazém. As requisições sem `warehouse_id` não contam.
- Propõe-se a quantidade até ao nível a repor, arredondada para cima às casas decimais da unidade, com o último fornecedor, o último preço e o que há disponível noutros armazéns (`available_elsewhere`).
- `POST /purchasing/requisitions/replenishment` cria a requisição em rascunho, que segue a aprovação normal. O painel mostra `low_stock` e `out_of_stock`.

**Custeio (custo médio ou FIFO):** `PUT /inventory/valuation` com `method` (`average` ou `fifo`) e o motivo. Permissão `inventory.valuation.write`, por omissão só do administrador da empresa. **A escolha e a data da mudança têm de ser validadas pelo contabilista.**

- A mudança vale daí em diante: não altera o valor do stock nesse momento nem o custo das vendas passadas. O stock que já existia conta como a entrada mais antiga, ao custo médio dessa altura.
- No FIFO cada entrada guarda o seu custo e a saída gasta primeiro as mais antigas **desse armazém**. `avg_cost` passa a ser valor / quantidade do que resta.
- Uma transferência chega ao destino como uma entrada só, ao custo médio do que saiu da origem. Anular uma guia devolve a mercadoria ao princípio da fila. As sobras de contagem entram ao custo médio actual.

**Localizações (§8.1):** são opcionais e dizem onde está o que já está no armazém; não mexem em quantidades nem em custos.

- **Entradas:** arrumam-se na localização indicada em `locations: [{code, quantity}]` (movimentos manuais) ou na habitual do artigo (`PUT /inventory/locations/defaults`). Sem nenhuma, ficam por arrumar.
- **Saídas:** sem indicação, saem da habitual, depois das outras por ordem de código e só no fim do que está por arrumar. A linha do movimento mostra em `locations` de onde saiu.
- `POST /inventory/locations/moves` arruma, muda de sítio ou, sem `to_location_id`, volta a pôr por arrumar. `GET /inventory/locations/stock` é o mapa por localização; sem `location_id` = por arrumar.
- As contagens e as reservas continuam a ser por armazém, não por localização. Depois de um acerto, confirme o mapa.

**Importação de dados (Excel `.xlsx` ou CSV):** `customers`, `suppliers`, `items`, `locations` e `opening-stock`. Cada uma exige a permissão de criar esses dados.

- `GET /imports/{dados}/template` dá o modelo, com uma folha de ajuda. Os títulos ficam na primeira linha; unidade, imposto, armazém e outras ligações indicam-se pelo **código** e têm de existir.
- `POST` **só verifica** por omissão; para gravar, `?dry_run=false`. Havendo um erro numa linha, nada é gravado e a resposta (422) lista linha, coluna e motivo. Uma coluna desconhecida também é recusada.
- Um código que já existe dá erro, a não ser com `?update=true`: nesse caso actualiza, e as células vazias ficam como estavam.
- `opening-stock` cria um acerto de entrada **em rascunho** por armazém: o stock só muda ao confirmar o movimento. Importar duas vezes cria dois rascunhos.
- Até 5000 linhas e 5 MB. Em ficheiros grandes, prefira partes de cerca de 1000 linhas: 5000 podem demorar mais de um minuto, sobretudo a confirmar o stock inicial. Escreva códigos, NIF e telefones como texto (o modelo já o faz): o Excel apaga os zeros à esquerda dos números.

### Fase 3 — Compras

| Área | Endpoints (`/api/v1`) |
|---|---|
| Fornecedores | `GET/POST /purchasing/suppliers`, `GET/PATCH /purchasing/suppliers/{id}` |
| Requisições | `GET/POST /purchasing/requisitions`, `POST .../submit`, `.../decision` |
| Pedidos de cotação | `GET/POST /purchasing/quotation-requests`, `POST .../send`, `.../suppliers`, `.../decline`, `.../quotations`, `GET .../comparison`, `POST .../order`, `.../close`, `.../cancel` |
| Pedido em PDF e por email | `GET /purchasing/quotation-requests/{id}/pdf`, `POST .../email` |
| Contactos e contas bancárias | `GET/POST /purchasing/suppliers/{id}/contacts`, `.../bank-accounts`, `PUT/DELETE .../{id}` |
| Avaliação de fornecedores | `GET /purchasing/suppliers/{id}/performance`, `GET/POST .../evaluations` |
| Propostas | `PUT /purchasing/quotations/{id}`, `POST .../scores`, `.../select` |
| Encomendas | `GET/POST /purchasing/orders`, `GET /orders/{id}`, `POST .../issue`, `.../cancel` |
| Recepções | `POST /purchasing/orders/{id}/receipts`, `GET /purchasing/receipts`, `POST .../confirm`, `.../cancel` |
| Facturas de fornecedor | `GET/POST /purchasing/invoices`, `POST .../validate`, `.../cancel` |

**Fluxo:** requisição (aprovação interna) → pedido de cotação (opcional) → encomenda → recepção → factura do fornecedor.

**Regras principais:**
- A **recepção confirmada dá entrada no stock** (via Inventários), ao custo da compra (preço líquido de desconto), e actualiza o custo médio do artigo.
- Não se recebe nem se factura **acima do pendente** da encomenda; a encomenda passa a *parcialmente recebida* / *recebida* conforme as quantidades.
- **Fornecedor inactivo** não recebe encomendas novas.
- **Factura duplicada** (mesmo fornecedor + número) é bloqueada.
- **Validar a factura** gera o evento `PurchaseInvoiceValidated` (outbox), que as Contas Correntes (Fase 4) vão consumir para criar a obrigação de pagamento.
- Totais calculados no servidor; numeração por série `REQ`, `PCT`, `ECF`, `VGR`, `VFT`, `VDV`.

**Cotações:** o pedido copia as linhas da requisição aprovada (ou recebe linhas próprias), abre-se aos fornecedores convidados e recebe uma proposta por fornecedor. A comparação é ponderada (preço 50, prazo 15, garantia 10, qualidade 10, conformidade 10, histórico 5 por omissão; os pesos definem-se em cada pedido e somam 100), feita na moeda base e sem imposto. Preço, prazo e garantia pontuam-se automaticamente; os outros critérios são dados pelo comprador (0-100). Propostas incompletas ou caducadas não podem ser seleccionadas, e escolher outra que não a recomendada **exige justificação**. A encomenda nasce em rascunho com os preços da proposta.

**Pedido por email:** `POST /purchasing/quotation-requests/{id}/email` envia o pedido, em PDF, aos convidados que ainda não o receberam nem responderam; com `supplier_ids` reenvia a quem se indicar. Só sai quando se chama: `.../send` continua a apenas numerar e abrir o pedido. Vai para os contactos com `receives_quotations` ou, sem nenhum, para o email do fornecedor, um email para cada um e sem mostrar os outros convidados. As respostas vão para o email da empresa. Precisa do SMTP configurado. `emailed_at` diz que foi entregue para envio, não que foi recebido.

**Dados bancários do fornecedor:** o IBAN é conferido pelos dígitos de controlo. Criar, mudar ou apagar exige a permissão própria `purchasing.suppliers.bank` (por omissão, do financeiro e não do comprador) e fica na auditoria com o valor antigo e o novo.

**Avaliação:** `performance` calcula, dos documentos, o prazo (recepções até à data prevista) e a qualidade (quantidade não devolvida). Em `evaluations` regista-se a nota do período, de 0 a 100: o que se omitir em prazo e qualidade vem do cálculo, e a nota final é a média simples dos critérios dados. A última avaliação preenche o critério «histórico» das propostas novas; o comprador pode mudá-lo.

**Devoluções a fornecedor:** `GET/POST /purchasing/returns`, `.../confirm`, `.../cancel`. Confirmar a devolução **dá saída do stock** (ao custo médio, bloqueando se não houver existências) e emite `PurchaseReturnConfirmed`, que: nas Contas Correntes cria um documento em aberto **negativo** (reduz o que se deve ao fornecedor) e na Contabilidade lança o **reverso da compra** (debita Fornecedores, credita Compras e IVA dedutível).

**Devoluções de cliente:** são tratadas pela **nota de crédito de venda** (`NC`) do módulo de Vendas — repõe o stock e reduz a conta a receber via `SalesCreditNoteIssued`.

### Fase 4 — Contas Correntes

| Área | Endpoints (`/api/v1`) |
|---|---|
| Documentos em aberto | `GET /accounts/open-items?kind=receivable\|payable`, `POST /accounts/sync` |
| Saldos por parceiro | `GET /accounts/balances?kind=receivable\|payable` |
| Recebimentos (clientes) | `POST /accounts/receipts` |
| Pagamentos (fornecedores) | `POST /accounts/payments` |
| Liquidações | `GET /accounts/settlements`, `GET /accounts/settlements/{id}`, `POST .../allocate`, `POST .../reverse` |
| Compensações | `GET/POST /accounts/compensations`, `GET .../{id}`, `POST .../{id}/reverse` |
| Promessas de pagamento | `GET/POST /accounts/promises`, `POST .../{id}/cancel` |
| Extracto de conta | `GET /accounts/statement`, `GET /accounts/statement.pdf` |

**Como funciona:**
- Os **documentos em aberto** nascem dos eventos de facturação, consumidos na mesma transacção da emissão: as **facturas de venda** (FT/FR/ND) criam contas a **receber** do cliente (a nota de crédito NC entra com sinal negativo), e as **facturas de fornecedor validadas** criam contas a **pagar**.
- `POST /accounts/sync` materializa documentos de facturas emitidas **antes** deste módulo existir (idempotente, pelo outbox `domain_events`).
- Um **recebimento/pagamento** aloca-se a vários documentos; um documento recebe várias liquidações. Não se aloca acima do saldo em aberto nem acima do valor da liquidação.
- O que fica por aplicar numa liquidação é um **adiantamento**, aplicável mais tarde com `/allocate`.
- Saldos e antiguidade (vencidos) derivam dos documentos em aberto.
- **Aprovação de pagamentos (§12.2):** ver secção de integração abaixo.

**Cobranças (§5.6):**
- `GET /accounts/aging?as_of=&kind=receivable` — **mapa de antiguidade de saldos** por parceiro, com escalões `não vencido / 1-30 / 31-60 / 61-90 / +90` dias, total, vencido, dias máximos e data mais antiga.
- `POST /accounts/reminders/generate` — gera **lembretes de cobrança** (rascunho) para cada cliente com dívida vencida há pelo menos `min_days` dias; o nível (1/2/3) sobe com o atraso e não se duplicam lembretes em rascunho para a mesma data. `GET /accounts/reminders`, `.../sent` (marcar enviado), `.../cancel`. O envio efectivo (email/WhatsApp) fica para os conectores externos. Permissão `accounts.collections.write`.

**Promessas de pagamento:** `POST /accounts/promises` regista a data e o valor que o cliente prometeu para uma factura; várias promessas são prestações. O estado não se marca à mão: sai do que a factura recebeu desde então (`pending`, `kept`, `broken`, `cancelled`). Permissão `accounts.collections.write`.

**Estornos:** um recebimento ou pagamento confirmado não se apaga: estorna-se com motivo (`/settlements/{id}/reverse`, permissão `accounts.settlements.reverse`, por omissão só do administrador). Os documentos voltam a ficar em aberto, o dinheiro sai ou volta à conta de tesouraria com um movimento inverso, e a Contabilidade recebe o lançamento contrário no `sync`. O recibo mantém o número, aparece no SAF-T com estado `A` e a validação pública indica que foi estornado. Para corrigir, regista-se uma liquidação nova.

**Moeda:** uma liquidação só paga documentos da sua moeda e só entra ou sai de uma conta nessa moeda; as transferências também exigem contas da mesma moeda (`422`). Não há conversão automática. Sem `currency`, a liquidação assume a moeda base. A moeda de uma conta não se altera depois de haver movimentos.

**Extracto de conta:** documentos, liquidações e estornos por ordem de data, com saldo anterior e corrente, separado por moeda. O saldo já desconta os adiantamentos.

**Compensações:** `POST /accounts/compensations` liquida facturas com notas de crédito do mesmo cliente (ou facturas com devoluções do mesmo fornecedor). Indicam-se os documentos e os valores, todos positivos; o que se tira das facturas tem de igualar o que se tira das notas de crédito, na mesma moeda. Não entra dinheiro, não há lançamento contabilístico e o saldo do parceiro não muda. Desfaz-se com motivo em `.../reverse`. Permissões: as de recebimentos (clientes) ou pagamentos (fornecedores); desfazer exige `accounts.settlements.reverse`.

**Multimoeda — taxas de câmbio:**

| Área | Endpoints (`/api/v1`) |
|---|---|
| Moedas | `GET/POST /currencies`, `PUT /currencies/{id}` |
| Taxas de câmbio | `GET/POST /exchange-rates`, `DELETE /exchange-rates/{id}` |
| Conversão | `GET /exchange-rates/convert?amount=&currency=&on=` |

- **Moeda (entidade):** cada empresa tem um registo de moedas (`código` ISO 4217, `nome`, `símbolo`, `casas_decimais`, `estado`) — semeado com AOA/USD/EUR (2 casas) mais a moeda base. As `casas_decimais` definem o arredondamento dos montantes nessa moeda (ex.: JPY = 0, KWD = 3). Uma taxa de câmbio só se regista para uma moeda **registada e activa**; a moeda base tem de estar sempre activa.
- Cada empresa tem uma **moeda base** (`Company.base_currency`, por defeito AOA). Uma taxa regista `1 unidade de <moeda> = <rate>` em moeda base, numa data; a mesma moeda+data **atualiza** em vez de duplicar. Permissões `exchange.rates.read` / `exchange.rates.write`; as moedas usam `masterdata.items.read` (ler) e `masterdata.config.write` (escrever).
- A **conversão** usa a taxa mais recente com data ≤ data pedida; a moeda base vale 1; sem taxa disponível devolve `422`.
- `GET /accounts/aging?in_base=true` devolve o **mapa de dívidas consolidado na moeda base** — cada saldo é convertido pela taxa da data do documento (exige taxa registada para cada moeda estrangeira).

### Fase 5 — Tesouraria

| Área | Endpoints (`/api/v1`) |
|---|---|
| Contas (bancos e caixas) | `GET/POST /treasury/accounts`, `GET/PATCH /treasury/accounts/{id}` |
| Posição de liquidez | `GET /treasury/position` (por moeda) |
| Previsão de caixa | `GET /treasury/forecast`, `GET/POST /treasury/forecast/items`, `DELETE .../{id}` |
| Movimentos | `GET/POST /treasury/movements`, `POST .../confirm`, `.../reconcile`, `.../cancel` |
| Transferências internas | `GET/POST /treasury/transfers`, `POST .../execute`, `.../cancel` |
| Sessões de caixa | `GET/POST /treasury/cash-sessions`, `POST .../reinforce`, `.../withdraw`, `.../count`, `.../resume`, `.../close` |
| Extractos e reconciliação | `GET/POST /treasury/bank-statements`, `POST .../auto-match`, `.../matches`, `.../lines/{id}/movement`, `.../validate`, `.../close`, `.../cancel`, `DELETE .../matches/{id}` |

**Como funciona:**
- Contas de **banco** ou **caixa**, cada uma com saldo inicial e **saldo actual** (= inicial + movimentos confirmados).
- Um movimento em **rascunho não afecta o saldo**; ao **confirmar**, entra/sai da conta. Uma **caixa** não pode ficar negativa (os bancos admitem descoberto). A **reconciliação** marca o movimento como conferido com o extracto.
- **Transferências internas** (inclui depósitos e levantamentos) movem dinheiro entre contas, com encargos opcionais; ao executar, geram os movimentos nas duas contas.
- **Ligação às Contas Correntes:** ao registar um recebimento ou pagamento pode indicar-se a **conta de tesouraria** (`account_id`); o dinheiro entra/sai de facto, com um movimento confirmado ligado à liquidação.

**Sessões de caixa:** abre-se com o fundo contado, que tem de coincidir com o saldo da caixa. Durante a sessão fazem-se reforços (`reinforce`) e sangrias (`withdraw`). `count` regista o dinheiro contado, por valor total ou por notas e moedas, e **suspende os movimentos** até fechar ou desistir (`resume`). Ao fechar, uma diferença exige justificação e gera o movimento que acerta a caixa. Com `requires_session` activo na conta, a caixa só aceita movimentos com sessão aberta; por omissão está desligado.

**Reconciliação bancária:** importa-se o extracto em **Excel** (`.xlsx`) ou **CSV** (colunas Data e Valor, ou Débito e Crédito) ou em **OFX**, em `multipart/form-data`. Se o ficheiro não trouxer o saldo final, indica-se em `closing_balance`. São recusados ficheiros repetidos, períodos sobrepostos e saldos que não continuam o extracto anterior.
- `auto-match` liga por valor e referência e depois por valor e data (tolerância de 3 dias, ajustável). Havendo mais de uma hipótese, não escolhe: fica para conferir à mão. À mão podem juntar-se várias linhas e movimentos, desde que a soma seja igual.
- Comissões e juros que só o banco conhece registam-se a partir da própria linha.
- `validate` exige todas as linhas conferidas e compara o saldo do banco com o saldo reconciliado. Havendo diferença, só se encerra com justificação. O fecho emite `BankStatementReconciled`.
- Numa conta que já tinha movimentos antes do primeiro extracto, marque primeiro os antigos como reconciliados (`/movements/{id}/reconcile`).

**Estornos:** `/movements/{id}/reverse` e `/transfers/{id}/reverse` (permissão `treasury.movements.reverse`) lançam o movimento inverso, ligado ao original; os dois contam no saldo. Um movimento que veio de um recebimento, pagamento ou transferência estorna-se na origem. Na reconciliação, um engano e o seu estorno que o banco nunca viu conferem-se um com o outro (`matches` sem `line_ids`).

**Previsão de caixa:** `GET /treasury/forecast?days=90&period=week` parte do saldo actual e soma, por moeda, o que deve entrar e sair:
- facturas de clientes no vencimento ou na data prometida; de fornecedores no vencimento (as vencidas contam como a pagar hoje);
- movimentos em rascunho, adiantamentos à espera de aprovação e as previsões registadas à mão em `/forecast/items` (salários, rendas, impostos), únicas ou mensais;
- com `include_orders=true`, também as encomendas por facturar.

A dívida vencida de clientes sem promessa **não entra no saldo**: aparece em `overdue_receivables`. `first_negative_date` é o primeiro dia em que o dinheiro não chega. As previsões à mão não se apagam sozinhas quando a despesa é paga: uma previsão única para hoje, já paga, conta duas vezes até ser apagada.

**Ainda não incluído:** contabilização automática de quebras, comissões e juros.

### Fase 6 — Contabilidade (módulo de evolução)

> ⚠️ **Baseline técnica.** O plano de contas por defeito e as regras de lançamento são simplificados e **têm de ser validados por um contabilista habilitado em Angola** antes de uso real (§9).

| Área | Endpoints (`/api/v1`) |
|---|---|
| Plano de contas | `GET/POST /accounting/accounts`, `PATCH .../{id}` |
| Diários | `GET/POST /accounting/journals` |
| Exercícios | `GET/POST /accounting/fiscal-years`, `GET .../{id}/periods`, `POST .../close`, `.../reopen` |
| Períodos | `GET/POST /accounting/periods`, `POST .../close`, `.../reopen` |
| Mapeamento de contas | `GET/PUT /accounting/mapping` |
| Lançamentos | `GET/POST /accounting/entries`, `POST .../post`, `.../cancel` |
| Automático | `POST /accounting/sync` |
| Relatórios | `GET /accounting/accounts/{id}/ledger`, `GET /accounting/trial-balance`, `GET /accounting/financial-statements` |

**Como funciona:**
- **Exercício económico (entidade concreta):** `POST /accounting/fiscal-years {year}` cria o exercício (código = ano, datas conforme o mês de início do exercício da empresa) e **gera automaticamente os 12 períodos mensais**. O exercício é **autoritativo**: fechá-lo (`.../close`) fecha os seus períodos e **bloqueia novos lançamentos** nesse ano — mesmo que um período seja reaberto isoladamente, enquanto o exercício estiver fechado o lançamento é recusado (`accounting.fiscal_year_closed`); `.../reopen` reverte. Ao criar o exercício, um período avulso sobreposto sem lançamentos (ex.: o anual do arranque) é substituído; com lançamentos, a operação pára e pede associação manual.
- **Partida dobrada:** cada lançamento tem de ter débitos = créditos, contas de movimento activas e período **aberto** (de um exercício aberto); só os lançamentos *efectuados* (posted) entram no balancete.
- Cada empresa nasce com um **plano de contas, diários, mapeamento e o exercício concreto do ano corrente** (com os 12 períodos mensais) por defeito (seed), para o módulo funcionar logo — a rever pelo contabilista. Exercícios de anos futuros criam-se com `POST /accounting/fiscal-years`.
- **`POST /accounting/sync`** lança automaticamente as facturas ainda não contabilizadas, pelo mapeamento: factura de venda → Dr Clientes / Cr Vendas / Cr IVA a pagar; nota de crédito → o inverso; factura de fornecedor → Dr Compras / Dr IVA a recuperar / Cr Fornecedores; devolução a fornecedor → o inverso da compra; recebimentos/pagamentos → caixa/banco ↔ cliente/fornecedor. É um consumidor independente do outbox (marca os eventos já lançados), por isso é idempotente.
- **`GET /accounting/financial-statements`** devolve a **Demonstração de Resultados** (proveitos − custos do período → resultado líquido) e o **Balanço** (activo, passivo, capital próprio e resultado do exercício acumulado até à data), a partir das naturezas das contas; inclui `balanced` (activo = passivo + capital + resultado). Aceita `date_from`/`date_to`.

- **`GET /accounting/accounts/{id}/ledger`** é o extracto (razão) de uma conta: saldo anterior, lançamentos efectuados e saldo corrente em débito − crédito. Numa conta agregadora junta as subcontas. As contas de proveitos e custos recomeçam do zero em cada exercício.

**Ainda não incluído (Fase 6b):** imobilizado e depreciações, mapas fiscais/declarativos e dimensões analíticas além do centro de custo.

### Fase 7 — Recursos Humanos (módulo de evolução)

> ⚠️ **Baseline técnica.** As regras legais de retenções e contribuições (INSS, IRT, etc.) modelam-se como componentes e **têm de ser validadas com a legislação laboral e fiscal angolana**.

| Área | Endpoints (`/api/v1`) |
|---|---|
| Colaboradores | `GET/POST /hr/employees`, `GET/PATCH .../{id}`, `PUT .../{id}/components` |
| Componentes salariais | `GET/POST /hr/components`, `PATCH .../{id}` |
| Processamento salarial | `GET/POST /hr/payroll-runs`, `GET .../{id}`, `POST .../approve`, `.../close`, `.../cancel` |
| Refazer os recibos | `POST /hr/payroll-runs/{id}/recalculate` |
| Contratos | `GET/POST /hr/contracts`, `POST .../{id}/renew`, `.../end` |
| Feriados | `GET/POST /hr/holidays`, `DELETE .../{id}` |
| Férias e ausências | `GET/POST /hr/leaves`, `POST .../{id}/decision`, `.../cancel` |
| Saldo de férias | `GET /hr/employees/{id}/vacation-balance?year=`, `PUT .../vacation-balance/{year}` |
| Assiduidade | `GET/PUT /hr/attendance`, `DELETE .../{id}`, `GET /hr/attendance/summary?year=&month=` |
| Avaliação de desempenho | `GET/POST /hr/appraisals`, `PUT .../{id}`, `POST .../close` |
| Formação | `GET/POST /hr/trainings`, `PUT .../{id}`, `PUT .../participants`, `POST .../complete`, `.../cancel`, `GET /hr/certificates` |
| Recibo de vencimento (PDF) | `GET /hr/payroll-runs/{id}/payslips/{payslip_id}/pdf` |

**Como funciona:**
- Cada **colaborador** tem salário base e **componentes** atribuídos (abonos/descontos), cada um com valor **fixo** ou **percentagem do salário base**.
- O **processamento mensal** gera um recibo por colaborador activo: **ilíquido** = base + abonos, **descontos** = soma dos descontos, **líquido** = ilíquido − descontos; com os totais do processamento.
- Ciclo do processamento: rascunho → aprovado → fechado (cancelável enquanto não fechado); um mês não se processa duas vezes. Em rascunho ou anulado, `recalculate` refaz os recibos com os dados actuais e deixa-o em rascunho.
- **Contratos:** havendo contrato, o salário base e o tipo vêm dele e deixam de se mudar na ficha. Um aumento faz-se com `renew` e `start_date`, e o anterior fica no histórico. `GET /hr/contracts?expiring_in_days=30` mostra os que acabam até lá, ou já caducaram, sem renovação. Um contrato caducado continua a entrar nos salários até ser terminado com `end`; um terminado deixa de entrar no mês seguinte. **O mês de entrada, de saída ou de aumento não é proporcional**: vale o contrato mais recente desse mês, por inteiro.
- **Férias e ausências:** contam-se dias de trabalho, segundo o horário do colaborador (`work_days`) e os feriados registados **antes** do pedido. As férias não passam do saldo do ano. Depois de aprovadas, as ausências não pagas entram no recibo como desconto proporcional (`FALTAS`) e os componentes em percentagem incidem sobre o que sobra. Uma ausência não paga não muda um mês cujos salários já foram aprovados.
- **Assiduidade:** uma presença por colaborador e dia; o resumo dá presenças, ausências, faltas por explicar e horas extra. É só informação: **nem as faltas por explicar nem as horas extra mexem no salário**.
- **Formação:** `GET /hr/certificates` mostra os certificados a caducar.

> ⚠️ Por validar com a Lei Geral do Trabalho: 22 dias de férias, que ausências se pagam, a fórmula do desconto por falta e os limites de duração e renovação dos contratos (que o sistema não verifica).

**Ainda não incluído (Fase 7b):** tabelas legais de IRT/INSS, pagamento de horas extra e integração automática com a Contabilidade e a Tesouraria.

### Fase 8 — Integrações e BI

| Área | Endpoints (`/api/v1`) |
|---|---|
| Painel consolidado | `GET /bi/dashboard` |
| Série de vendas | `GET /bi/sales-monthly?year=` |
| Eventos de integração | `GET /bi/events?only_pending=` |
| Exportação CSV | `GET /bi/export/datasets`, `GET /bi/export/{dataset}.csv` |
| Relatórios configuráveis | `GET /reports/datasets`, `POST /reports/run`, `GET/POST /reports`, `GET/PUT/DELETE /reports/{id}`, `GET /reports/{id}/run` (`format=json\|csv\|xlsx`) |

**Como funciona:**
- Camada de **leitura** sobre os módulos existentes.
- **Relatórios configuráveis:** escolhem-se os dados, as colunas, os filtros (incluindo períodos relativos, como `this_month`), os grupos (`issue_date:month`), os totais e a ordem. Guardam-se como privados ou partilhados, e cada um só vê os dados que a sua permissão deixa. Valores em moedas diferentes nunca se somam: usar os campos em moeda base ou separar por `currency`. Até 100 000 linhas lidas por relatório.
- **Painel** com vendas e compras do ano, saldos a receber/a pagar (e vencidos), posição de tesouraria por moeda, valor de stock ao custo médio, último processamento salarial e se há eventos por processar.
- **Exportação CSV** de clientes, fornecedores, artigos, documentos em aberto, existências e lançamentos.
- **Vista do outbox** (`domain_events`) para acompanhar a integração entre módulos.

**Ainda não incluído (Fase 8b):** conectores externos e demonstrações financeiras.

### Integração entre módulos (§11) — ponta a ponta

Os ciclos de compra e de venda estão ligados de ponta a ponta pelos eventos do outbox (`domain_events`):

- **Eventos emitidos:** `PurchaseOrderApproved`, `GoodsReceiptConfirmed`, `PurchaseInvoiceValidated`, `SalesOrderApproved`, `GoodsDispatched`, `SalesInvoiceIssued`, `SalesCreditNoteIssued`, `CustomerReceiptConfirmed`, `SupplierPaymentExecuted`.
- **Efeitos automáticos:** a guia dá baixa de stock e a encomenda reserva (Inventários); a recepção confirmada dá entrada de stock ao custo (Inventários); as facturas criam documentos em aberto (Contas Correntes); os recebimentos/pagamentos movem dinheiro (Tesouraria) e liquidam os documentos.
- **Contabilização (`POST /accounting/sync`):** facturas de venda/compra e **recebimentos/pagamentos** geram lançamentos automáticos, pelo mapeamento de contas (inclui caixa/banco e diário de tesouraria). Consumidor idempotente, por `accounting_event_log`.
- **Limite de crédito:** a emissão de encomenda/factura é bloqueada se levar o saldo a receber do cliente acima do seu `credit_limit`, que está na **moeda do cliente**; documentos noutra moeda são convertidos. Emissões simultâneas para o mesmo cliente são avaliadas uma a uma.
- **Câmbio:** facturas, compras, recebimentos e pagamentos em moeda estrangeira fixam o seu câmbio (indicado em `exchange_rate` ou a taxa registada para a data; sem nenhum dos dois, `422`). Contabilidade, stock, painéis e SAF-T usam os valores em moeda base. **Por fazer:** as diferenças cambiais entre a factura e o recebimento ainda não são lançadas; ficam no saldo da conta do cliente/fornecedor.
- **Rejeitar pagamentos:** `POST /accounts/payments/{id}/reject` (com motivo) recusa um pagamento pendente; nada é pago nem liquidado.
- **Emails** de recibos e partilhas só saem depois de a operação ficar gravada.
- **Idempotência:** qualquer POST pode trazer o cabeçalho `Idempotency-Key`; repetir o pedido com a mesma chave devolve a resposta guardada (`X-Idempotent-Replay: true`) sem reexecutar — não duplica movimentos financeiros nem de stock. A chave é isolada por **utilizador** e empresa (usá-la noutra operação dá `422 idempotency.key_reused`) e fica reservada enquanto o primeiro pedido corre: um duplo clique recebe **409 `idempotency.in_progress`**. Se o pedido falhar, a chave é libertada.
- **Concorrência:** saldos (stock, tesouraria, documentos em aberto) e documentos com efeitos têm uma versão (`lock_version`) verificada em cada gravação. Se dois pedidos simultâneos mexerem no mesmo registo, o segundo recebe **409 `concurrency.conflict`** e nada do que fez é gravado: basta repetir. Modelos novos com saldo ou estado devem usar `VersionMixin`.

- **Aprovação de pagamentos (segregação de funções, §12.2):** cada empresa tem um `payment_approval_limit`. Um pagamento a fornecedor acima desse valor fica `pending_approval` — não é numerado, não liquida documentos nem move tesouraria — até alguém **diferente de quem o registou** o aprovar em `POST /accounts/payments/{id}/approve` (permissão `accounts.payments.approve`). Só então se aplicam as alocações, se move o dinheiro e se emite o evento para a Contabilidade. Limite 0 = sem aprovação.

**Fica para depois (endurecimento, não funcional):** fila de erros de integração com repetição automática, e os conectores externos (AGT, bancos, Primavera, mensagens).

Documentação interactiva: `http://localhost:8000/docs`.

### Conceitos
- **Organização (tenant)** contém uma ou várias **empresas**. Todos os dados operacionais têm `tenant_id` e `company_id`.
- **Empresa activa** é indicada em cada pedido pelo cabeçalho `X-Company-Id`. O backend valida o acesso e as permissões em cada endpoint.
- **Sessão (JWT):** `POST /auth/token` (username = email) devolve um **access token** (curto, 60 min) e um **refresh token** (longo, 14 dias). Os pedidos usam `Authorization: Bearer <access token>`; quando este expira, `POST /auth/refresh` troca o refresh token por um novo par (rotação). O refresh token não é aceite como *bearer* e o access token não é aceite em `/auth/refresh`. Validades configuráveis por `ACCESS_TOKEN_EXPIRE_MINUTES` e `REFRESH_TOKEN_EXPIRE_DAYS`.
- **Administrador da organização** (`is_tenant_admin`) gere empresas, utilizadores e perfis. Os restantes utilizadores recebem **perfis por empresa** (`company_admin`, `auditor`, ou perfis próprios).
- **Empresa (CRUD):** criar (`POST /companies`), editar a empresa activa (`PATCH /companies/current`) ou qualquer empresa da organização (`PATCH /companies/{id}`, só admin da organização), e **activar/suspender** (`status`, só admin da organização — uma empresa suspensa é bloqueada no acesso, `company.suspended`). A **moeda base** fica fixa após a criação; o **país** e o **mês de início do exercício** só se podem alterar enquanto não houver movimentos (`company.has_movements`), e alterar o mês **realinha o exercício corrente** (datas e 12 períodos).
- **Utilizador (ciclo de vida):** um utilizador tem nome, email (= login), uma ou mais empresas com perfil, estado (`active` / `invited` / `blocked`) e autenticação por senha + JWT. Pode ser **criado** diretamente com senha (`POST /users`) ou **convidado** (`POST /users/invite`): o convite cria-o em estado `invited` (sem senha utilizável), opcionalmente já com empresas/perfis, e envia um **link por email** para o próprio definir a senha (`POST /auth/accept-invite`), que o passa a `active`. **Activar/bloquear** faz-se em `PATCH /users/{id} {status}` (com proteção anti-auto-bloqueio); **redefinir acesso** em `PATCH /users/{id} {password}` (pelo admin) ou pelo próprio via `POST /auth/forgot-password` → `POST /auth/reset-password`. Um utilizador `invited` ou `blocked` não inicia sessão. O envio de email usa **SMTP** (variáveis `SMTP_*`); sem SMTP configurado, o email não é enviado e, em desenvolvimento, o token é devolvido na resposta para testes (nunca em produção).
- **Séries**: numeração atómica por empresa, tipo documental e exercício (`app/services/series.py`). Formato: `FT A2026/15`. **O número é sempre atribuído pelo servidor**, no momento da emissão ou confirmação: um rascunho ainda não tem número. O `series_id` é opcional nas vendas; sem ele usa-se a série por defeito do ano, criada automaticamente (`A`) no primeiro documento. Se todas as séries do tipo/ano foram fechadas, é preciso criar outra (`series.all_closed`). Uma série fechada deixa de numerar. A série liga-se ao **exercício concreto** (`fiscal_year_id`): se o exercício estiver fechado, não se abre nova série nem se numera (`series.fiscal_year_closed`). Ao criar o exercício, as séries já existentes desse ano ficam ligadas automaticamente. `PATCH /series/{id}` edita a descrição, define a série **por defeito** (repõe as restantes do tipo/exercício) e ajusta o **próximo número** — que só pode **avançar** (reservar/saltar), nunca recuar, para não reutilizar numeração. Série fechada não é editável. **Formato do número ainda simplificado — conformidade AGT por validar (§18.2).**
- **Auditoria**: cada operação grava quem, o quê, quando, valores anteriores/novos, IP e `correlation_id` na mesma transacção.
- **Erros** têm sempre o formato `{"error": {"code", "message", "field", "correlation_id"}}`.
- **Dinheiro**: usar `DecimalType` (`app/models/base.py`), nunca `Float`.

## Correr localmente

```powershell
cd E:\CLACS_ERP\BACKEND
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements-dev.txt
copy .env.example .env      # preencher SECRET_KEY e BOOTSTRAP_ADMIN_*
.venv\Scripts\alembic upgrade head
.venv\Scripts\python -m scripts.seed
.venv\Scripts\uvicorn app.main:app --reload
```

Testes: `.venv\Scripts\python -m pytest`. No GitHub correm sozinhos em cada envio (`.github/workflows/testes.yml`), em SQLite e PostgreSQL, com a verificação das migrações.

Nova migração depois de alterar modelos:
`.venv\Scripts\alembic revision --autogenerate -m "descricao"`

## Deploy no Render

Serviço web com *Root Directory* `BACKEND`, *Build Command* `pip install -r requirements.txt` e *Start Command* `uvicorn app.main:app --host 0.0.0.0 --port $PORT`. **A aplicação corre as migrações no arranque** (`lifespan` → `alembic upgrade head`), por isso o comando de arranque não precisa de as correr.

**Base de dados — usar PostgreSQL em produção.** O SQLite no Render é efémero (é apagado a cada deploy/reinício, salvo com disco persistente pago). Passos:
1. Ter uma base PostgreSQL no Render (ex.: `clacs_bd`).
2. Definir a variável `DATABASE_URL` no painel com o *Internal Database URL* do Render — tal como vem (`postgres://…` ou `postgresql://…`); o código aplica automaticamente o driver **psycopg 3** (`postgresql+psycopg`) e activa `pool_pre_ping`.
3. O driver (`psycopg[binary]`) já está no `requirements.txt`; os modelos (`DecimalType` → `NUMERIC`) e as migrações já são compatíveis. No primeiro arranque as tabelas são criadas pelas migrações.

Variáveis a preencher no painel: `DATABASE_URL`, `SECRET_KEY`, `CORS_ORIGINS`, e (para o seed inicial) `BOOTSTRAP_ADMIN_EMAIL`, `BOOTSTRAP_ADMIN_PASSWORD`.

## Cópias de segurança e monitorização

```powershell
.venv\Scripts\python -m scripts.backup create --dir D:\copias     # copia e prova que se consegue repor
.venv\Scripts\python -m scripts.backup verify D:\copias\clacs-….jsonl.gz
.venv\Scripts\python -m scripts.backup restore D:\copias\clacs-….jsonl.gz --yes
```

- Trabalha sobre a base de `DATABASE_URL`, SQLite ou PostgreSQL; para copiar a de produção a partir de outro computador, usar o *External Database URL* do Render.
- Cada cópia é reposta numa base temporária e comparada registo a registo; só então conta como boa e se apagam as mais antigas (`BACKUP_KEEP`).
- `restore` só escreve numa base **vazia**. **Recuperação:** criar uma base nova, correr `restore`, e só depois apontar o serviço para ela. É preciso a mesma `SECRET_KEY` para as chaves do segundo passo.
- **O ficheiro tem todos os dados da empresa e não está cifrado:** guardar em local protegido e fora do servidor.
- **Cópia diária automática:** definir `BACKUP_DIR`. No Render, só num disco persistente (o disco normal apaga-se a cada reinício); sem ele, fazer a cópia a partir de outro computador.
- **Tarefas automáticas** (alertas, cópia, avisos): correm dentro do serviço, de minuto a minuto. Num plano que adormece, correm quando o serviço acordar. Alternativa: `SCHEDULER_ENABLED=false` e um cron com `python -m scripts.run_jobs`.
- **Avisos técnicos:** `MONITOR_EMAIL` recebe, no máximo uma vez por hora, erros do servidor, base sem resposta e cópias falhadas ou atrasadas. Se o próprio serviço parar, não avisa: para isso é preciso um vigilante externo sobre `/health`.

## Próximas fases
2. Inventários (armazéns, movimentos, reservas, valorização) · 3. Compras · 4. Contas Correntes · 5. Tesouraria · 6. Contabilidade · 7. RH.

Pendente de validação (§18.2): tipos documentais/AGT, impostos, plano de contas.
