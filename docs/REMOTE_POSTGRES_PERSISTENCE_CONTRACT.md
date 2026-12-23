# Contrato de persistência remota — decisão técnica

Status: proposta técnica; não implementada e não autorizada para produção.

## Objetivo

Substituir o estado autoritativo local (SQLite e arquivos JSON) por PostgreSQL gerenciado, mantendo isolamento por usuário/tenant, transações, recuperação e operação fail-closed. O banco independente Supabase é uma opção candidata; a seleção final e qualquer criação de schema exigem aprovação explícita.

## Inventário de estado que precisa migrar

| Componente atual | Estado atual | Requisito remoto |
|---|---|---|
| DecisionStore | SQLite local | CRUD transacional por tenant; preservar ordenação e proveniência |
| PersistentOperationalRecorder / OperationMemory | JSON local | eventos/observações duráveis e append-only quando aplicável |
| ExecutionLedger | JSON local | ledger imutável, idempotência por chave de operação |
| ExecutionLifecycleStore | JSON local | transições atômicas e controle de versão |
| RuntimeCheckpointStore | JSON local | checkpoint consistente com ledger/lifecycle |
| AutomationLifecycleStore | JSON local | estado durável e recuperação após restart |
| RecoveryCoordinator | combina stores locais | recuperar somente a partir de estado remoto consistente |

O inventário é uma lista de componentes observados no código, não prova de que todos já tenham contrato de serialização ou identidade de tenant.

## Decisões obrigatórias antes de implementar

1. **Banco autoritativo único:** não manter Supabase e Render Postgres como bancos concorrentes. Se Supabase for escolhido, Render hospeda somente o processo web/worker. Se Render Postgres for escolhido, Supabase não deve receber cópias autoritativas.
2. **Identidade:** derivar tenant/user exclusivamente de JWT validado (assinatura, issuer, audience, exp, nbf, subject e claims de tenant). Nunca aceitar tenant_id ou user_id confiado do corpo/header do cliente.
3. **RLS e privilégio mínimo:** tabelas privadas com RLS; papéis de runtime sem BYPASSRLS; service role somente em operações de backend explicitamente delimitadas. Testar isolamento entre dois usuários.
4. **Transações:** gravação do ledger, lifecycle e checkpoint precisa de fronteiras transacionais definidas. Não simular transação com múltiplos arquivos/requests independentes.
5. **Idempotência:** toda mutação repetível deve ter chave única e resultado recuperável. Repetição não pode duplicar operações nem avançar cursores de forma regressiva.
6. **Concorrência:** usar versionamento otimista ou locks por agregado; impedir que workers concorrentes sobrescrevam estados mais recentes.
7. **Sem fallback silencioso:** quando CONTROLADOR_REMOTE_ACCESS_REQUIRED estiver ativo, falha de conexão/schema/auth interrompe startup ou mutação; nunca gravar em SQLite/JSON local como fallback.
8. **Segredos:** credenciais somente em variáveis/secret manager do host, nunca em Git, frontend, logs ou respostas de health.
9. **Recuperação:** backup automatizado, restore testado, health de dependência separado de liveness e teste de restart/multi-instância.
10. **Custo:** antes de criar banco/serviço, verificar limites atuais do plano, suspensão por inatividade, armazenamento, egress e possibilidade de cobrança. Nenhum recurso pago deve ser ativado sem aprovação.

## Sequência de implementação proposta

1. Aprovar o banco autoritativo e a política de identidade.
2. Desenhar migrations versionadas e revisar RLS com testes negativos/positivos.
3. Implementar adaptador PostgreSQL e testes de contrato para cada store; manter adaptadores locais apenas para desenvolvimento.
4. Migrar ledger/lifecycle/checkpoints com transações e idempotência; definir estratégia de migração de dados locais (export/import auditável), sem importar dados automaticamente.
5. Implementar verificador OIDC/JWT e vincular tenant validado ao contexto da requisição.
6. Conectar health/readiness ao banco e identidade sem expor segredos.
7. Executar testes com dois usuários, restart, concorrência, backup/restore e PC desligado.
8. Somente após aprovação explícita, provisionar serviço e fazer deploy em ambiente de teste.

## Critérios de aceite

- Zero gravações autoritativas em SQLite/JSON quando o modo remoto obrigatório estiver ativo.
- Leitura e escrita persistem após restart e entre duas instâncias/dispositivos.
- Usuário A não lê nem altera registros do usuário B, inclusive por IDs adivinhados.
- Repetição de requisição e concorrência não duplicam operações nem regridem cursores.
- Ledger, lifecycle e checkpoint não divergem em falhas simuladas.
- Restore de backup validado por teste documentado.
- Health indica dependências reais; liveness não é confundido com readiness.
- REAL permanece bloqueado; nenhum endpoint de hospedagem invoca operações MT5.
- Nenhuma posição DEMO externa é importada, alterada ou fechada durante os testes.

## Estado atual verificado

- O código ainda compõe SQLite e arquivos JSON locais.
- O guard de armazenamento remoto falha fechado, mas é somente preflight; não é adaptador nem teste de conexão.
- O projeto Supabase independente está ativo, porém sem tabelas públicas da aplicação.
- O workspace Render não tem serviço nem instância PostgreSQL.
- Não existe prova de OIDC/JWT verificado no runtime.
- Portanto, produção e 24/7 continuam bloqueados.

## Limite desta alteração

Este documento registra o contrato e a sequência de trabalho. Não cria tabelas, migrations, credenciais, serviços, cobrança, deploy, merge, nem altera execução financeira.
