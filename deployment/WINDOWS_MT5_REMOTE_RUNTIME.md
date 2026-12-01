# Windows MT5 remote runtime

Este é o desenho de uso diário do Controlador Trading: um único runtime Windows hospeda o Controlador e o terminal MT5 DEMO. Celular e notebook acessam o mesmo hostname HTTPS.

## Componentes
- Windows Server/VPS
- terminal MetaTrader 5 conectado à conta IC Markets DEMO
- Python + dependências do projeto
- pacote MetaTrader5 de requirements-mt5.txt
- Controlador Trading ouvindo somente em 127.0.0.1:8000
- Cloudflare Tunnel como transporte HTTPS sem porta inbound pública
- Cloudflare Access como identidade na frente do hostname

## Exclusividade do runtime e manutenção

O diretório `CONTROLADOR_RUNTIME_DIR` pertence a **um único processo Controlador por vez**. O bloqueio de processo é adquirido antes da recuperação e da abertura dos serviços SQLite e permanece ativo durante toda a vida do processo. Não configure múltiplos workers WSGI/Gunicorn nem réplicas simultâneas apontando para o mesmo diretório; workers adicionais devem falhar ao iniciar, em vez de compartilhar estado sem coordenação.

Se a recuperação encontrar diretório de transação sem diário válido, diário corrompido ou conteúdo alterado externamente, o runtime interrompe a inicialização e preserva os artefatos para inspeção manual; não ignore nem apague esses arquivos para forçar a inicialização. Novas transações usam um prefixo derivado do caminho canônico do runtime, evitando que um órfão novo de outro runtime no mesmo diretório pai bloqueie esta instância. Diários antigos continuam sendo examinados para compatibilidade; um diretório órfão antigo sem diário permanece bloqueante porque seu runtime de origem não pode ser identificado com segurança.\n\nA restauração de backup é uma operação de manutenção offline. `deployment/restore_runtime.ps1` agora usa o mesmo bloqueio de processo: se o Controlador estiver ativo, a restauração é recusada. Pare o runtime de forma controlada, execute a restauração e só então reinicie. Não apague manualmente arquivos de lock para contornar uma recusa. A criação de backup também adquire esse bloqueio: pare o runtime antes de executar `deployment/backup_runtime.ps1`, para que arquivos JSON e snapshots SQLite representem um estado consistente. Se o runtime estiver ativo, a operação falha sem produzir um novo pacote.

## Variáveis obrigatórias do runtime remoto

CONTROLADOR_BIND_HOST=127.0.0.1
PORT=8000
CONTROLADOR_EXECUTION_PROVIDER=ic_markets_mt5_demo
CONTROLADOR_REMOTE_ACCESS_REQUIRED=true
CONTROLADOR_LOCAL_MUTATIONS_ALLOWED=true
CONTROLADOR_LOCAL_MUTATION_HOSTS=localhost,127.0.0.1,[::1]
CONTROLADOR_TRUSTED_IDENTITY_HEADER=Cf-Access-Authenticated-User-Email
CONTROLADOR_RUNTIME_DIR=C:\\Controlador-trade\\.runtime
CONTROLADOR_SECURITY_AUDIT_DB=C:\\Controlador-trade\\.runtime\\security-audit.sqlite

CONTROLADOR_UPDATE_TOKEN continua sendo segredo de ambiente quando o endpoint interno de atualizações for usado.

## Ordem de inicialização
1. Windows inicia e entra na sessão dedicada do runtime.
2. O agendador inicia o MT5.
3. O launcher do Controlador faz preflight somente leitura e aguarda o MT5 DEMO por uma janela limitada.
4. O Controlador inicia localmente em 127.0.0.1:8000; se o MT5 ainda estiver indisponível, ele continua bloqueado para execução até o runtime ficar válido.
5. O Cloudflare Tunnel inicia como serviço.
6. Cloudflare Access autentica o usuário antes de encaminhar o tráfego.
7. O Controlador exige a identidade confiável para mutações remotas.
8. O mesmo hostname é usado no celular e notebook.

## Supervisão e recuperação contínua

Os launchers de MT5 e Controlador atuam como supervisores do processo, além do início no logon. Se um processo cair, o supervisor registra o evento, aplica um atraso de recuperação e tenta reiniciar dentro de um orçamento limitado de reinícios por hora. O limite evita loops agressivos em caso de falha persistente.

