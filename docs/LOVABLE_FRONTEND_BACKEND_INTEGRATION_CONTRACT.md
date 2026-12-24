# Contrato de integração: interface Lovable + backend Controlador-trade

**Status:** proposta técnica preparada em branch isolada; não implantada.  
**Branch:** `integration/lovable-ui-contract-20261224`  
**Base:** `feat/supabase-tenant-decision-storage-contract`  
**Data:** 2026-12-24

## 1. Objetivo e limites

Manter a interface React/TypeScript do projeto Lovable `sinal-verde-investidor` e usar o backend Python do repositório `Controlador-trade` como autoridade para autenticação de requests, análise, decisões e regras de risco.

Este documento define a integração futura. Ele **não** conecta os repositórios, não faz merge, não publica o app, não altera banco ou secrets e não autoriza execução financeira.

Até aprovação e validação explícitas, o sistema permanece em modo de leitura/simulação:
- `execution_allowed=false`
- `REAL_MISSION_ENABLED=False`
- `READ_ONLY_MISSION=True`
- nenhuma inicialização MT5 ou operação de ordem pode ser introduzida por esta integração;
- posições DEMO externas existentes devem permanecer intocadas.

## 2. Responsabilidades

### Interface Lovable (React/TypeScript)
- Apresentação, navegação e estado visual das sete áreas oficiais.
- Coleta de parâmetros de análise e exibição de resultados recebidos do backend.
- Exibição explícita de estados indisponíveis, sessão expirada e dados desatualizados.
- Não calcular nem afirmar como confiável um sinal executável usando apenas dados enviados pelo navegador.
- Não armazenar access tokens, refresh tokens, chaves de broker ou credenciais em `localStorage`, `sessionStorage`, IndexedDB, URLs ou logs.

### Backend Controlador-trade (Python)
- Autoridade para validar JWT, issuer, audience, expiração, subject e tenant.
- Aplicação das regras de risco, filtros de confirmação e estado fail-closed.
- Geração de análises e decisões com contexto de tenant obtido exclusivamente da identidade verificada.
- Persistência tenant-scoped pelo repositório Supabase user-JWT; nunca usar `service_role` em requests do navegador.
- Rejeitar chamadas remotas privadas quando auth, tenant ou storage não estiverem configurados e verificados.

### Supabase
- Banco canônico definido para a implementação atual: Supabase gerenciado pelo Lovable.
- RLS e políticas por tenant devem ser validadas antes de habilitar persistência remota.
- O projeto Supabase separado `controlador-comércio` não deve receber dual writes nem ser tratado como banco canônico nesta etapa.
- Nenhuma migration deste contrato está autorizada a ser aplicada automaticamente.

## 3. Fluxo de autenticação exigido

1. A interface autentica por HTTPS nas rotas proxy do backend: `POST /api/auth/login`, `POST /api/auth/refresh` e `POST /api/auth/logout`; não deve criar um segundo fluxo de login Supabase independente sem revisão.
2. O backend usa `SUPABASE_URL` e `SUPABASE_ANON_KEY` para falar com Supabase Auth. Login recebe `{email, password}`; refresh recebe `{refresh_token}`; logout recebe o access token no Bearer.
3. O cliente mantém access/refresh tokens somente em memória durante a sessão da página, salvo se uma política de armazenamento seguro diferente for formalmente aprovada. Não persistir tokens em `localStorage`, `sessionStorage`, IndexedDB, URLs ou logs.
4. Para cada request privado, a interface envia o access token atual no cabeçalho `Authorization: Bearer <JWT>` por HTTPS.
5. O backend valida assinatura usando JWKS, algoritmo permitido, issuer, audience, `exp`, `iat`, `sub`, role autenticada e `app_metadata.tenant_id`.
6. O backend deriva o tenant da identidade verificada. Não aceita `tenant_id` fornecido pelo body, query string ou cabeçalho customizado como fonte de autorização.
7. Se qualquer etapa falhar, a interface mostra estado bloqueado/não acionável. Não deve cair em modo legado, local ou permissivo.

