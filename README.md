# Controlador Trading

> **Nota sobre a arquitetura atual (28/11/2026):** este README preserva instruções do runtime/integração operacional histórica. A entrega em desenvolvimento é o aplicativo analista independente iniciado por `standalone_app.py`, sem dependência de EA e com a interface Lovable preservada. `app.py` e os fluxos MT5 anteriores não comprovam conexão do novo aplicativo standalone. Nesta fundação, SIMULAÇÃO é o modo ativo e REAL, envio de ordens e movimentação financeira permanecem desabilitados. Consulte `docs/STANDALONE_COMPLETION_ROADMAP.md` e `docs/FOUNDATION_RETROACTIVE_AUDIT.md` para o estado atual e as evidências pendentes.

Sistema de análise, decisão, risco, execução e auditoria.

## Arquitetura

O núcleo de decisão é independente de corretora/plataforma.

Fluxo:

dados → análise → score/filtros → COMPRA/VENDA/AGUARDAR → risco → execução → auditoria

## Ambientes

- DEMO: ambiente de desenvolvimento e validação
- REAL: camada controlada e separada, bloqueada até validação operacional e reconciliação suficientes

## Estrutura

- `core/` — cérebro do sistema
- `data/` — entrada e normalização de dados
- `execution/` — contratos, gateway e adaptadores de execução
- `audit/` — registros e auditoria
- `config/` — configurações
- `analysis/` — análise e validação
- `integration/` — orquestração do ecossistema
- `web/` — interface responsiva para celular e notebook

## Segurança de execução

O gateway mantém kill switch, idempotência, estados explícitos de execução e tratamento fail-closed para situações ambíguas.

Nenhuma senha, token, refresh token ou client secret de corretora deve ser persistido no repositório.

O boundary HTTP possui rate limiting, limite de payload, request IDs, security headers, CSP e auditoria de eventos sem armazenamento do IP bruto ou do corpo da requisição. A trilha pode permanecer em memória ou, quando `CONTROLADOR_SECURITY_AUDIT_DB` é configurado, usar SQLite com retenção limitada para sobreviver a reinícios de uma instância. Falhas de persistência não derrubam o aplicativo. Armazenamento centralizado para múltiplas instâncias continua sendo responsabilidade da infraestrutura de produção.

## Memória de decisões

A memória de decisões usa por padrão `decision-memory.sqlite` dentro de `CONTROLADOR_RUNTIME_DIR`, sobrevivendo a reinícios. `CONTROLADOR_DECISION_DB` continua disponível para uma instalação que precise escolher explicitamente outro caminho. As decisões e suas atualizações de resultado são restauradas na inicialização e falhas de armazenamento são tratadas de forma fail-soft. A persistência não autoriza execução REAL e não substitui o futuro isolamento de dados por usuário/tenant.

## Integração DEMO

A primeira integração operacional escolhida é **IC Markets MT5 DEMO**. O adapter, o preflight somente leitura, os testes de segurança, o runbook e o fluxo controlado de primeira ordem já estão no projeto.

A validação operacional DEMO já foi concluída: uma ordem controlada de EURUSD 0,01 lote em COMPRA foi confirmada no IC Markets MT5 DEMO e posteriormente fechada pelo fluxo controlado. O identificador externo e o fechamento foram tratados pela camada de execução.

A integração cTrader DEMO permanece isolada como futura alternativa e não bloqueia o caminho MT5.

## Interface completa do ecossistema

A interface web responsiva integra os módulos:

- Painel operacional e decisão COMPRA/VENDA/AGUARDAR;
- Operação e estado fail-closed;
- Análise com score, ativo, timeframe, confirmação de candle e filtros;
- leitura técnica com os conceitos de tendência, estrutura, suporte/resistência, topos/fundos, volume, rompimento, pullback, pavio/rejeição, retirada de pavio, vela comando/força, GAB, DDT, pressão alta/baixa e taxa dívida;
- Laboratório & Replay;
- área de treinamento visual e análise de material fornecido;
- Memória, estatísticas e feedback WIN/LOSS/DRAW/OPEN/VOID;
- Risk Gate e proteções;
- Notícias & Contexto com boundary seguro e sem notícias inventadas;
- Configurações persistidas no runtime compartilhado;
- Conexões, auditoria e segurança;
- navegação mobile-first para celular e notebook.

