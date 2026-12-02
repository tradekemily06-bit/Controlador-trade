# Inventário de persistência e classificação multi-tenant

**Status:** auditoria estática inicial; não é atestado de prontidão multi-tenant.  
**Escopo:** `integration/standalone_runtime.py`, adapters de armazenamento e configuração `from_environment()`.  
**Regra:** SQLite permanece válido para o runtime local de SIMULAÇÃO. A existência de um adapter PostgreSQL em uma área não comprova que todos os dados de tenant foram migrados, isolados, cobertos por backup ou recuperáveis.

## Classificação observada no runtime

| Dado/repositório | Caminho local observado | Classificação correta para desenho remoto | Adapter PostgreSQL observado | Situação |
|---|---|---|---|---|
| Preferências e estado do Ecossistema | `tenant-state.sqlite3` | tenant + subject | `PostgresTenantStorage` genérico | Adapter selecionável; runtime local continua usando SQLite por padrão |
| Conexões de provedores | `tenant-state.sqlite3` | tenant + subject; segredos resolvidos separadamente | `PostgresTenantStorage` genérico | Adapter selecionável; não prova integração de secret manager |
| Memória de decisões | `tenant-state.sqlite3` para memória tenant; `decision-memory.sqlite3` para `DecisionStore` local | tenant + subject para memória escopada; histórico local separado | `PostgresTenantStorage` genérico para memória escopada | O `DecisionStore` principal ainda é instanciado localmente |
| Ciclos de timeframe | `tenant-state.sqlite3` | tenant + subject | `PostgresTenantStorage` genérico | Adapter selecionável |
| OAuth state cTrader | `tenant-ctrader-oauth-state.sqlite3` | tenant + subject; estado temporário e de uso único | Adapter injetável | Fallback SQLite permanece quando não injetado |
| OAuth tokens cTrader | `tenant-ctrader-oauth-tokens.sqlite3` | tenant + subject; segredo cifrado | Adapter injetável | Cifra KMS é exigida para habilitar cTrader, mas persistência PostgreSQL não é obrigatória no runtime local |
| Tokens relay MT5 | `tenant-mt5-relay-tokens.sqlite3` | tenant + subject; segredo/token | Adapter injetável | Fallback SQLite permanece |
| Segredos webhook TradingView | `tenant-tradingview-webhook-secrets.sqlite3` | tenant + subject; segredo/token | Adapter injetável | Fallback SQLite permanece |
| Alertas TradingView | `tenant-tradingview-alerts.sqlite3` | tenant + subject | Adapter injetável | Fallback SQLite permanece |
| Evidências e resultados de sinais | `tenant-signal-evidence.sqlite3` | tenant + subject; evidência imutável/append-only | Adapter injetável | Fallback SQLite permanece |
| Experimentos/strategy trials | `tenant-signal-evidence.sqlite3` | tenant + subject | Adapter injetável | Compartilha arquivo SQLite com evidências; adapter próprio selecionável |
| Aprendizado operacional | `tenant-signal-evidence.sqlite3` | tenant + subject | Adapter injetável | Compartilha arquivo SQLite com evidências; adapter próprio selecionável |
| Snapshots de mercado | `tenant-signal-evidence.sqlite3` | tenant + subject, com proveniência | Adapter injetável | Adapter PostgreSQL existe; fallback SQLite permanece |
| Monitor/ciclos de mercado geral | `market-timeframe-monitor.sqlite3` | tenant + subject ou dado de mercado compartilhado, conforme origem e assinatura | Adapter injetável | A classificação depende da origem; não presumir compartilhado |
| Monitor de contas/conexões | `tenant-connection-timeframe-monitor.sqlite3` | tenant + subject | Adapter injetável | Fallback SQLite permanece |
| Histórico do Assistente | `assistant-conversations.sqlite3` | tenant + subject, owner-bound | Adapter PostgreSQL dedicado | `from_environment()` possui caminho PostgreSQL; runtime direto ainda permite SQLite |
| Reserva Fiscal | `fiscal-reserve.sqlite3` e arquivos/partições da `TenantFiscalStoreFactory` | owner-bound, tenant + subject | Adapter PostgreSQL fiscal | Adapter existe; runtime local ainda instancia filas SQLite |
| Outbox legado de notificações | `notification-outbox.sqlite3` | local/single-user; não reutilizar como outbox multi-tenant | Não é o outbox tenant | Continua local e separado |
| Outbox de notificações tenant | Adapter fornecido por injeção | tenant + subject | Adapter injetável e worker dedicado | Não presumir PostgreSQL/durabilidade só pela injeção |
| Recibos Web Push | Serviço de recibos injetado | tenant + subject + dispositivo | Serviço/armazenamento injetado | Requer contexto validado e ACK por dispositivo; não há prova de deployment |
| Evidências de notícias | `news-evidence.sqlite3` quando o builder local é usado | tenant + subject ou shared-system, explicitamente separado | Adapter PostgreSQL compartilhado disponível via configuração | Shared só é aceito com identidade de sistema e chave separadas; caso contrário não classificar como compartilhado |
| Calendário econômico | depende do worker/store configurado; SQLite local ainda pode ser usado fora do caminho PostgreSQL | shared, append-only, leitura ampla e ingestão restrita | `PostgresEconomicCalendarStore` | Adapter exige login dedicado de ingestão; CI PostgreSQL 16 ainda falha no INSERT |
| Estado geral do app e notificações locais | `ecosystem-state.sqlite3` | local/single-user | Não deve ser automaticamente tratado como dado tenant remoto | Manter para SIMULAÇÃO local |
| Migrações e auditoria | tabelas PostgreSQL de schema/identidade; logs locais conforme configuração | infraestrutura/controle | PostgreSQL e infraestrutura | Não são dados de usuário; acesso administrativo separado |