Configuração necessária no ambiente do backend (valores somente em secret manager, nunca neste repositório):
- `CONTROLADOR_REMOTE_ACCESS_REQUIRED=true`
- `CONTROLADOR_TENANT_STORAGE_READY=true` somente após revisão e aprovação explícitas
- `CONTROLADOR_OIDC_ISSUER` (HTTPS)
- `CONTROLADOR_OIDC_AUDIENCE=controlador-postgres-rls`
- `CONTROLADOR_OIDC_JWKS_URL` (HTTPS)
- `SUPABASE_URL`
- `SUPABASE_ANON_KEY` (chave pública anon; nunca service_role ou secret key)

A presença dessas variáveis não prova que a configuração está correta; validar issuer/audience/JWKS/claims com tokens reais de teste antes de liberar qualquer endpoint. No estado atual, esses gates não estão habilitados em hospedagem.

## 4. API de integração inicial

As únicas rotas tenant-scoped atualmente preparadas no backend são:

| Método | Rota | Uso |
|---|---|---|
| POST | `/api/auth/login` | Login proxy; body `{email, password}`; retorna `session` e `execution_allowed=false` |
| POST | `/api/auth/refresh` | Renovação proxy; body `{refresh_token}`; retorna `session` |
| POST | `/api/auth/logout` | Logout proxy; Bearer access token; retorna `signed_out=true` |
| GET | `/api/tenant/decisions?limit=50` | Ler decisões do tenant autenticado; limite aceito de 1 a 500 |
| POST | `/api/tenant/analyze` | Body JSON validado pelo `SeniorAnalysisBoundary`; resposta inclui registro, tenant scope e `execution_allowed=false` |
| POST | `/api/tenant/outcome` | Body `{decision_id, outcome}`; registra resultado manual do próprio tenant |

Regras comuns:
- HTTPS obrigatório fora do ambiente local.
- JWT verificado em todas as rotas.
- Tenant obtido do JWT verificado; nunca confiado ao cliente.
- Sem JWT válido, tenant ausente ou configuração incompleta: negar acesso (fail-closed).
- Payloads devem ser validados por schema, com limites de tamanho e campos permitidos.
- Dados de mercado enviados pelo cliente são não verificados. Até existir provider de servidor validado, resultado deve permanecer não acionável/WAIT; não apresentar preço do cliente como cotação confirmada.
- Não ampliar a allowlist remota para endpoints legados durante esta integração.

Rotas legadas e rotas mutadoras de runtime não fazem parte deste contrato. Não chamar `/api/runtime/cycle`, `/api/runtime/close`, `/api/runtime/reconcile`, rotas de preparação/confirmação REAL ou qualquer endpoint que possa modificar posições.

## 5. Contrato de dados e UI

### Requisição de análise
A interface envia somente os parâmetros de análise permitidos pelo schema do backend (por exemplo, símbolo, timeframe e contexto explicitamente suportado). Campos de autorização, tenant, identidade, confiança de mercado ou permissões de execução não podem ser definidos pelo cliente.

### Resposta de análise
A interface deve distinguir claramente:
- decisão/sinal informativo;
- score técnico (não é probabilidade de ganho sem calibração estatística);
- dados de mercado verificados ou não verificados;
- timestamp e fonte;
- estado acionável ou não acionável;
- níveis sugeridos de stop-loss/take-profit como simulação/recomendação, nunca ordem enviada.

BUY/SELL/WAIT devem manter os estados visuais acordados (verde/vermelho/amarelo), mas cor nunca substitui texto acessível nem estado de segurança.