O Agendador de Tarefas também recebe uma política de reinício para falha da própria tarefa. Isso cria duas camadas complementares: recuperação do processo pelo supervisor e recuperação do host da tarefa pelo Windows.

A supervisão não autoriza execução. No supervisor do MT5, o health contínuo verifica conexão real do terminal e conta DEMO; disponibilidade de cotação/símbolo é tratada separadamente como condição de mercado/dados. Assim, fechamento de mercado ou ausência temporária de tick não deve ser confundido com terminal morto nem provocar reinício desnecessário do MT5. Antes de cada nova inicialização do Controlador, o preflight DEMO é repetido; se o MT5 não estiver seguro, o Controlador pode iniciar para manter a interface/observabilidade, mas a execução continua sujeita aos gates existentes e permanece bloqueada quando qualquer pré-requisito estiver inseguro.

O supervisor do Controlador separa dois tipos de verificação:
- `/api/health/live` é uma verificação leve de que o processo HTTP está respondendo. Ela não consulta corretora, banco, risco ou observabilidade e é usada para decidir se o processo precisa de reinício.
- `/api/health` continua sendo o diagnóstico detalhado de segurança e operação. Se esse diagnóstico ficar lento, indisponível ou apontar atenção, o supervisor marca `ATTENTION` e mantém a execução bloqueada; não mata um processo que ainda responde ao liveness só porque o diagnóstico detalhado demorou.

Somente a falha persistente do liveness pode acionar a recuperação do processo. A resposta de liveness nunca concede permissão de execução nem declara a conta DEMO saudável.

Antes de uma recuperação automática, os supervisores consultam a política comum `core/self_repair_policy.py` por meio de `deployment/authorize_self_repair.py`. O início do terminal configurado é limitado e não concede autorização para operar. Reinícios do Controlador/MT5 só são autorizados quando uma verificação independente confirma conta DEMO, posições/ordens consultáveis e vazias, orçamento de tentativas disponível, cooldown concluído e ausência de `.runtime/maintenance.lock`. Qualquer estado desconhecido bloqueia o reinício e registra `ATTENTION` para intervenção humana. A autorização não executa ordens nem altera permissões REAL.

O supervisor do MT5 não encerra automaticamente um terminal quando a conta não pode ser confirmada como DEMO, quando não é possível verificar posições/ordens, ou quando existem posições/ordens abertas. Nesses casos, registra a razão e exige supervisão humana. Uma parada controlada explicitamente solicitada é tratada separadamente, mas ainda exige confirmação de conta DEMO.

Cada supervisor grava um estado pequeno e não secreto em `CONTROLADOR_RUNTIME_DIR`:
- `controlador-supervisor-status.json`
- `mt5-supervisor-status.json`

Esses estados são somente telemetria. Falhas ou recuperação em andamento são incorporadas à observabilidade operacional e ao centro de notificações; nunca concedem autoridade de execução.

Para manutenção controlada, o runtime usa marcadores locais de parada do supervisor. A remoção/uso desses marcadores pertence ao mecanismo de gerenciamento do runtime e não exige que o usuário execute comandos diariamente.

## Inicialização automática no Windows
O instalador exige uma execução única como Administrador e oferece dois modos:

- `Interactive` (padrão): inicia no logon do usuário dedicado. É apropriado para validação inicial, mas **não é uma garantia de 24/7 após logoff/reboot sem logon**.
- `AtStartupS4U`: inicia no boot sem depender de uma sessão interativa. É o modo destinado ao host 24/7; antes de produção, o MT5 precisa ser validado nesse tipo de sessão, porque o repositório não pode assumir que o terminal do broker funcionará sem desktop interativo.

Exemplo do modo 24/7: `-AutostartMode AtStartupS4U`. A configuração é feita uma vez; durante o uso diário não há necessidade de executar Git ou Python manualmente.

O instalador não grava senha, token ou segredo. O Controlador continua fazendo preflight DEMO e não transforma uma falha do MT5 em autorização: sem DEMO válido, a execução permanece bloqueada.

## Proteção Cloudflare Access
A rota publicada deve estar protegida por uma aplicação Cloudflare Access e o Tunnel deve exigir a validação do Access antes de encaminhar o tráfego ao origin. Para túnel gerenciado localmente, isso corresponde a `originRequest.access.required: true` com o `teamName` e o `audTag` da aplicação; em túnel gerenciado remotamente, configure a mesma exigência nas opções da rota. Assim, o header de identidade usado pelo Controlador chega somente depois da autenticação/validação na borda.

