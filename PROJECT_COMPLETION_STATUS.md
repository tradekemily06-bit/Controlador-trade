# Controlador Trading — status de conclusão

> **OVERRIDE OPERACIONAL ATUAL — 12/12/2026:** o MT5 está em fase somente leitura. O round-trip DEMO de 01/10/2026 descrito no histórico abaixo é evidência histórica daquele ambiente, não autorização atual nem prova de que o runtime presente está conectado. No código atual, os adapters DEMO/REAL e a ponte remota bloqueiam envio/fechamento; os scripts físicos antigos foram desativados. Nenhuma ordem, fechamento ou alteração de posição é permitido. A leitura atual ainda depende de validação no Windows real. REAL permanece desabilitado.

## Estado atual

O estado de cada marco deve ser distinguido entre implementado no código, validado por testes/CI e validado fisicamente em runtime externo. O mapa macro não usa o número de P como porcentagem de conclusão: integração, testes e runtime são avaliados por evidência.

O núcleo técnico, as fronteiras de segurança, a interface e a primeira camada de proteção SaaS do ecossistema estão implementados. A integração histórica de referência é **IC Markets MT5 DEMO**. Nesta missão, o controlador REAL está permanentemente bloqueado por hard gate no código; contratos históricos de autorização não habilitam execução.

**Estado desta versão:** o caminho DEMO foi preparado, testado e **validado fisicamente em 2026-10-01** com terminal MetaTrader 5 compatível e conta IC Markets DEMO conectada. A evidência inclui preflight, `order_check()`, `order_send()`, identificadores de abertura/fechamento, fechamento e confirmação de zero posições Controlador remanescentes. A arquitetura mantém contratos históricos de gateway, autorização, admission e safety gate. O hard gate atual impede prepare, confirm, close e reconcile antes de acessar runtime/gateway; variáveis de ambiente não conseguem habilitar REAL. **Nenhuma operação REAL foi validada fisicamente neste ambiente.**

## Integração macro consolidada

- P41–P46 possuem composição explícita em `ControlledAutomationService`, preservando as fronteiras individuais e sem conceder autoridade de execução.
- P44 exige `cycle_id` consistente entre ciclo de automação e `ExecutionIntent`.
- P48 impede observações de resultado anteriores ao fechamento do ciclo.
- P47–P53 permanecem ligados à cadeia factual de fechamento, reconciliação e aprendizado; P51/P52 só promovem registros reconciliados/VERIFIED a evidência.
- P120–P127 mantêm as fronteiras broker-agnostic de resultado, reconciliação, dados de mercado, ordem, sessão, Sandbox/DEMO e segurança pré-REAL.
- P127 mantém MT5 DEMO como integração operacional concreta; cTrader permanece isolado como alternativa futura.
- P128–P149 estão presentes no código como sequência posterior de integração/validação; não devem ser interpretados como 100% concluídos apenas pelo número: cada capacidade deve ser verificada por seus testes e runtime.

## Concluído no código/testes

- Núcleo de decisão independente de corretora/plataforma.
- Fluxo dados → análise → score/filtros → decisão → risco → execução → auditoria.
- Contratos de dados de mercado e execução.
- Gateway de execução com kill switch, bloqueio de duplicidade e comportamento fail-closed.
- Persistência/controle de estados de execução e tratamento explícito de `UNKNOWN`.
- Reconciliação externa.
- Validações de segurança antes de qualquer uso REAL.
- Boundary cTrader DEMO/OAuth preservada como integração futura.
- Adapter IC Markets MT5 DEMO.
- Preflight somente leitura para confirmar disponibilidade e conta DEMO.
- Testes de segurança do adapter e do preflight.
- Runbook para a primeira conexão MT5 DEMO.
- Interface web responsiva para celular e notebook.
- Risk Gate e proteções visíveis.
- Memória, estatísticas, replay e feedback operacional.
- CI com suíte de testes, auditoria de dependências e compilação. No HEAD `080304fb17998b83198d886d9bf4aef33b3e3f48`: 3.256 testes aprovados, 37 ignorados e 48 subtestes aprovados; PostgreSQL tenant/subject RLS, validação PowerShell, auditoria de dependências, compilação Python e builds/smoke tests de containers aprovados.
- Proteções HTTP, request ID, rate limiting, limite de payload e CSP.
- Nenhuma credencial de conta deve ser persistida no repositório.

## Validação DEMO — estado verdadeiro

**Código/preparação: CONCLUÍDO.**

O preflight físico é somente leitura e confirma:
1. terminal MT5 inicializável;
2. conta realmente classificada como DEMO;
3. símbolo selecionável;
4. bid/ask disponíveis e válidos;
5. limites mínimo/step de volume.