A interface mantém DEMO como ciclo operacional padrão e expõe a superfície REAL controlada, com estado, preparação e confirmação humana. A preparação/seleção nunca substitui as barreiras do backend nem autoriza REAL por si só. As preferências operacionais são persistidas no estado compartilhado do runtime.

O manifest web é servido pelo próprio aplicativo e os endpoints possuem contratos automatizados.

## Relay MT5 independente (somente leitura)

O relay MT5 do aplicativo independente é configurado por operador e permanece restrito a uma origem por instância. O agente local atual usa IC Markets MT5 DEMO; não representa suporte genérico a todas as corretoras nem multi-conta simultânea. Consulte [o runbook de provisionamento](docs/MT5_RELAY_SETUP.md) para variáveis, segurança TLS, execução do agente e limites operacionais.

## Validação

Para validar o aplicativo independente entregue, execute `python standalone_app.py` em um ambiente Python compatível. O padrão é loopback em `127.0.0.1:8765`; defina `CONTROLADOR_SINGLE_USER_IDENTITY` e um `CONTROLADOR_RUNTIME_DIR` isolado antes da inicialização. Sem provider explicitamente configurado, Análise permanece `NOT_CONFIGURED` — nenhum dado de mercado fictício é criado.

`app.py` é o runtime operacional legado e usa a porta `8000` com o painel/EA MQL5 antigo; ele não valida o novo backend standalone nem a integração com as seis áreas. O container standalone usa `8765`. São serviços distintos e não devem ser unificados por uma porta arbitrária.

A suíte de testes cobre contratos e comportamento local; a verificação visual em dispositivos reais, feeds de corretora, notificações externas e integração tela a tela no ambiente Lovable exigem aceite separado.

## Estado do projeto

O software necessário para o núcleo, as fronteiras de execução DEMO, a integração IC Markets MT5 DEMO e a interface atual do ecossistema está implementado e coberto pela suíte de testes/CI. REAL permanece separado e condicionado às barreiras explícitas de produção e à confirmação humana.

Novos trabalhos devem ser motivados por uma necessidade concreta, defeito encontrado na validação ou expansão funcional real; não devem criar P-steps artificiais apenas para prolongar o projeto.


## Bootstrap confiável do runtime independente

O container independente inicia por `standalone_app.py`. Para ativar integrações externas, o operador pode fornecer um módulo Python confiável dentro da imagem/ambiente e configurar:

```text
CONTROLADOR_STANDALONE_RUNTIME_FACTORY=meu_pacote.runtime_host:build_runtime
```

A função configurada deve receber zero argumentos e retornar uma instância ativa de `integration.standalone_runtime.StandaloneRuntime`. Nela, o host injeta os componentes provisionados fora do repositório, como cipher/KMS, cliente OAuth e transporte cTrader, resolvedor de segredos e factories de provedores, sinks de notificação e adaptadores confiáveis de calendário/notícias.

Regras de segurança:
- O nome do módulo é configuração privilegiada do operador; nunca pode vir de query, header ou corpo de requisição.
- O módulo e suas dependências precisam estar instalados na imagem/ambiente de execução.
- O bootstrap não deve gravar segredos no repositório, na imagem ou em logs; use o cofre/KMS do ambiente.
- Se o módulo não puder ser importado, a função não existir, falhar ou retornar objeto diferente de um `StandaloneRuntime` ativo, o processo aborta a inicialização. Não há fallback silencioso para um runtime parcialmente configurado.
- Sem essa variável, o container mantém o caminho padrão local e fail-closed; endpoints que dependem de integrações externas permanecem explicitamente não configurados.

O bootstrap é um mecanismo de injeção, não uma integração pronta: cada adapter, credencial, política de fontes, worker e entrega externa ainda precisa de configuração e validação real.
