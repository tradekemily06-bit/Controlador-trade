# Publicação do aplicativo standalone Ecossistema

Este guia é para o serviço independente de análise do Ecossistema, iniciado por `standalone_app.py` e empacotado em `Dockerfile.standalone`. Ele não é o painel legado servido por `app.py`, não depende de EA/MT5 instalado no servidor e não altera a interface Lovable.

## Estado de segurança

- A aplicação permanece em SIMULAÇÃO/read-only.
- REAL, envio de ordens e movimentação de dinheiro permanecem desabilitados.
- O Assistente do Ecossistema não pode enviar ordens nem movimentar dinheiro.
- Não coloque credenciais, tokens, chaves privadas ou dados de conta no repositório, imagem Docker, arquivo versionado ou logs.
- Um container saudável ou `/api/health/live` respondendo não prova que exista conexão de corretora, feed oficial, worker hospedado ou entrega de notificações.

## Entrada e configuração mínima

O container standalone executa `python standalone_app.py` e escuta em `0.0.0.0:8765`. Use uma implantação com:

- uma única réplica enquanto a persistência operacional continuar em SQLite;
- volume persistente e exclusivo montado em `/var/lib/controlador` (variável `CONTROLADOR_RUNTIME_DIR`);
- HTTPS/TLS na borda, com proxy confiável explicitamente configurado;
- identidade remota verificada por middleware confiável; token compartilhado sozinho não identifica um usuário;
- gestão externa de segredos e backups fora do host, com restauração testada.

Variáveis operacionais relevantes:

- `CONTROLADOR_SINGLE_USER_IDENTITY`: identidade obrigatória para inicialização do runtime local.
- `CONTROLADOR_RUNTIME_DIR`: diretório persistente dos bancos SQLite.
- `CONTROLADOR_BIND_HOST` e `CONTROLADOR_BIND_PORT`: endereço/porta do serviço (padrão standalone: `0.0.0.0:8765`).
- `CONTROLADOR_REMOTE_ACCESS_REQUIRED=1`: exige autenticação OIDC para toda requisição remota (incluindo tráfego recebido por proxy).
- `CONTROLADOR_POSTGRES_DSN`: DSN fornecido pelo secret manager, com `sslmode=verify-full`, host, database e user.
- `CONTROLADOR_POSTGRES_SHARED_DATABASE=1`: confirmação explícita do operador de que o banco é compartilhado entre instâncias.
- `CONTROLADOR_POSTGRES_CONNECT_TIMEOUT`: timeout de conexão entre 1 e 30 segundos (padrão 5).
- `CONTROLADOR_POSTGRES_APPLICATION_NAME`: nome seguro para rastreamento de conexões.
- As flags `CONTROLADOR_TENANT_FISCAL_POSTGRES_ENABLED`, `CONTROLADOR_MARKET_SNAPSHOT_POSTGRES_ENABLED`, `CONTROLADOR_STRATEGY_TRIAL_POSTGRES_ENABLED`, `CONTROLADOR_OPERATION_LEARNING_POSTGRES_ENABLED`, `CONTROLADOR_ACCOUNT_TIMEFRAME_POSTGRES_ENABLED`, `CONTROLADOR_GENERIC_TIMEFRAME_POSTGRES_ENABLED` e `CONTROLADOR_ECONOMIC_CALENDAR_POSTGRES_ENABLED` identificam os módulos que têm adaptadores PostgreSQL em desenvolvimento; **não as habilite em produção neste estado**.
- Bloqueio atual: `EnvironmentPostgresConnectionFactory` declara `production_durable=False`, enquanto os adaptadores compartilhados exigem uma factory com `production_durable=True`. Portanto, a configuração por ambiente falha de forma intencional antes de liberar esses adaptadores. Não contorne isso alterando a attestation manualmente.
- Além disso, a inicialização padrão ainda mantém repositórios operacionais em SQLite; habilitar apenas algumas flags não converte o runtime inteiro para PostgreSQL. Não existe fallback seguro para tratar essa combinação como multiusuário.
- A liberação exige: backup nativo PostgreSQL e restauração ensaiada; adaptadores de todos os repositórios críticos conectados ao runtime; migração e reconciliação de dados; isolamento tenant/subject; e teste integrado de startup, concorrência e recuperação. Até lá, use somente a topologia local/single-replica documentada, sem declarar durabilidade SaaS.
- `CONTROLADOR_OIDC_ISSUER`, `CONTROLADOR_OIDC_AUDIENCE`, `CONTROLADOR_OIDC_JWKS_URL` e `CONTROLADOR_OIDC_TENANT_CLAIM` são consumidos por `OIDCIdentityMiddleware`, conectado por `create_application()` quando `CONTROLADOR_REMOTE_ACCESS_REQUIRED=1`.
- O middleware valida tokens bearer com allowlist RS256/ES256, assinatura via JWKS HTTPS, issuer, audience e claims temporais obrigatórias; depois consulta a associação ativa `(issuer, tenant_id, subject_id)` e só então injeta a identidade interna WSGI. Cabeçalhos de identidade enviados pelo cliente são ignorados. A falha do verificador ou do resolvedor bloqueia a requisição.
- Cobertura já existente: token válido, assinatura inválida, issuer/audience incorretos, expiração, bearer ausente, cabeçalhos falsificados, associação revogada e mesmo subject em tenants distintos. Ainda faltam testes de rotação real de chaves JWKS com HTTP, tenant suspenso, runtime multi-tenant completo e autorização granular por papel nas rotas. Não declare SaaS pronto até esses testes e a configuração de produção serem comprovados.
- Antes do primeiro login remoto, um operador deve provisionar o par issuer/tenant e o subject; não existe endpoint público de auto-provisionamento.
- O CLI administrativo `python scripts/manage_tenant_membership.py` oferece `provision-tenant`, `add-member`, `revoke-member`, `suspend-tenant` e `activate-tenant`. Execute somente em ambiente administrativo com DSN e TLS configurados; não exponha o CLI no servidor HTTP.
- A associação ativa é consultada a cada requisição; revogar um membro ou suspender o tenant bloqueia o próximo acesso. Os papéis ficam registrados, mas autorização granular por papel nas rotas ainda precisa ser concluída.
- Não configure um bearer token compartilhado como identidade de usuário. A autenticação OIDC é por usuário e tenant; o runtime local single-user não substitui esse fluxo remoto.
- O endpoint `POST /api/assistant/ask` aceita `request_id` para idempotência. O cliente deve gerar uma chave única por pergunta e reutilizar exatamente a mesma chave em retries; sem isso, a API não distingue uma repetição de uma nova pergunta.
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

