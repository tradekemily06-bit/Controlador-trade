# Publicação do aplicativo standalone Ecossistema

Este guia é para o serviço independente de análise do Ecossistema, iniciado por `standalone_app.py` e empacotado em `Dockerfile.standalone`. Ele não é o painel legado servido por `app.py`, não depende de EA/MT5 instalado no servidor e não altera a interface Lovable.

## Estado de segurança

- A aplicação permanece em SIMULAÇÃO/read-only.
- REAL, envio de ordens e movimentação de dinheiro permanecem desabilitados.
- O Assistente do Ecossistema não pode enviar ordens nem movimentar dinheiro.
- Não coloque credenciais, tokens, chaves privadas ou dados de conta no repositório, imagem Docker, arquivo versionado ou logs.
- Um container saudável ou `/api/health/live` respondendo não prova que exista conexão de corretora, feed oficial, worker hospedado ou entrega de notificações.

## Entrada e configuração mínima

O container standalone executa `python standalone_app.py` e, por segurança, escuta por padrão em `127.0.0.1:8765` dentro do container. Esse padrão permite o healthcheck local, mas não publica o serviço na rede. Para acesso pela rede, o operador deve sobrescrever `CONTROLADOR_BIND_HOST=0.0.0.0` somente junto com `CONTROLADOR_REMOTE_ACCESS_REQUIRED=1` e a configuração OIDC completa (issuer, audience e JWKS HTTPS); sem essa fronteira, o startup rejeita o bind público. Use uma implantação com:

- uma única réplica enquanto a persistência operacional continuar em SQLite;
- volume persistente e exclusivo montado em `/var/lib/controlador` (variável `CONTROLADOR_RUNTIME_DIR`);
- HTTPS/TLS na borda, com proxy confiável explicitamente configurado;
- identidade remota verificada por middleware confiável; token compartilhado sozinho não identifica um usuário;
- gestão externa de segredos e backups fora do host, com restauração testada.

Variáveis operacionais relevantes:

- `CONTROLADOR_SINGLE_USER_IDENTITY`: identidade obrigatória para inicialização do runtime local.
- `CONTROLADOR_RUNTIME_DIR`: diretório persistente dos bancos SQLite.
- `CONTROLADOR_BIND_HOST` e `CONTROLADOR_BIND_PORT`: endereço/porta do serviço (padrão seguro standalone: `127.0.0.1:8765`; bind de rede exige OIDC remoto completo).
- `CONTROLADOR_REMOTE_ACCESS_REQUIRED=1`: exige autenticação OIDC para toda requisição remota (incluindo tráfego recebido por proxy).
- `CONTROLADOR_POSTGRES_DSN`: DSN fornecido pelo secret manager, com `sslmode=verify-full`, host, database e user.
- `CONTROLADOR_POSTGRES_SHARED_DATABASE=1`: confirmação explícita do operador de que o banco é compartilhado entre instâncias.
- `CONTROLADOR_POSTGRES_CONNECT_TIMEOUT`: timeout de conexão entre 1 e 30 segundos (padrão 5).
- `CONTROLADOR_POSTGRES_APPLICATION_NAME`: nome seguro para rastreamento de conexões.
- `CONTROLADOR_TENANT_FISCAL_POSTGRES_ENABLED=1`: usa o armazenamento compartilhado PostgreSQL nas filas e reserva fiscal por tenant.
- `CONTROLADOR_MARKET_SNAPSHOT_POSTGRES_ENABLED=1`: persiste snapshots de mercado no PostgreSQL.
- `CONTROLADOR_STRATEGY_TRIAL_POSTGRES_ENABLED=1`: persiste ensaios e holdouts de estratégia no PostgreSQL.
- `CONTROLADOR_OPERATION_LEARNING_POSTGRES_ENABLED=1`: persiste o diário de aprendizado operacional no PostgreSQL.
- `CONTROLADOR_ACCOUNT_TIMEFRAME_POSTGRES_ENABLED=1`: usa PostgreSQL no monitor de timeframes por conexão.
- `CONTROLADOR_GENERIC_TIMEFRAME_POSTGRES_ENABLED=1`: usa PostgreSQL no monitor genérico de timeframes.
- `CONTROLADOR_ECONOMIC_CALENDAR_POSTGRES_ENABLED=1`: persiste observações do calendário econômico no PostgreSQL.
- Cada flag exige DSN TLS e `CONTROLADOR_POSTGRES_SHARED_DATABASE=1`; o runtime mantém os adaptadores não habilitados no SQLite.
- A fábrica não armazena credenciais em logs, não declara durabilidade de produção e não atesta backup/restore. O PostgreSQL ainda precisa de política de backup, recuperação e isolamento validados.
- `CONTROLADOR_OIDC_ISSUER`: issuer HTTPS exato do provedor OIDC.
- `CONTROLADOR_OIDC_AUDIENCE`: audience destinada à API standalone.
- `CONTROLADOR_OIDC_JWKS_URL`: endpoint HTTPS de chaves públicas JWKS do provedor.
- `CONTROLADOR_OIDC_TENANT_CLAIM`: claim que contém o tenant verificado (padrão: `tenant_id`).
- O middleware valida assinatura RS256/ES256, issuer, audience, expiração, emissão e subject antes de consultar a associação provisionada e criar o TenantContext. Claims em headers HTTP do cliente são ignoradas.
- Antes do primeiro login remoto, um operador deve provisionar o par issuer/tenant e o subject; não existe endpoint público de auto-provisionamento.
- O CLI administrativo `python scripts/manage_tenant_membership.py` oferece `provision-tenant`, `add-member`, `revoke-member`, `suspend-tenant` e `activate-tenant`. Execute somente em ambiente administrativo com DSN e TLS configurados; não exponha o CLI no servidor HTTP.
- A associação ativa é consultada a cada requisição; revogar um membro ou suspender o tenant bloqueia o próximo acesso. Os papéis ficam registrados, mas autorização granular por papel nas rotas ainda precisa ser concluída.
- Não configure um bearer token compartilhado como identidade de usuário. O middleware OIDC é executado dentro do processo da API.
- `CONTROLADOR_ALLOWED_ORIGINS`: lista explícita de origens HTTPS autorizadas para CORS.