O origin continua em `http://127.0.0.1:8000`; não é necessário expor a porta 8000 na Internet. O uso direto no notebook é permitido para mutações somente quando a origem é loopback e o Host é um dos Hosts locais configurados; acessos pelo hostname público continuam exigindo a identidade confiável do Cloudflare Access.

## Regras de segurança
- REAL não é habilitado por padrão; quando necessário, usa o fluxo REAL controlado e separado, com autorização, auditoria, admission, safety gate e confirmação humana.
- O Controlador não deve escutar em endereço público.
- Não colocar senha da corretora, token Cloudflare ou segredo de atualização no Git.
- Não confiar em REMOTE_ADDR para autenticação quando houver proxy local.
- Access deve estar configurado antes da rota pública do Tunnel.
- O origin deve continuar inacessível diretamente pela Internet.
- A validação física DEMO deve ser repetida no Windows remoto antes de liberar o uso diário.

## Critério de pronto
- /api/health responder pelo hostname HTTPS.
- /api/status e `/api/runtime/real/status` devem refletir o estado real do runtime; ausência de pré-requisitos mantém REAL bloqueado.
- login/identidade do Access validado.
- GET funcionar no celular e notebook.
- uma preferência alterada em um dispositivo aparecer no outro.
- o estado sobreviver a reinício.
- MT5 DEMO conectado no mesmo Windows.
- um ciclo DEMO controlado executado e reconciliado.
- não restar posição Controlador após a validação.
- falha de MT5/auth bloquear execução.
- nenhum comando de Git/Python ser necessário durante o uso diário.

## Importante
A configuração de Cloudflare exige conta/domínio e um servidor Windows real. Essas partes externas não podem ser declaradas como concluídas pelo repositório sozinho.

A opção `AtStartupS4U` remove a dependência do logon interativo do usuário para iniciar os supervisores, mas isso não prova sozinho que o MT5 estará operacional em todos os hosts. A prova final de implantação exige reboot/logoff controlado no host escolhido, confirmação de que o MT5 realmente inicializou, preflight DEMO válido, `/api/health` 2xx e recuperação após uma falha simulada.
## REAL — ativação explícita e controlada

A ponte REAL usa o mesmo terminal MT5 Windows, mas não transforma o runtime em REAL apenas por selecionar um provider. O envio REAL exige, simultaneamente:

- CONTROLADOR_EXECUTION_PROVIDER=ic_markets_mt5_real apenas no ambiente de produção;
- CONTROLADOR_REAL_AUTHORIZATION_ID e CONTROLADOR_REAL_AUDIT_ID definidos;
- CONTROLADOR_REAL_ADMISSION_ID definido;
- CONTROLADOR_REAL_EXPLICITLY_ENABLED=true;
- CONTROLADOR_REAL_EXECUTION_ALLOWED=true;
- CONTROLADOR_REAL_AUDIT_VERIFIED=true;
- CONTROLADOR_REAL_RISK_APPROVED=true;
- terminal MT5 classificado pelo próprio MetaTrader5 como conta REAL;
- mercado saudável, recovery seguro, kill switch liberado e adapter disponível;
- confirmação humana única, curta e vinculada exatamente ao request.

Essas variáveis são configuração de ambiente/segredo operacional e não devem ser gravadas no GitHub. Ausência de qualquer pré-requisito mantém o REAL bloqueado. A preparação (/api/runtime/real/prepare) não envia ordem; somente /api/runtime/real/confirm, após a confirmação humana válida, pode alcançar o RealExecutionGateway. Um resultado externo incerto não é reenviado automaticamente: exige reconciliação explícita.

## Continuidade e migração do runtime

O diretório `CONTROLADOR_RUNTIME_DIR` é o estado portátil do ecossistema. A partir desta versão, a memória de decisões usa por padrão `decision-memory.sqlite` dentro desse diretório, portanto não depende de configuração manual de um caminho externo.

Os artefatos de estado portáveis são:
- `operation-memory.json`
- `operational-safety.json`
- `execution-ledger.json`
- `execution-lifecycle.json`
- `automation-lifecycle.json`
- `runtime-checkpoint.json`
- `ecosystem-state.sqlite`
- `decision-memory.sqlite`
- `security-audit.sqlite`

