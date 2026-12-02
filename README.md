# SQL Ledger Warehouse

Projeto de modelagem relacional e SQL avançado sobre **PostgreSQL 16**, combinando um **razão contábil OLTP em partida dobrada** (com invariantes garantidas pelo próprio banco, particionamento declarativo por data, triggers de auditoria e testes de concorrência reais) com uma **camada analítica** (CTE recursiva, *window functions*, views materializadas com refresh concorrente e detecção de anomalias) e **benchmarks reais de `EXPLAIN (ANALYZE, BUFFERS)` sobre 1,1 milhão de linhas**.

## Visão geral

Sistemas financeiros não podem depender apenas de validação na camada de aplicação para preservar o equilíbrio contábil. Este repositório demonstra como impor regras fortes diretamente no PostgreSQL 16 e escalar consultas analíticas sobre o mesmo modelo:

- **Schema OLTP normalizado em partida dobrada** (`sql/migrations/0001_oltp_core.sql`):
  - `customers`, `products`, `fee_schedules`, `accounts` (árvore hierárquica auto-referenciada), `journal_entries` e `ledger_lines` (**particionadas mensalmente por `RANGE (posted_date)`** de `2025-01` a `2028-12` + partição `DEFAULT` + função `ensure_monthly_partitions`), `journal_idempotency_keys` (unicidade global de `idempotency_key` entre partições), `settlement_queue` e `audit_log`.
  - Valores monetários estritamente em **centavos inteiros (`BIGINT`)** com `CHECK (amount_cents > 0)`.
- **Invariantes e triggers no banco** (`sql/migrations/0002_invariants_and_triggers.sql`):
  - **Equilíbrio de partida dobrada garantido no `COMMIT`**: `CONSTRAINT TRIGGER ... DEFERRABLE INITIALLY DEFERRED` em `journal_entries` e `ledger_lines` exige ≥ 2 linhas, moeda única e `SUM(DEBIT) = SUM(CREDIT)` por lançamento.
  - **Imutabilidade contábil**: impede `DELETE`, `TRUNCATE` (na tabela pai e em cada partição), `UPDATE` de campos financeiros/identidade (`id`, `amount_cents`, `side`, `account_id`, `created_at`), desreconciliação (`TRUE → FALSE`) e inserção de linhas em lançamentos `REVERSED`; permite apenas marcar a conciliação de forma unidirecional (`FALSE → TRUE`).
  - **Guarda de conta analítica**: bloqueia lançamentos em contas sintéticas (`is_posting_account = FALSE`), inativas ou com moeda divergente.
  - **Auditoria append-only**: triggers em `accounts` e `fee_schedules` gravam `old_data` e `new_data` em `JSONB` na tabela `audit_log`.
- **Migrações versionadas com checksum** (`src/sql_ledger_warehouse/migrator.py`): aplicação idempotente com verificação `SHA-256` em `schema_migrations` (aborta se uma migração já aplicada for alterada).
- **Seed sintético determinístico >= 1 milhão de linhas** (`src/sql_ledger_warehouse/seed.py`): gera `550.000` `journal_entries` e **`1.100.000` `ledger_lines`** balanceadas server-side via `generate_series`, passando integralmente pelas triggers de partida dobrada.
- **Camada analítica** (`sql/migrations/0003_analytical_layer.sql` e `sql/analytics/`):
  - `v_chart_of_accounts_hierarchy` + `01_chart_of_accounts_rollup.sql`: **CTE recursiva** construindo a árvore do plano de contas e agregando saldos das folhas até os nós-raiz (balancete hierárquico).
  - `02_running_balance_and_moving_avg.sql`: **Window functions** (`SUM(...) OVER` para saldo corrente, média móvel de 7 dias e `DENSE_RANK()` por atividade diária).
  - `03_reconciliation_and_anomalies.sql`: detecção de outliers estatísticos (`z-score > 3`) por produto usando `AVG` e `STDDEV_POP` em janelas.
  - Views materializadas `mv_daily_account_balances` e `mv_monthly_product_revenue` com índices únicos para `REFRESH MATERIALIZED VIEW CONCURRENTLY`.

## Diagrama Entidade-Relacionamento

