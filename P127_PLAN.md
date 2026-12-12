# P127 — Integração IC Markets MT5

## Estado atual

A integração foi colocada deliberadamente em modo somente leitura durante a fase de segurança operacional.

- O adapter DEMO lê conta, estado operacional, posições, histórico e reconciliação.
- O adapter DEMO bloqueia sempre execute() e close_position().
- O adapter REAL bloqueia sempre execute().
- O executor da ponte remota bloqueia despacho.
- Scripts antigos de abertura/fechamento foram desativados.
- A camada de dados de mercado continua separada e read-only.

## Escopo desta fase

- confirmar terminal e conta DEMO;
- preservar leitura de conta, posições, histórico, símbolos, cotações e candles;
- garantir que nenhuma fonte Python de produção chama mt5.order_send();
- testar bloqueio antes de inicialização/contato com broker;
- preservar REAL desabilitado;
- validar no Windows local sem tocar em posições existentes.

## Fora do escopo

- qualquer abertura, fechamento ou modificação de posição;
- execução REAL;
- migração de conta, credenciais ou ambiente;
- deploy, merge ou mudança na interface Lovable.

## Critério para encerrar a fase

A fase só estará concluída quando CI e testes automatizados passarem e a validação read-only no Windows conectado ao MT5 DEMO comprovar os gates de segurança e a preservação das posições existentes.
