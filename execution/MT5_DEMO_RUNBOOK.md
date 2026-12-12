# Runbook — MT5 DEMO somente leitura

Este runbook descreve exclusivamente a validação de leitura. Nesta fase, o Controlador não envia ordens, não fecha posições e não altera operações existentes.

## Pré-requisitos

1. Windows com MetaTrader 5 instalado.
2. Conta IC Markets DEMO conectada.
3. Pacote Python MetaTrader5 instalado no ambiente do projeto.
4. Caminho do terminal configurado quando houver mais de uma instalação.
5. Nenhuma senha, token ou credencial gravada no código, GitHub ou logs.

## Probes permitidos

As verificações devem limitar-se a:
1. confirmar que o terminal está conectado;
2. confirmar que a conta está classificada como DEMO;
3. ler saldo/equity sem expor credenciais;
4. ler posições existentes sem filtrar ou modificar posições externas;
5. ler histórico de negócios e ordens;
6. ler símbolo, metadados, bid/ask e candles concluídos;
7. confirmar que o estado de execução permanece bloqueado.

Os probes não podem chamar order_send(), fechar posições, executar ciclos de negociação ou iniciar um teste físico de abertura/fechamento.

## Entry points antigos

Os seguintes entrypoints foram mantidos por compatibilidade, mas estão desativados:
- execution/mt5_demo_physical_validation.py
- execution/mt5_demo_close_first_position.py
- execution/mt5_demo_close.py

Eles devem retornar bloqueio sem inicializar o terminal MT5.

## Critério de conclusão

A validação de leitura só é considerada concluída quando os probes executarem no Windows real e demonstrarem:
- terminal conectado;
- conta DEMO confirmada;
- leitura de conta, posições, histórico e cotações bem-sucedida;
- nenhum processo de mutação acionado;
- execution_allowed=false;
- REAL desabilitado;
- posições externas magic=0 preservadas.

Testes unitários e CI validam contratos de software, mas não substituem a evidência do terminal MT5 local.

## Parar imediatamente se

- conta não for confirmada como DEMO;
- terminal conectado não corresponder ao caminho configurado;
- leitura retornar dados inconsistentes;
- health indicar execução autorizada;
- qualquer rota tentar iniciar um ciclo financeiro;
- qualquer processo externo ou posição existente precisar ser encerrado para o teste.

Nenhum comando deste runbook autoriza envio, alteração ou fechamento de ordens.