**Limite conhecido:** o teste de restauração cobre artefatos SQLite. O backup nativo do PostgreSQL compartilhado ainda não foi implementado. Se o runtime detectar qualquer conexão PostgreSQL compartilhada (incluindo diretório OIDC ou fiscal), o scheduler falha fechado em vez de declarar esse banco protegido. Os testes automatizados usam clientes simulados; não comprovam que exista bucket, chave KMS, IAM role ou restauração real configurados.

## Provedores de dados de mercado (somente leitura)

- `CONTROLADOR_MARKET_DATA_PROVIDERS`: lista explícita separada por vírgulas, por exemplo `biquote,mt5_relay`. Nenhum provedor é inferido automaticamente.
- `CONTROLADOR_SELECTED_MARKET_DATA_PROVIDER`: escolhe a fonte ativa entre as fontes registradas. O registro de várias fontes não significa fusão automática.
- Para `mt5_relay`, configure `CONTROLADOR_MT5_RELAY_SOURCE_ID` no servidor e o agente Python local com URL, token e connection ID provisionados. O agente envia candles ao relay; não é necessário embutir um EA no painel.
- `ctrader_demo` exige uma factory de transporte OAuth/Open API provisionada pelo host. Não use client secret ou access token de usuário em variáveis públicas ou no navegador.
- O status CONNECTED só é aceito com heartbeat recente; sem fonte ativa, timestamp confiável ou integridade do candle, a análise deve permanecer em AGUARDAR.

## Construção e execução local de validação

```bash
docker build -f Dockerfile.standalone -t controlador-ecossistema:local .
docker run --rm -p 8765:8765 \
  -e CONTROLADOR_SINGLE_USER_IDENTITY=local-validation-owner \
  -v controlador-runtime:/var/lib/controlador \
  controlador-ecossistema:local
```

Esse comando serve somente para validar a inicialização local isolada. Não é uma configuração SaaS pública: não habilita identidade remota, KMS, banco compartilhado, worker hospedado, feeds oficiais ou push externo.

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