`deployment/backup_runtime.ps1` cria um pacote verificado desses artefatos. O backup inclui também o lifecycle persistente da automação; usa a API de backup do SQLite para os bancos e registra SHA-256 no manifesto; segredos, tokens, senhas e configuração específica da máquina ficam fora do pacote. A restauração usa `deployment/restore_runtime.ps1`, valida o manifesto e não sobrescreve estado existente por padrão.

Assim, a troca de Windows/VPS preserva o estado do ecossistema sem transportar a identidade da máquina. O novo host deve fornecer novamente sua configuração local, MT5, Cloudflare/Access e segredos pelo mecanismo de implantação apropriado.

A escolha DEMO/REAL continua sendo uma decisão operacional separada da portabilidade. O painel pode apresentar o fluxo REAL controlado, mas a seleção ou preparação nunca substitui as barreiras de autorização, segurança, risco, recovery e confirmação humana.


## Ensaio isolado de backup e restauração no host

Antes do ensaio, confirme que o serviço/supervisor do Controlador foi parado de forma controlada e mantenha-o parado durante toda a validação. Não encerre o MT5 nem altere sua conta para este ensaio de portabilidade. Não execute o backup enquanto o Controlador estiver ativo: o bloqueio de processo deve recusar a operação.

A partir da raiz do repositório, em PowerShell, execute o validador com dois diretórios separados: o runtime original e uma pasta de saída fora dele. Exemplo:

```powershell
python -m deployment.validate_runtime_backup `
  --runtime-dir "C:\Controlador-trade\.runtime" `
  --output-dir "C:\Controlador-validation"
```

O validador:
- cria um ZIP de backup e verifica o manifesto, a lista de arquivos, tamanhos e SHA-256;
- restaura somente em um diretório temporário isolado, nunca no runtime original;
- compara cada arquivo restaurado com o manifesto e executa `PRAGMA integrity_check` nos SQLite;
- verifica se os arquivos portáveis do runtime original mantiveram os mesmos hashes;
- salva um relatório JSON e mantém o ZIP de backup na pasta de saída.

O resultado `PASS` comprova somente o backup e a restauração isolada. O relatório marca explicitamente `application_startup: NOT_TESTED` e `host_service_restart: NOT_TESTED`: ainda é necessário reiniciar o serviço real, validar os endpoints de saúde, confirmar os bloqueios de execução e registrar logs do host. Não use a pasta restaurada isolada como runtime de produção. Não copie os arquivos de volta para o runtime original como parte deste ensaio.


## Validação pós-inicialização segura (somente leitura)

Depois do ensaio de backup/restauração isolada, a validação do processo real deve ser feita no runtime original, sem copiar arquivos restaurados para ele e sem habilitar REAL.

Com o Controlador iniciado pelo supervisor, execute na raiz do repositório:

```powershell
python -m deployment.validate_runtime_startup `
  --base-url "http://127.0.0.1:8000" `
  --runtime-dir ".runtime" `
  --report ".runtime\post-startup-validation.json"