### Erros
- `401`: sessão ausente, inválida ou expirada; pedir novo login. O login/refresh deve usar as rotas proxy `/api/auth/*`.
- `403`: identidade autenticada sem tenant/escopo permitido.
- `503`: backend remoto ou persistência não configurados/indisponíveis; mostrar indisponível, sem fallback local.
- Erro de rede: manter tela não acionável e não simular sucesso.

## 6. Persistência e segurança de dados

- A interface não deve gravar diretamente decisões tenant-scoped em tabelas Supabase; usar as rotas do backend até revisão específica dos consumidores existentes.
- Não usar `service_role` no bundle, build args, código client-side ou requests do navegador.
- Não expor credenciais de corretora, webhook secrets ou tokens de integração.
- Rever grants de tabelas, sequences e functions/RPC separadamente; RLS sozinho não protege contra privilégios como TRUNCATE.
- Validar políticas com dois tenants distintos e provar que um não lê nem altera dados do outro.
- Confirmar backup, restore e recuperação antes de aplicar migrations em ambiente persistente.
- O arquivo `.env` rastreado no repositório Lovable deve ser removido do controle de versão em uma mudança isolada e substituído por um `.env.example` contendo somente nomes de variáveis e placeholders. Primeiro classificar valores, verificar histórico e avaliar necessidade de rotação; nunca copiar valores para issues, logs ou documentação.

## 6.1 Cliente HTTP da interface (preparado em branch separada)

O repositório Lovable `tradekemily06-bit/sinal-verde-investidor` recebeu, em branch isolada `integration/controlador-api-client-20261224`, um primeiro cliente HTTP em `src/lib/controlador-api.ts` e testes em `src/lib/controlador-api.test.ts`.

O cliente:
- usa `VITE_CONTROLADOR_API_URL` como endereço explícito do backend;
- exige HTTPS fora de localhost;
- recebe o token por callback `getAccessToken`, sem ler nem gravar `localStorage`, `sessionStorage` ou IndexedDB;
- implementa leitura de `/api/auth/status`, login, refresh, logout, histórico de decisões, análise e registro de resultado;
- envia Bearer token apenas nas rotas privadas e usa `credentials: omit`, `cache: no-store` e `redirect: error`;
- valida `tenant_scoped=true` e `execution_allowed=false` nas respostas privadas;
- valida os campos obrigatórios da sessão retornada pelo proxy de autenticação.

**Limite atual:** o cliente ainda não está ligado aos componentes React nem a um gerenciador de sessão em memória. A interface existente ainda usa a configuração de sessão Supabase descrita neste documento. Não definir `VITE_CONTROLADOR_API_URL` nem habilitar tráfego de produção até o backend remoto estar hospedado, com TLS, secrets e claims revisados, e até o ciclo de sessão em memória estar implementado e testado.

O branch Lovable está cinco commits à frente de `main`, contendo somente os dois arquivos acima. Nenhum merge, publicação ou alteração no banco foi feito. Não há execução de CI registrada para esse branch; os testes estão escritos, mas ainda não foram executados em runner.


### Gerenciador de sessão em memória (preparado, não ativado)

Foi adicionado em branch isolada o arquivo `src/lib/controlador-session.ts`, com testes em `src/lib/controlador-session.test.ts`. O gerenciador mantém access/refresh tokens apenas na memória do módulo, renova a sessão perto do vencimento, compartilha uma renovação entre requests concorrentes, limpa a sessão quando o refresh falha e impede que uma resposta de login/refresh antiga restaure uma sessão já encerrada. Não usa timers nem armazenamento persistente.

O código está isolado e ainda não substitui a sessão Supabase existente. A conexão React e a decisão de migração de autenticação exigem auditoria dos consumidores atuais de `supabase.auth`, rotas de login e callbacks, para evitar quebra de sessão ou duas autoridades de autenticação.

## 6.2 Auditoria de compatibilidade da sessão atual