```mermaid
erDiagram
    customers ||--o{ accounts : owns
    customers ||--o{ journal_entries : initiates
    products ||--o{ fee_schedules : prices
    products ||--o{ journal_entries : categorizes
    accounts ||--o{ accounts : parent_of
    accounts ||--o{ ledger_lines : debits_or_credits
    journal_entries ||--|{ ledger_lines : contains
    journal_entries ||--o| journal_idempotency_keys : enforces_global_idempotency
    journal_entries ||--o{ settlement_queue : enqueues

    customers {
        bigint id PK
        varchar external_ref UK
        varchar full_name
        varchar segment
        char country_code
        varchar status
    }

    products {
        bigint id PK
        varchar sku UK
        varchar name
        varchar category
        int default_fee_bps
    }

    fee_schedules {
        bigint id PK
        bigint product_id FK
        varchar segment
        int fee_bps
        bigint fixed_fee_cents
        date effective_from
        date effective_to
    }

    accounts {
        bigint id PK
        varchar code UK
        bigint parent_id FK
        varchar name
        varchar account_type
        char currency
        bool is_posting_account
    }

    journal_entries {
        bigint id PK
        date posted_date PK
        varchar idempotency_key
        bigint customer_id FK
        bigint product_id FK
        varchar status
        varchar description
    }

    journal_idempotency_keys {
        varchar idempotency_key PK
        bigint journal_entry_id FK
        date posted_date FK
        timestamptz created_at
    }

    ledger_lines {
        bigint id PK
        bigint journal_entry_id FK
        date posted_date PK
        bigint account_id FK
        varchar side
        bigint amount_cents
        char currency
        bool reconciled
        timestamptz reconciled_at
    }

    settlement_queue {
        bigint id PK
        bigint journal_entry_id FK
        date posted_date FK
        varchar status
        int attempts
        varchar locked_by
    }

    audit_log {
        bigint id PK
        varchar table_name
        varchar operation
        text record_pk
        jsonb old_data
        jsonb new_data
        timestamptz changed_at
    }
```

## Benchmarks reais (`EXPLAIN (ANALYZE, BUFFERS)`)

### Ambiente medido

- **Banco:** `PostgreSQL 16.6, compiled by Visual C++ build 1942, 64-bit`
- **Configuração:** `shared_buffers = 256MB`, `work_mem = 32MB`, `effective_cache_size = 1GB`
- **Sistema operacional / CPU:** Windows 11 (`Windows-11-10.0.26200-SP0`), AMD64 Family 26 Model 68 (AMD Ryzen 9 9900X)
- **Volume:** `550.000` `journal_entries` e **`1.100.000` `ledger_lines`** distribuídos em 24 partições mensais (seed determinístico concluído em `150,3 s` com todas as triggers ativas)
- **Metodologia:** 2 execuções de aquecimento + mediana de 5 execuções com `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)`, primeiro sem os índices de `0004_performance_indexes.sql` (`ANALYZE ledger_lines`) e depois aplicando `0004_performance_indexes.sql` + `VACUUM ANALYZE ledger_lines`.

### Resultados antes × depois dos índices

| Consulta | Índice aplicado (`0004`) | Antes (mediana) | Depois (mediana) | Ganho | Buffers (antes → depois) | Plano (antes → depois) |
|---|---|---:|---:|---:|---:|---|
| `Q1_covering_account_balance_90d` | Covering `(account_id, posted_date) INCLUDE (side, amount_cents, currency)` | `22,269 ms` | `3,579 ms` | **6,22×** | `1.727 → 135` | `Seq Scan → Index Only Scan` |
| `Q2_partial_unreconciled_queue_30d` | Parcial `(posted_date, account_id) WHERE NOT reconciled` | `1,528 ms` | `0,046 ms` | **33,22×** | `559 → 106` | `Seq Scan → Index Scan` |
| `Q3_composite_running_balance_quarter` | Composto `(account_id, posted_date, id)` | `23,274 ms` | `0,307 ms` | **75,81×** | `1.785 → 380` | `Seq Scan → Index Scan` |

> **Observação:** mesmo no cenário "antes", o particionamento declarativo por `posted_date` já realizava *partition pruning* (lendo apenas as 1–3 partições da janela consultada em vez das 48 partições mensais). Os índices de `0004` eliminam os *Seq Scans* dentro das partições podadas e, no caso da Q1, o índice *covering* + `VACUUM ANALYZE` habilita `Index Only Scan` com 92,2% menos blocos lidos. Os tempos em milissegundos são medianas de uma execução local e variam naturalmente conforme cache do sistema operacional e carga da máquina; a redução de buffers e a mudança nos tipos de scan (`Seq Scan → Index Only Scan / Index Scan`) são determinísticas.

## PostgreSQL 16 × SQL Server (T-SQL): comparação de dialeto

Como referência prática para quem transita entre **SQL Server** e **PostgreSQL 16**, abaixo estão as principais equivalências e diferenças aplicadas neste projeto:

