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

A barreira foi ampliada em `integration/multitenant_storage_gate.py` e é chamada por `StandaloneRuntime.from_environment()` antes do retorno do runtime. Ela exige os 21 adapters classificados e valida os provedores de conexão subjacentes, não apenas os atributos declarados pelo adapter. Exige PostgreSQL compartilhado, atestado válido de durabilidade/backup-restauração, membership confiável após verificação do esquema e ausência de caminhos SQLite inclusive atrás de wrappers. O calendário precisa atestar separadamente leitura e ingestão. A flag é distinta de `CONTROLADOR_REMOTE_ACCESS_REQUIRED`; SIMULAÇÃO local permanece fora da barreira.

O monitor PostgreSQL só é considerado pronto para produção quando os dois logins independentes — claim worker e worker-data — passam pelas verificações de privilégios restritos e apontam para o mesmo host/banco PostgreSQL atestado. Sem os dois DSNs e sem essa verificação, `ready_for_production` permanece falso e a barreira bloqueia o acesso remoto.

Os adaptadores PostgreSQL existentes para OAuth, tokens MT5, TradingView, evidência de sinais, notificações, Assistente, calendário, notícias, ciclos e Reserva Fiscal são reaproveitados; não há reconstrução de módulos. As identidades de migração, aplicação, membership, ingestão e workers continuam separadas.

**Limite desta entrega:** a barreira comprova configuração e verificações de catálogo/roles, mas não comprova que o host implantou e supervisiona processos externos de notificação, nem substitui o atestado assinado real de backup/restauração isolada.


### Atestação criptográfica de backup e restauração

A barreira agora chama `security.backup_restore_attestation.verify_backup_restore_attestation()` para **cada provedor de conexão** antes de aceitar durabilidade. Não basta declarar `backup_restore_verified=True`: o provedor precisa fornecer `backup_restore_attestation` (envelope assinado) e `backup_restore_public_keys` (chaves públicas confiáveis configuradas fora do próprio envelope), além de `production_durable=True`.

O envelope contém um payload JSON canônico e assinatura Ed25519 destacada. O verificador exige exatamente os campos documentados no módulo, incluindo IDs distintos do banco de origem e do destino isolado, identificador/versão do backup, SHA-256 do artefato e da evidência, versão do schema, sucesso explícito do restore, horários com timezone, validade curta e `signer_key_id` reconhecido. Alteração de qualquer claim invalida a assinatura; campos ausentes ou extras, assinatura inválida, chave desconhecida, prova expirada/antiga ou destino igual à origem bloqueiam a inicialização remota.

**Limite importante:** esta entrega implementa e conecta a verificação criptográfica ao gate, mas agora inclui `sign_backup_restore_attestation()` como primitiva de assinatura para o pipeline externo, com chave privada injetada e verificação imediata pelo mesmo verificador de runtime. Também foi criado `create_backup_restore_attestation_from_durability_manifest()`: ele só emite a prova runtime depois que o manifesto PostgreSQL já existente passa pela verificação Ed25519 de `pg_dump`, `pg_restore`, integridade, objeto S3 versionado, retenção imutável, KMS e restore isolado; confere novamente o hash do manifesto antes de assinar. Isso liga a geração ao formato de evidência existente, mas não executa backup/restore nem cria esse manifesto. Ainda falta o orquestrador operacional que execute `pg_dump`, upload versionado, KMS/Object Lock e `pg_restore` em host isolado e grave o manifesto apenas após sucesso. A leitura do envelope e da chave pública foi conectada à configuração de implantação por `CONTROLADOR_POSTGRES_BACKUP_RESTORE_ATTESTATION_FILE`, `CONTROLADOR_POSTGRES_BACKUP_RESTORE_PUBLIC_KEY_ID` e `CONTROLADOR_POSTGRES_BACKUP_RESTORE_PUBLIC_KEY_B64`; isso configura uma chave pública por ambiente, mas ainda não integra um secret manager/KMS nem prova que a chave veio de uma origem operacional confiável. Portanto, os provedores atualmente não apresentam prova operacional real e o modo remoto continua bloqueado. As chaves e provas usadas nos testes são efêmeras e exclusivamente de teste. Também é necessário manter um registro persistente de IDs de atestados consumidos para impedir replay entre reinicializações; a validação temporal/assinatura isolada não substitui esse controle. A barreira agora exige também `consume_backup_restore_attestation(verified)`, que deve retornar `True` somente após consumo atômico em armazenamento compartilhado e durável; provedores sem essa operação falham fechados. Os testes unitários usam consumidor efêmero apenas para validar o contrato; um teste live PostgreSQL adicional agora verifica que duas instâncias/conexões independentes não reutilizam o mesmo ID, mas o resultado da nova execução CI/PostgreSQL ainda precisa ser aprovado. A implementação PostgreSQL persistente agora usa a tabela de infraestrutura `controlador_backup_restore_attestation_uses` (migração 25), chave primária no `attestation_id` e `INSERT ... ON CONFLICT DO NOTHING` com leitura de `rowcount`, com apenas INSERT concedido aos papéis `controlador_app` e `controlador_calendar_ingester`. O consumidor recusa qualquer reutilização do ID, inclusive com hash diferente; a validação do esquema confere que o app não recebeu SELECT/UPDATE/DELETE. O gate consome uma única vez por banco PostgreSQL durante cada inicialização, mesmo quando aparecem wrappers ou logins separados para o mesmo host/banco (por exemplo, calendário leitura e ingestão). Provedores do mesmo banco precisam apresentar exatamente o mesmo hash de prova; provas divergentes bloqueiam a inicialização. Os testes live PostgreSQL cobrem conexões independentes. No head `dd50d2b`, os workflows PostgreSQL e CI passaram; os ajustes subsequentes de assinatura e deduplicação por host/banco aguardam nova execução CI. O modo remoto continua bloqueado enquanto não houver prova operacional real.