A auditoria de leitura em `docs/LOVABLE_AUTH_SESSION_COMPATIBILITY_AUDIT.md` concluiu que a interface atual autentica por Supabase (senha/cadastro) e Google OAuth, acompanha `onAuthStateChange`, e configura `persistSession: true` com armazenamento brokered/localStorage. O gerenciador de sessão em memória preparado anteriormente ainda não substitui nem consome esse fluxo. Não ativar duas autoridades de sessão nem remover o login atual.

Antes de integrar a primeira tela:
- comprovar compatibilidade do JWT Supabase/Lovable com issuer, audience, JWKS, role e claim tenant esperados pelo backend;
- decidir formalmente se o token atual será usado em requests backend ou se haverá BFF com cookies HttpOnly/SameSite e proteção CSRF;
- preservar login por senha, cadastro, Google OAuth, refresh, logout e recuperação;
- definir uma única autoridade de sessão e testes de expiração, tenant ausente e isolamento entre dois tenants.

## 7. Plano de integração incremental

1. **Higiene do repositório Lovable:** classificar o `.env`, verificar histórico e remover arquivo rastreado em branch de correção; adicionar `.env.example` sem valores reais; validar `.gitignore` e CI.
2. **Sessão segura:** substituir a persistência atual de tokens no browser por fluxo compatível com a política aprovada; documentar renovação e logout; testar expiração e falha de rede.
3. **Cliente API:** criar módulo único para chamadas ao backend com Bearer JWT, timeout, validação de resposta e tratamento 401/403/503.
4. **Primeira tela integrada:** ligar somente leitura de decisões e análise em modo não acionável; manter dados simulados claramente identificados quando o backend não estiver disponível.
5. **Tenant isolation:** testes de integração com dois tenants, tokens inválidos/expirados e claims ausentes.
6. **Persistência:** confirmar migration, grants, RLS, backup e rollback; somente depois executar testes com banco de teste.
7. **Validação hospedada:** provar health, autenticação, persistência após reinício, recuperação, monitoramento e funcionamento com PC local desligado.
8. **Aprovação de publicação:** exigir aprovação explícita separada para merge, secrets, migrations e deploy.

## 8. Critérios de aceite

- [ ] Interface Lovable permanece visualmente reconhecível e responsiva (320–1920 px).
- [ ] Nenhum token ou segredo persistido em armazenamento web acessível a scripts.
- [ ] JWT validado no backend com issuer, audience, assinatura, expiração e tenant.
- [ ] Tenant sempre derivado da identidade verificada.
- [ ] Dois tenants isolados em testes automatizados.
- [ ] Ausência de auth/storage/provider resulta em bloqueio seguro, sem fallback operacional.
- [ ] Dados de mercado não verificados nunca geram sinal acionável.
- [ ] Nenhuma rota de execução REAL/MT5 é chamada.
- [ ] Migrações e grants testados com backup e rollback em ambiente não produtivo.
- [ ] CI completo passa na branch de integração.
- [ ] Deploy remoto independente do PC comprovado por teste prático de 7 dias.

## 9. Limitações conhecidas e decisões pendentes

- Os dois repositórios continuam independentes; Git Sync do Lovable aponta para `sinal-verde-investidor`, não para `Controlador-trade`.
- A integração não deve ser feita por cópia integral de um repositório sobre o outro. O acoplamento será por API HTTPS.
- O Lovable workspace ficou sem créditos em verificação anterior; não depender de chamadas de IA do Lovable nem solicitar compra de créditos para esta etapa.
- Render ainda não tem serviço ou Postgres criado; não criar recursos pagos ou potencialmente faturáveis sem autorização.
- O banco Supabase gerenciado pelo Lovable continua canônico para a implementação atual, mas grants/RLS/migrations ainda exigem auditoria e aprovação antes de qualquer mudança persistente.

## 10. Registro de segurança

Esta branch contém somente este documento de contrato. Nenhum código de runtime, configuração de produção, secret, banco, posição DEMO ou repositório Lovable foi alterado por este commit.