Não publique o serviço remotamente com identidade local de demonstração ou sem a cadeia confiável de autenticação.

## Injeção de integrações

O host aceita uma factory Python confiável configurada por operador:

`CONTROLADOR_STANDALONE_RUNTIME_FACTORY=modulo:funcao`

A função deve retornar um `StandaloneRuntime` ativo e injetar somente dependências provisionadas pelo ambiente: identidade/tenant, banco compartilhado, KMS/cipher, adaptadores de mercado read-only, transportes OAuth, fontes oficiais de calendário/notícias e sinks de notificação. A factory é carregada durante o startup; nunca a selecione por payload HTTP.

Sem essa factory, o runtime padrão é intencionalmente limitado. Não inventa credenciais, conexões ou dados ao vivo. Não configure um provider como conectado apenas para fazer o health check passar.

## Backup off-host opcional (AWS)

O runtime pode replicar snapshots SQLite para S3 com envelope AES-256-GCM, data key protegida por AWS KMS, SSE-KMS, criação condicional e Object Lock em modo COMPLIANCE. A configuração é opt-in:

- `CONTROLADOR_AUTOMATIC_BACKUP_ENABLED=1`: habilita o scheduler local de backup.
- `CONTROLADOR_BACKUP_DIR`: diretório fora de `CONTROLADOR_RUNTIME_DIR` para snapshots locais.
- `CONTROLADOR_OFFSITE_BACKUP_ENABLED=1`: habilita a replicação AWS e exige backups automáticos habilitados.
- `CONTROLADOR_BACKUP_S3_BUCKET`: bucket S3 dedicado com versionamento e Object Lock habilitados.
- `CONTROLADOR_BACKUP_KMS_KEY_ID`: ARN de chave simétrica KMS usado para envelope wrapping e SSE-KMS.
- `CONTROLADOR_AWS_REGION`: região AWS; se omitida, o SDK usa a região padrão do ambiente.
- `CONTROLADOR_BACKUP_OBJECT_LOCK_RETENTION_DAYS`: retenção COMPLIANCE entre 1 e 3650 dias.
- `CONTROLADOR_BACKUP_RESTORE_DRILL_ENABLED=1`: baixa cada artefato recém-enviado, descriptografa em staging temporário e executa `PRAGMA integrity_check`; não substitui bancos ativos.