```

O validador consulta exclusivamente GET em:
- `/api/health/live`
- `/api/health`
- `/api/status`
- `/api/runtime/real/status`

Ele exige SIMULAÇÃO, `execution_allowed=false`, REAL desabilitado, bloqueio confirmado tanto pela observabilidade operacional quanto pelo controlador REAL independente, supervisor em `HEALTHY` e ausência do marcador `maintenance.lock`. Não chama rotas POST, não prepara confirmação e não envia ordens. Um resultado `PASS` comprova somente o contrato de segurança e a resposta HTTP observados naquele instante; não comprova a conta MT5 DEMO, Cloudflare Access, notificações, ciclo de mercado ou estabilidade após reboot. `mt5_demo=NOT_CONNECTED` deve ser tratado como pendência de conectividade, não como prova de que o MT5 está saudável.

## Sequência operacional do ensaio no Windows

A sequência abaixo é para uma janela de manutenção autorizada. Use o diretório real configurado em `CONTROLADOR_RUNTIME_DIR`; confirme os nomes das tarefas no Agendador antes de executar qualquer ação. Não pare o MT5 para o ensaio de portabilidade.

1. Registre o horário, a versão/commit implantado, o caminho do runtime e o estado atual do serviço.
2. Crie o marcador `.runtime\maintenance.lock` para bloquear autorreparo durante a manutenção.
3. Crie `.runtime\controlador.supervisor.stop` e aguarde `controlador-supervisor-status.json` registrar `STOPPED`. O supervisor encerra o app de forma controlada e remove o marcador de parada.
4. Confirme que a tarefa `ControladorTrading-Controlador` não está em execução e que não existe processo `app.py` usando aquele runtime. Se houver divergência, interrompa a validação; não mate processos nem apague locks para forçar continuidade.
5. Com o runtime parado, execute `deployment.validate_runtime_backup` conforme a seção anterior. Preserve ZIP e relatório fora do runtime original.
6. Revise o relatório: `result=PASS`, `manifest_verified=true`, `source_unchanged=true`, `isolated_restore_verified=true`; todos os SQLite incluídos devem apresentar `integrity_check=ok`.
7. Remova o marcador de manutenção somente depois de registrar o resultado do backup. Inicie a tarefa `ControladorTrading-Controlador` pelo Agendador e aguarde o supervisor declarar `HEALTHY` ou `ATTENTION`.
8. Execute `deployment.validate_runtime_startup` e guarde o relatório. Se qualquer verificação de bloqueio falhar, interrompa a validação e mantenha o runtime fora de uso; não tente corrigir habilitando REAL.
9. Registre logs `controlador-startup.log`, `controlador-app.stdout.log`, `controlador-app.stderr.log`, `controlador-supervisor-status.json` e o status do Agendador. Remova/mascare tokens, e-mails, IDs pessoais e outros segredos antes de compartilhar os registros.
10. Só depois de revisar os resultados, planeje um teste separado de reinicialização do host e conectividade DEMO. Esse teste exige janela própria, supervisão humana e critérios de parada.

Se o supervisor ficar em `ATTENTION`, se o relatório falhar, se os logs indicarem recuperação pendente ou se a conta/estado do terminal for desconhecido, a validação não está concluída. Não migre SQLite para PostgreSQL e não altere o modo de execução. O marcador de manutenção deve permanecer ativo até que a causa seja entendida e o responsável decida como retomar o serviço.


## Validação integrada de manutenção no host Windows

Para executar a sequência completa em uma janela de manutenção autorizada, use o orquestrador `deployment/validate_windows_runtime_maintenance.ps1`. Ele exige confirmação explícita, exige que a tarefa agendada já esteja `Running` e que o supervisor esteja `HEALTHY`, registra commit/estado inicial, cria `maintenance.lock`, solicita parada graciosa pelo marcador `controlador.supervisor.stop`, aguarda `STOPPED` e a finalização da tarefa sem encerrar processos à força.

Somente depois da parada confirmada, executa `deployment.validate_runtime_backup`, que cria o ZIP, confere o manifesto e os hashes, restaura em diretório temporário isolado e executa `PRAGMA integrity_check` nos SQLite. O runtime original não é sobrescrito. Se essa validação passar, o orquestrador remove o marcador de manutenção, reinicia a tarefa original, aguarda o supervisor voltar a `HEALTHY` e executa a validação HTTP somente leitura. O relatório final e os relatórios auxiliares ficam fora do runtime, em `runtime-evidence`.

Exemplo (PowerShell como a mesma conta que administra a tarefa; não é necessário fornecer senhas ao script):

```powershell
Set-Location C:\\Controlador-trade
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\\deployment\\validate_windows_runtime_maintenance.ps1 `
  -ProjectRoot 'C:\\Controlador-trade' `
  -PythonExe 'C:\\Controlador-trade\\.venv\\Scripts\\python.exe' `
  -RuntimeDir 'C:\\Controlador-trade\\.runtime' `
  -EvidenceDir 'C:\\Controlador-trade\\runtime-evidence' `
  -TaskPrefix 'ControladorTrading' `
  -ConfirmHostMaintenance
```

**Comportamento de segurança:** se a parada não for confirmada, o script não cria backup nem mata processos. Se backup/restauração isolada falhar, não reinicia automaticamente o serviço. Se a inicialização ou a validação de segurança falhar depois da tentativa de reinício, recria o bloqueio de manutenção e solicita parada graciosa; o relatório registra a falha para investigação. Não apague locks ou marcadores manualmente para forçar o serviço.

O relatório `controlador-host-validation-*.json` é a evidência agregada. Guarde junto dele o relatório `runtime-validation-report-*.json`, o ZIP de backup e `post-startup-validation-*.json`. Um resultado PASS comprova apenas a execução observada nessa janela e nesse host; não comprova reboot, perda de energia, falha física de disco, autenticação Cloudflare Access, conectividade DEMO contínua ou funcionamento de notificações.