| Recurso | PostgreSQL 16 (usado aqui) | SQL Server (T-SQL) | Diferença prática |
|---|---|---|---|
| Chave autoincremental | `GENERATED ALWAYS` / `BY DEFAULT AS IDENTITY` | `BIGINT IDENTITY(1,1)` | PostgreSQL segue o padrão ANSI SQL; tabelas mestras usam `ALWAYS`, enquanto `journal_entries`/`ledger_lines` usam `BY DEFAULT` para permitir IDs explícitos no seed sem `SET IDENTITY_INSERT ON`. |
| Invariante multi-linha no `COMMIT` | `CONSTRAINT TRIGGER ... DEFERRABLE INITIALLY DEFERRED` | Não existe trigger diferido até o `COMMIT` | No SQL Server, validações multi-linha de partida dobrada costumam ficar em *stored procedure* transacional ou validação explícita antes do `COMMIT`. |
| Particionamento por data | `PARTITION BY RANGE (posted_date)` declarativo | `PARTITION FUNCTION` + `PARTITION SCHEME` + *filegroups* | No PostgreSQL, cada partição é uma tabela filha gerenciável diretamente (`ATTACH`/`DETACH PARTITION`). |
| Fila concorrente sem contenção | `SELECT ... FOR UPDATE SKIP LOCKED` | `SELECT ... WITH (UPDLOCK, ROWLOCK, READPAST)` | Mesma semântica de fila concorrente; sintaxe de *table hints* no T-SQL vs cláusula `FOR UPDATE` no Postgres. |
| Índice parcial / filtrado | `CREATE INDEX ... WHERE NOT reconciled` | `CREATE INDEX ... WHERE reconciled = 0` | Ambos suportam índices filtrados e índices *covering* com `INCLUDE (...)`. |
| Views materializadas | `MATERIALIZED VIEW` + `REFRESH ... CONCURRENTLY` | `VIEW WITH SCHEMABINDING` + `UNIQUE CLUSTERED INDEX` | No SQL Server a *indexed view* é mantida síncrona a cada escrita (com restrições severas de SQL); no Postgres o refresh é explícito e assíncrono/concorrente. |
| Análise de plano e I/O | `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` | `SET STATISTICS IO, TIME ON` + Execution Plan XML | No Postgres `BUFFERS` mostra `Shared Hit`/`Read` diretamente em cada nó do plano; no SQL Server os *logical reads* saem agregados por tabela. |
| Isolamento estrito | `SERIALIZABLE` via SSI (MVCC sem bloquear leitores) | `SERIALIZABLE` via *key-range locks* (ou `SNAPSHOT` para MVCC) | O SSI do PostgreSQL detecta *write skew* sem bloqueios de leitura, lançando `SQLSTATE 40001` para retentativa da aplicação. |

## Como rodar

### Pré-requisitos

- Python 3.12+ e [uv](https://docs.astral.sh/uv/)
- Docker Compose (ou uma instância local de PostgreSQL 16)

### 1. Subir o PostgreSQL 16 e instalar dependências

```bash
docker compose up -d --wait
uv sync --python 3.12
```

*(Se usar uma instância local de PostgreSQL 16 em outra porta/credencial, defina `SLW_DATABASE_URL`.)*

### 2. Aplicar migrações, popular 1,1M de linhas e rodar benchmarks

```bash
uv run --python 3.12 slw migrate
uv run --python 3.12 slw seed --entries 550000 --batch-size 50000
uv run --python 3.12 slw benchmark
```

### 3. Executar a suíte de testes, lint e tipagem estrita

```bash
uv run --python 3.12 pytest -v
uv run --python 3.12 ruff check .
uv run --python 3.12 ruff format --check .
uv run --python 3.12 mypy src tests
```

Os testes criam e destroem automaticamente um banco isolado (`ledger_warehouse_test`) na mesma instância PostgreSQL 16, validando:
- idempotência das migrações, proteção de checksum e *partition pruning* (`test_migrations_and_schema.py`);
- partida dobrada balanceada/desbalanceada, lançamentos vazios, bloqueio de conta sintética, imutabilidade contábil e triggers de auditoria (`test_invariants_and_triggers.py`);
- concorrência real com `FOR UPDATE SKIP LOCKED` (4 threads / 40 itens), isolamento `SERIALIZABLE` (*write skew* `40001`) e detecção de deadlock `40P01` (`test_concurrency.py`);
- CTE recursiva hierárquica, *window functions* (saldo corrente verificado linha a linha), detecção de anomalias (*z-score* > 3) e `REFRESH MATERIALIZED VIEW CONCURRENTLY` (`test_analytics.py`).

## Limitações conhecidas

- As partições mensais pré-criadas cobrem `2025-01` até `2028-12`, e a função `ensure_monthly_partitions(p_from, p_to)` permite estender meses futuros de forma idempotente. Caso algum lançamento caia na partição `DEFAULT` antes da criação da partição mensal correspondente, o PostgreSQL bloqueia `CREATE TABLE ... PARTITION OF` até que essas linhas sejam drenadas (mover para tabela temporária, criar a partição do mês e reinserir).
- A view materializada `mv_monthly_product_revenue` usa `INNER JOIN` com `customers` e `products`; lançamentos contábeis internos sem cliente ou produto associado são contabilizados em `mv_daily_account_balances` e no balancete hierárquico, mas não entram na visão de receita por produto.
- O trigger `DEFERRABLE INITIALLY DEFERRED` valida cada lançamento no `COMMIT`, o que impõe custo proporcional em cargas massivas (`150,3 s` para `1.100.000` linhas com validação linha a linha ativa). Em cargas de migração histórica, normalmente se valida o lote previamente ou se usa particionamento com `ATTACH PARTITION`.
- O `docker-compose.yml` usa credenciais padrão de desenvolvimento local (`ledger_dev_only`); nunca reutilize esses valores fora de ambiente local.

## Licença

Distribuído sob licença [MIT](LICENSE) — Copyright (c) 2026 EaRHickenbick.
