# IC Markets — MT5 DEMO (somente leitura)

## Estado de segurança atual

A integração MT5 está temporariamente limitada a consultas. Nenhum caminho do Controlador pode abrir, fechar, alterar ou enviar ordens nesta fase.

- ICMarketsMT5DemoAdapter.execute() sempre bloqueia.
- ICMarketsMT5DemoAdapter.close_position() sempre bloqueia.
- ICMarketsMT5RealAdapter.execute() sempre bloqueia.
- O executor da ponte MT5 remota sempre bloqueia despacho.
- Os antigos scripts de validação física e fechamento permanecem no repositório apenas como entrypoints desativados.
- REAL permanece desabilitado.
- A leitura DEMO de conta, estado operacional, posições, histórico, reconciliação e cotações permanece disponível.

## Arquitetura de leitura

O terminal MT5 é uma fonte de dados. O pacote Python MetaTrader5 é usado para consultar conta, posições, histórico, símbolos, cotações e candles concluídos. Nenhuma consulta de leitura deve chamar order_send().

## Validação

Os testes automatizados verificam:
- bloqueio de execute() e close_position() antes de inicializar o MT5;
- bloqueio explícito do adapter REAL;
- bloqueio do despacho remoto sem contactar o terminal remoto;
- ausência de chamadas mt5.order_send() em código Python de produção;
- continuidade das rotinas de leitura.

A suíte automatizada não substitui a validação local do Windows/MT5. Uma conexão física só pode ser declarada depois de executar probes read-only no computador que hospeda o terminal.

## Reativação futura

Qualquer futura mudança que volte a permitir ordens DEMO exige uma nova decisão explícita, revisão de segurança, autorização separada, testes de isolamento e atualização desta documentação. Não remover os bloqueios por conveniência operacional.