A descrição histórica de um fluxo DEMO com `order_send()` e reconciliação pertence à validação física de 2026-10-01 e não descreve a capacidade habilitada nesta missão. No código atual, o adapter DEMO é somente leitura: `execute()` e `close_position()` recusam mutações, os entrypoints físicos antigos estão desativados e o teste de superfície proíbe `order_send()` no código de produção. O utilitário `order_check()` permanece apenas como validação não executora; nenhuma nova ordem ou fechamento está autorizado.

**Validação física da primeira ordem: CONCLUÍDA em 2026-10-01.**

Evidência externa obtida no terminal Windows + MT5 IC Markets DEMO conectado: `EURUSD`, volume `0.01`, `order_check` da abertura com `retcode=0`, `order_send` da abertura com `retcode=10009` e deal confirmado, posição identificada pelo ticket `1978110662`, `order_check` do fechamento com `retcode=0`, `order_send` do fechamento com `retcode=10009` e deal confirmado, e `REMAINING_CONTROLADOR_POSITIONS=0`. O validador encerrou com `VALIDATION=PASSED`, `DEMO_ONLY=True` e `REAL=False`. Esta evidência comprova o round-trip físico DEMO; não autoriza REAL. 

## REAL — estado verdadeiro

**EXECUÇÃO REAL: PERMANENTEMENTE DESABILITADA NESTA MISSÃO.**

A arquitetura possui contratos históricos da fronteira REAL, mas o código operacional atual mantém `REAL_MISSION_ENABLED = False`. O status informa `explicitly_enabled=false`, `real_execution_allowed=false`, `execution_allowed=false`, `execution_authorized=false` e `real=DESABILITADO`. Os métodos de preparação, confirmação, fechamento e reconciliação são bloqueados antes de tocar runtime/gateway. O serviço legado também bloqueia diretamente ciclo, fechamento e reconciliação MT5. Isso não equivale a uma operação REAL validada nem autoriza dinheiro real.

Não existe liberação REAL nesta missão. Qualquer eventual mudança futura exigiria nova decisão explícita do proprietário, revisão de segurança independente e validação completa de identidade, isolamento durável por tenant/usuário, transporte seguro, gestão de segredos e auditoria. Nenhuma variável de ambiente ou configuração operacional pode reativar REAL enquanto o hard gate permanecer no código.

Nenhuma interface, memória, replay, notícia, aprendizado ou análise pode habilitar REAL por conta própria.

## SaaS / produção

A primeira camada de hardening SaaS e os testes PostgreSQL tenant/subject RLS passaram no CI. Isso não é, por si só, um sistema SaaS multiusuário hospedado completo: OIDC de produção, membership, persistência remota durável, gestão de secrets, HTTPS, backup off-site e restore real continuam pendentes.

## Validação de dispositivo

A interface de software está implementada e coberta por testes de contrato. A abertura em navegador de um dispositivo real continua sendo validação de uso visual, não uma pendência de arquitetura.

## Regra de encerramento

Não criar novas etapas apenas para prolongar o projeto. Novas alterações devem ser motivadas por defeito concreto, necessidade funcional real, evidência externa de validação ou expansão funcional real.


## Reconciliation with the independent standalone application — 28 November 2026

This document also preserves historical operational work. Its statements about a 2026-10-01 IC Markets MT5 DEMO round-trip describe that specific terminal/account/environment and must not be read as proof that the new independent standalone application is currently connected to a broker or hosted market-data source. The standalone runtime deliberately does not instantiate the legacy MT5 operational runtime; provider sessions and market-data adapters are injected at its boundary and require fresh hosted/DEMO evidence.

P128–P149 were previously described as present in code. The retroactive audit has located P128, P138 and P139 artifacts, but the complete P128–P149 inventory, API exposure, runtime composition, tenant-scoped persistence and backup/restore acceptance are not yet verified. In particular, P138/P139 currently compose the legacy post-DEMO learning flow; the standalone application factory does not yet expose that operational handoff, and OperationLearningJournal is not a durable tenant-scoped store. The standalone LearningStateStore stores learning materials, observations, activities and attempts; it is not the same as reconciled operational-outcome memory.

The current standalone foundation keeps SIMULAÇÃO active and REAL/order/money-movement disabled. Historical P111–P119 and P120–P126 authorization/safety contracts are not current authorization to activate REAL. The current owner-facing release state is governed by PROJECT_MASTER_SPEC.md, docs/STANDALONE_COMPLETION_ROADMAP.md and docs/FOUNDATION_RETROACTIVE_AUDIT.md.
