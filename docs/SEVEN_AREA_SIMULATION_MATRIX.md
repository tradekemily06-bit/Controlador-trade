# Matriz de sete áreas — SIMULAÇÃO local

**Escopo:** contrato de despacho da inteligência única e rotas read-only do runtime standalone.
**Fora do escopo:** alteração de UI/Lovable, conexão a broker, execução REAL, ordens, movimentação financeira ou provisionamento de infraestrutura.

| Ordem | Área | Rotas/API principais | Serviços e persistência reutilizados | Regra de segurança |
|---:|---|---|---|---|
| 1 | Cabine de Comando | `/api/health`, `/api/readiness`, `/api/notifications`, `/api/notifications/status` | status operacional, risco, notificações, observabilidade e backup status | leitura; não concede autoridade de execução |
| 2 | Análise | `/api/analysis/run`, `/api/analysis/report`, `/api/analysis/statistics` | provedor de mercado selecionado, snapshots, evidências de sinais, calendário e notícias | timeframe e validade próprios; score não é probabilidade de lucro |
| 3 | Estudo | `/api/study/route` | replay, strategy trials, aprendizado, calibração e currículo | pesquisa/simulação; não envia ordens |
| 4 | Memória | `/api/memory/decisions`, `/api/memory/decisions/outcome`, `/api/memory/operation-learning` | memória de decisões, resultados e aprendizado operacional | escopo tenant + subject; trilha de auditoria |
| 5 | Reserva Fiscal | `/api/fiscal/summary`, `/api/fiscal/pending/domestic`, `/api/fiscal/pending/foreign`, `/api/fiscal/entries` | TenantFiscalStoreFactory, filas Brasil e Exterior e histórico fiscal | vínculo de proprietário verificado; nenhuma transferência de dinheiro |
| 6 | Assistente do Ecossistema | `/api/assistant/status`, `/api/assistant/ask`, `/api/assistant/conversations` | Assistente e histórico PostgreSQL tenant-scoped | somente consulta/análise; sem ordens ou movimentação |
| 7 | Central | `/api/intelligence/architecture`, `/api/intelligence/route`, `/api/market-data/*`, `/api/user/preferences` | roteador de inteligência único, provedores, conexões, preferências e SaaS foundation | configuração e leitura; sem autoridade de execução |

## Evidência automatizada

- `tests/test_seven_area_simulation_matrix.py`: constrói a aplicação standalone com serviços determinísticos locais, confirma a ordem das sete áreas, confirma que todos os sete handlers estão registrados e que nenhum handler concede `execution_authorized` ou envia ordens.
- `tests/test_standalone_app.py`: cobre rotas API e contratos tenant-scoped por domínio, incluindo Análise, Memória, Fiscal, Assistente e arquitetura read-only.
- `core/unified_intelligence.py`: `VISIBLE_APPLICATION_AREAS` inclui agora Memória na navegação/arquitetura pública; o contrato é Cabine, Análise, Estudo, Memória, Reserva Fiscal, Assistente e Central.

## Limites que não podem ser confundidos com aprovação de produção

A matriz de despacho usa serviços de simulação/fakes e valida contratos do backend; não prova que sete telas Lovable estejam conectadas a um deployment real, que cada fonte de mercado esteja ativa, que o calendário/notícias tenham ingestão operacional, ou que os dados de cada área tenham sido restaurados de um backup real. A prova de API local completa, com PostgreSQL real e identidade real, continua separada.

O runtime deve permanecer em SIMULAÇÃO. O gate multi-tenant remoto exige todos os 21 adapters, identidade OIDC real, membership verificado, secret manager do host, papéis restritos e atestação assinada de backup/restauração. Sem essas evidências, o acesso remoto de produção permanece bloqueado.