## Bloqueios conhecidos que impedem declarar a fundação concluída

- Durabilidade: o `EnvironmentPostgresConnectionFactory` continua bloqueando o modo remoto sem manifesto assinado e válido que comprove backup/restauração isolada.
- Workers: PostgreSQL 16 verifica os logins restritos de claim e worker-data; a implantação real do serviço externo de notificações, owner registry, membership validator e secret manager ainda não foi demonstrada.
- TLS: foi acrescentado teste de handshake HTTPS local com CA de teste confiável e rejeição de CA não confiável. Falta executar o handshake contra o endpoint real do provedor.
- Dispositivo: o ACK confirma processamento pelo Service Worker e persistência do recibo; não comprova exibição pelo sistema operacional nem leitura humana.
- Concorrência: foi acrescentado teste PostgreSQL com processos independentes que abrem conexões próprias e disputam a outbox; falta comprovar a implantação supervisionada e a recuperação após encerramento abrupto em ambiente operacional.
- Sete áreas: a matriz integrada end-to-end em SIMULAÇÃO ainda não foi executada.

## Próximas verificações

1. Fechar a CI e os workflows PostgreSQL 16 das revisões atuais das PRs #621 e #623.
2. Obter o atestado assinado de backup/restauração isolada; sem isso, manter acesso remoto bloqueado.
3. Conectar owner registry, membership validator, signer e secret manager reais ao host externo dos workers, sem credenciais fictícias.
4. Executar handshake TLS no endpoint real do provedor e teste de ACK em dispositivo/navegador real.
5. Validar recuperação de lease após encerramento abrupto de processo em ambiente isolado.
6. Executar a matriz das sete áreas em SIMULAÇÃO e registrar evidência por fluxo.

**Este documento registra o que foi observado no código. Não afirma que os requisitos remotos estejam atendidos e não autoriza REAL, ordens, movimentações financeiras, migrações de produção ou criação de infraestrutura.**


### Orquestrador de backup/restauração — camada de coordenação

O módulo `security/postgres_backup_restore_orchestrator.py` adiciona uma sequência fail-closed que reutiliza o verificador `verify_postgres_durability_attestation()` já existente. Ele coordena quatro adaptadores injetados: dump PostgreSQL, armazenamento imutável, restauração isolada e assinatura Ed25519 externa. O módulo não contém credenciais, não provisiona AWS e não substitui os adaptadores operacionais.

A sequência é:
1. Executar o adaptador de dump e calcular localmente tamanho e SHA-256 do arquivo produzido.
2. Enviar o artefato ao adaptador de armazenamento e exigir leitura posterior da versão exata S3, checksum coincidente, chave KMS esperada, Object Lock COMPLIANCE e retenção verificada.
3. Restaurar essa versão exata em host e banco distintos e exigir evidência de `pg_restore`, integridade, isolamento e versão do schema.
4. Construir o manifesto somente depois da restauração, assinar seu JSON canônico com signer externo, validar a assinatura com a chave pública confiável e gravar o arquivo atomicamente com permissão restrita.
5. Reexecutar o verificador de durabilidade já usado pelo runtime antes de retornar sucesso.

Os testes unitários adicionados usam adaptadores falsos e chaves efêmeras para validar o contrato, a ordem temporal, o modo COMPLIANCE, a separação do host e a rejeição de evidência inválida. **Eles não são prova de execução de pg_dump/pg_restore real, upload S3 real, retenção Object Lock real ou assinatura KMS real.** Ainda é necessário implementar e configurar os adaptadores concretos aprovados no ambiente de implantação, sem inserir credenciais no repositório. Até essa integração e um drill real verificável, o manifesto operacional não existe e o gate remoto continua bloqueado.

### Adaptadores operacionais concretos — implementação no repositório

O módulo `security/postgres_backup_restore_adapters.py` agora fornece implementações concretas e injetáveis para:
- executar `pg_dump` em formato custom, sem colocar credenciais nos argumentos do processo;
- enviar o artefato para uma versão S3 específica com SSE-KMS e Object Lock COMPLIANCE, depois ler essa mesma versão de volta e recalcular o SHA-256;
- baixar a versão exata, conferir o hash e executar `pg_restore` no destino isolado, exigindo verificadores de integridade e versão do schema;
- solicitar assinatura Ed25519 ao AWS KMS sem exportar a chave privada.

Os testes adicionados usam clientes e executores falsos para validar argumentos, versionamento, leitura de volta, retenção, checksum, verificação do destino e chamada de assinatura. **Eles não são uma execução real de pg_dump/pg_restore, S3, Object Lock, KMS ou de uma restauração isolada.**

O verificador de localização externa (`offsite_verifier`), as credenciais PostgreSQL, os clientes AWS, os verificadores de integridade/schema e o destino isolado continuam sendo dependências confiáveis fornecidas pelo ambiente. Não foram criados buckets, chaves, usuários, bancos, segredos ou custos. O modo remoto continua bloqueado até um ensaio operacional real gerar e validar o manifesto.