A autenticação AWS usa a cadeia de credenciais padrão do SDK (por exemplo, IAM role de workload). Não grave access keys no repositório ou em arquivos versionados. As permissões IAM devem cobrir multipart upload/download/abort, leitura de versionamento/Object Lock/criptografia, retenção de objetos e KMS Encrypt/Decrypt/DescribeKey/GetKeyRotationStatus.

**Limite conhecido — PostgreSQL compartilhado:** existem componentes de infraestrutura de backup PostgreSQL (controle de agenda/leases, worker, pipeline off-site, publicação e verificação de restauração), mas eles ainda não formam um serviço operacional integrado ao ciclo de vida do runtime. O host do worker depende de `CONTROLADOR_POSTGRES_BACKUP_WORKER_HOST_FACTORY` fornecida pelo ambiente, grava um arquivo de saúde e mantém `backup_readiness=false`; não há, neste repositório, prova de que essa factory esteja provisionada, de que um supervisor externo reinicie processos travados, ou de que um backup/restore real tenha sido concluído. Por isso, o runtime compartilhado continua bloqueado pelo gate de backup PostgreSQL nativo e não pode ser considerado pronto para produção. Não habilite o scheduler SQLite como substituto para PostgreSQL. Os testes automatizados usam clientes simulados; não comprovam bucket, KMS, IAM, agendamento, RPO/RTO ou restauração real.

## Provedores de dados de mercado (somente leitura)

- `CONTROLADOR_MARKET_DATA_PROVIDERS`: lista explícita separada por vírgulas, por exemplo `biquote,mt5_relay`. Nenhum provedor é inferido automaticamente.
- `CONTROLADOR_SELECTED_MARKET_DATA_PROVIDER`: escolhe a fonte ativa entre as fontes registradas. O registro de várias fontes não significa fusão automática.
- Para `mt5_relay`, configure `CONTROLADOR_MT5_RELAY_SOURCE_ID` no servidor e o agente Python local com URL, token e connection ID provisionados. O agente envia candles ao relay; não é necessário embutir um EA no painel.
- `ctrader_demo` exige uma factory de transporte OAuth/Open API provisionada pelo host. Não use client secret ou access token de usuário em variáveis públicas ou no navegador.
- O status CONNECTED só é aceito com heartbeat recente; sem fonte ativa, timestamp confiável ou integridade do candle, a análise deve permanecer em AGUARDAR.

## Construção e execução local de validação

```bash
docker build -f Dockerfile.standalone -t controlador-ecossistema:local .
docker run --rm \
  -e CONTROLADOR_SINGLE_USER_IDENTITY=local-validation-owner \
  -v controlador-runtime:/var/lib/controlador \
  controlador-ecossistema:local
```

Esse comando valida a inicialização isolada e o healthcheck interno do container; como o bind padrão é loopback dentro do container, ele não publica uma porta acessível pelo host. Para acessar a API pelo host em desenvolvimento, execute `python standalone_app.py` diretamente no ambiente local. Para publicar o container em uma rede, configure bind público somente com OIDC remoto completo, TLS e proxy confiável. Esse exemplo não habilita identidade remota, KMS, banco compartilhado, worker hospedado, feeds oficiais ou push externo.

Health checks:

- `/api/health/live`: processo HTTP vivo.
- `/api/readiness`: componentes configurados e limitações conhecidas.

## Critérios antes de produção

A publicação multiusuário permanece bloqueada até comprovar, no ambiente real: PostgreSQL compartilhado e migrações; isolamento tenant/subject; identidade confiável; TLS/proxy; KMS e rotação de segredos; auditoria durável; rate limiting distribuído; workers supervisionados fora do processo do navegador; backups off-host e restauração; testes reais de MT5 DEMO/cTrader DEMO; fontes oficiais de calendário/notícias; Web Push em Android/iOS com o app fechado; e integração de ponta a ponta da API com a interface Lovable existente.

SQLite é somente single-host/single-runtime. Não escale horizontalmente este container com o armazenamento atual.

Consulte também:

- `docs/SAAS_PRODUCTION_READINESS.md`
- `docs/SAAS_PRODUCTION_SECURITY_BASELINE.md`
- `docs/MULTI_REPLICA_MARKET_DATA_DEPLOYMENT.md`
- `docs/IMPLEMENTATION_COMPLETION_LEDGER.md`