## Regras de classificação

1. **Tenant + subject:** todo registro precisa carregar ambos os identificadores, e toda leitura/escrita precisa ser vinculada ao contexto verificado. RLS deve estar habilitada e em modo FORCE quando aplicável.
2. **Owner-bound:** dados fiscais e históricos cujo proprietário é resolvido por vínculo explícito. Um ID fornecido pelo cliente não é prova de propriedade.
3. **Shared-system:** notícias públicas e calendário só podem usar identidade de serviço dedicada, distinta dos usuários e com política própria. Escrita de ingestão deve ser restrita e auditável.
4. **Local/single-user:** SQLite local continua permitido em SIMULAÇÃO local e não pode ser promovido implicitamente a persistência compartilhada.
5. **Infrastructure:** migrações, leases e auditoria operacional exigem papéis e permissões próprios; não podem ser acessados por login de usuário como se fossem dados comuns.

## Barreira multi-tenant — primeira camada implementada

O modo remoto deve falhar fechado antes de iniciar HTTP ou workers, salvo quando todos os requisitos abaixo forem verdadeiros:

- identidade de entrada validada criptograficamente por uma fronteira confiável;
- membership ativo validado no servidor para cada operação e contexto limpo ao trocar de usuário;
- adaptador PostgreSQL explícito para cada repositório tenant/subject ou owner-bound habilitado;
- stores shared-system com identidade, chave e política separadas;
- atestação de banco compartilhado e durabilidade válida, não apenas uma flag de configuração;
- RLS/FORCE RLS, papéis restritos e grants verificados com logins não-superuser;
- nenhuma criação silenciosa de SQLite para repositório remoto obrigatório;
- workers externos com provedor de proprietários, validador de membership, secret manager e supervisor reais;
- backup/restore e recuperação de leases demonstrados em ambiente isolado.

A primeira camada foi implementada em `integration/multitenant_storage_gate.py`, ativada por `CONTROLADOR_MULTI_TENANT_STORAGE_REQUIRED` e chamada em `StandaloneRuntime.from_environment()` antes do retorno do runtime. Ela exige presença explícita dos 21 adapters classificados como necessários; se algum faltar, a inicialização é interrompida com erro que identifica os adapters ausentes e proíbe fallback SQLite. A flag é distinta de `CONTROLADOR_REMOTE_ACCESS_REQUIRED`, e o modo local não ativa essa validação.

**Limite desta entrega:** a barreira é deliberadamente conservadora e atualmente bloqueia o modo multi-tenant enquanto adapters não conectados (notificações, OAuth, tokens MT5/TradingView e outros) forem ausentes. Presença de objeto não prova RLS, isolamento, durabilidade, backup/restore ou confiança do adapter. Esses requisitos permanecem validações independentes.

## Bloqueios conhecidos que impedem declarar a fundação concluída

- PostgreSQL 16: o workflow da PR #614 falha com `permission denied for table controlador_economic_calendar_observations` ao inserir com login restrito. O erro precisa ser resolvido verificando privilégios efetivos, associação de papel, schema e histórico de migração; não elevar privilégios.
- Workers: interfaces para provider/validator existem, mas não há evidência de provedores reais e secret manager implantados.
- Web Push: transporte pinado e validações estáticas não substituem handshake TLS real contra endpoint de provedor nem teste de ACK de dispositivo.
- PostgreSQL workers: falta teste real com dois proprietários, dois workers concorrentes, lease expirado e recuperação após encerramento abrupto.
- Adaptadores: vários stores ainda aceitam fallback SQLite; a barreira remota abrangente ainda não existe.
- Sete áreas: a integração end-to-end em SIMULAÇÃO ainda precisa de matriz de testes e evidências por fluxo.

## Próximas verificações

1. Expandir os testes de classificação para confirmar que cada construtor usa o adapter correto e não cria SQLite oculto.
2. Fortalecer a barreira com atestação de identidade, RLS, durabilidade e worker externo; a verificação atual cobre presença de adapters.
3. Corrigir o calendário por diagnóstico de privilégios efetivos no PostgreSQL 16.
4. Criar composição real de identidade/membership/segredos apenas com provedores da implantação, nunca com chaves fictícias.
5. Validar TLS, isolamento, concorrência e recuperação no PostgreSQL 16.
6. Executar a matriz das sete áreas em SIMULAÇÃO.

**Este documento registra o que foi observado no código. Não afirma que os requisitos remotos estejam atendidos e não autoriza REAL, ordens, movimentações financeiras, migrações de produção ou criação de infraestrutura.**
