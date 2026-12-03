# Inventário de persistência e classificação multi-tenant

**Status:** auditoria estática; não é atestado de prontidão remota.
**Escopo:** runtime standalone, adapters de armazenamento e configuração de produção.
**Regra:** SQLite continua permitido para SIMULAÇÃO local; nunca é promovido implicitamente a persistência multi-tenant.

| Repositório | Classificação | Condição para modo remoto |
|---|---|---|
| Estado e preferências | tenant + subject | PostgreSQL com contexto validado e RLS/FORCE RLS |
| Conexões de provedores e OAuth | tenant + subject; segredos separados | PostgreSQL, identidade restrita e secret manager |
| Memória de decisões e ciclos | tenant + subject | PostgreSQL, contexto e isolamento |
| Snapshots, evidências e aprendizado | tenant + subject | PostgreSQL append-only quando aplicável |
| TradingView, MT5 relay e alertas | tenant + subject | PostgreSQL e autorização por proprietário |
| Assistente | tenant + subject | histórico PostgreSQL sem fallback silencioso |
| Reserva Fiscal | owner-bound | vínculo de proprietário verificado e durabilidade atestada |
| Notificações e recibos | tenant + subject + dispositivo | outbox PostgreSQL, worker supervisionado e ACK por dispositivo |
| Notícias | shared-system ou tenant + subject, conforme origem | identidade de serviço e chave próprias para shared |
| Calendário econômico | shared-system | identidade separada para leitura e ingestão |
| Migrações, auditoria e leases | infraestrutura | papéis administrativos e operacionais separados |

## Barreira de armazenamento

A flag `CONTROLADOR_MULTI_TENANT_STORAGE_REQUIRED` ativa uma barreira independente do runtime local. Ela exige 21 adapters classificados, valida os provedores de conexão subjacentes, exige PostgreSQL compartilhado, atestado de backup/restauração, membership confiável e ausência de caminhos SQLite escondidos em wrappers. O calendário precisa comprovar separadamente os provedores de leitura e ingestão; o monitor de timeframe exige a validação dos logins restritos.

A validação é executada no próprio construtor de `StandaloneRuntime`, portanto chamadas diretas não contornam a barreira. SIMULAÇÃO local permanece fora dela quando a flag não está ativada.

## Limites atuais

A barreira não cria nem fabrica atestados. Os atributos de durabilidade só são confiáveis quando fornecidos por factories que validam um manifesto assinado e verificável. Os testes desta camada usam providers falsos para validar o contrato, não comprovam infraestrutura operacional.

Permanecem necessários: ensaio real de backup/restauração isolada; OIDC/JWKS e secret manager configurados no host; supervisor externo para workers; ACK em dispositivo real; e matriz end-to-end das sete áreas em SIMULAÇÃO.

**Nenhum recurso AWS, credencial, migração de produção, merge ou ativação REAL é criado por esta implementação.**


## Atestação criptográfica e anti-replay persistente

A barreira usa `security.backup_restore_attestation.verify_backup_restore_attestation()` para validar um envelope Ed25519. As chaves públicas confiáveis são configuradas fora do próprio envelope. O verificador exige claims exatos, IDs distintos para origem e destino, versão de objeto, hashes, schema, restore bem-sucedido, timestamps timezone-aware, validade curta e signer conhecido.

Depois da verificação, o gate consome o identificador no PostgreSQL em `controlador_backup_restore_attestation_uses`. A tabela é infraestrutura, sem RLS tenant, com chave primária no identificador e grant de INSERT apenas para `controlador_app` e o login de ingestão do calendário. O papel de identidade só verifica que a tabela e os grants estão corretos; não pode consumir provas. O INSERT usa `ON CONFLICT DO NOTHING` e rowcount, sem conceder SELECT, UPDATE ou DELETE ao runtime.

Os wrappers tenant-scoped propagam o envelope, as chaves públicas e o consumidor para o provider PostgreSQL subjacente. O gate deduplica wrappers/logins pelo host e database, consome a prova uma única vez por banco durante o startup e rejeita claims divergentes para o mesmo banco. Uma inicialização posterior encontra o ID já consumido e falha fechada.

A migração do registro anti-replay é a versão 26 nesta linha, preservando a migração 25 existente do calendário econômico. O schema verifier classifica o registro como infraestrutura e valida os privilégios exatos dos logins restritos.

**Limite:** o código implementa a verificação e o consumidor persistente, mas não existe prova operacional enquanto o manifesto e a chave pública reais não forem fornecidos pelo host e a migração 26 não for aplicada por uma identidade de migração autorizada.
