# Auditoria de autenticação Lovable antes da integração do Controlador

**Data:** 2026-12-24  
**Escopo:** leitura do branch `integration/controlador-api-client-20261224` do repositório `tradekemily06-bit/sinal-verde-investidor`.  
**Resultado:** integração de sessão não autorizada para ativação ainda; requer decisão de arquitetura.

## Evidências observadas

1. `src/routes/auth.tsx` autentica com `supabase.auth.signInWithPassword`, cria contas com `signUp` e oferece Google OAuth via `lovable.auth.signInWithOAuth`.
2. `src/hooks/use-session.ts` obtém usuário com `supabase.auth.getUser()` e acompanha `onAuthStateChange`.
3. `src/integrations/supabase/client.ts` configura `brokeredPreviewStorage()`, `persistSession: true` e `autoRefreshToken: true`.
4. `src/integrations/supabase/previewAuthStorage.ts` usa localStorage fora do iframe/preview Lovable; no preview pode intermediar sessão com o editor via postMessage. Portanto, não é correto afirmar que a sessão atual já é exclusivamente em memória.
5. `src/integrations/supabase/auth-middleware.ts` valida bearer token com `supabase.auth.getClaims(token)` para funções do servidor.
6. `src/routes/index.tsx` consulta dados e usa `useSessionUser`; a interface tem também estados locais via `localStorage` para preferências/análise. Esses estados não devem ser confundidos com credenciais.
7. O backend Controlador implementa seu próprio proxy de autenticação Supabase em `/api/auth/login`, `/api/auth/refresh`, `/api/auth/logout`, além de verificação OIDC/JWT para endpoints tenant. O cliente API e gerenciador em memória adicionados ao branch Lovable são isolados e não estão conectados ao login React atual.

## Riscos e incompatibilidades

- Substituir o login atual pelo proxy Controlador sem tratar Google OAuth e cadastro quebraria fluxos existentes.
- Manter duas autoridades de sessão (Supabase client e Controlador session manager) pode produzir estados divergentes, refresh duplicado e logout incompleto.
- O gerenciador em memória atual aceita login/refresh através do proxy; ainda não recebe a sessão Supabase existente. Não se deve passar o token por um caminho ad hoc nem duplicar credenciais.
- `brokeredPreviewStorage` não garante memória-only em todos os ambientes; a sessão do app publicado pode ser persistida em localStorage.
- As rotas tenant do backend dependem de issuer, audience, JWKS e claim `app_metadata.tenant_id` compatíveis com o token do projeto Lovable. Isso ainda precisa ser provado com claims reais de teste; não presumir que o JWT atual já contém audience/tenant esperados.
- O fluxo Google OAuth precisa terminar com uma sessão que o backend possa verificar com o mesmo issuer/audience/tenant. O contrato atual não define ainda como traduzir ou emitir tais claims.
- O estado de sessão deve ser unificado e o usuário deve manter uma única experiência de login, sem perda de contas, sessões ou recuperação.

## Decisão recomendada

**Não substituir nem duplicar o login atual nesta etapa.** O adaptador de token e a fábrica opt-in já foram preparados em branch isolada. Manter o login Supabase/Google atual sem alteração enquanto se comprova que:
1. consuma a sessão já autenticada de forma controlada;
2. passe o access token diretamente à API Controlador sem copiar refresh tokens para outro armazenamento;
3. prove compatibilidade do JWT com o verificador Python (issuer, audience, JWKS, role e tenant claim);
4. implemente logout/refresh sem duas renovações concorrentes;
5. preserve cadastro, login por senha, Google OAuth, recuperação de conta e preview Lovable.

Se a sessão Supabase atual persistir no browser, isso deve ser tratado como uma decisão explícita de arquitetura e ameaça, não mascarado como memory-only. Uma alternativa BFF com cookies HttpOnly/SameSite exige implementação server-side e revisão de CSRF; não deve ser improvisada nesta branch.

## Resultado adicional da verificação do projeto publicado (24/12/2026)

Foi consultado o projeto Lovable `5ac29040-3697-4216-aa0a-f1e924942a7d`: status `ready`, publicado, banco Supabase habilitado. A leitura da implementação publicada confirmou os fluxos de senha/cadastro e Google OAuth e a configuração `persistSession: true`, `autoRefreshToken: true` com `brokeredPreviewStorage()`.

O verificador Python do backend exige explicitamente:
- `CONTROLADOR_OIDC_ISSUER`, `CONTROLADOR_OIDC_AUDIENCE` e `CONTROLADOR_OIDC_JWKS_URL`, todos definidos e HTTPS;
- assinatura validada via JWKS e claims issuer/audience;
- `role=authenticated`, `sub` não vazio e `app_metadata.tenant_id` presente.

A implementação do cliente Supabase confirma que o app usa uma chave pública/publishable, mas isso não prova as claims emitidas pelo access token. O padrão de issuer/JWKS de Supabase pode ser previsto a partir do projeto, porém a compatibilidade do audience e principalmente a existência do tenant claim não pode ser presumida. Não foi solicitado nem extraído token de usuário. Não foi feita consulta a dados pessoais em `auth.users`.

**Conclusão:** o bloqueio de integração continua sendo real: o projeto está publicado e seu Supabase está habilitado, mas não há evidência de que o JWT atual contenha o claim tenant esperado nem de que o backend esteja configurado com issuer/audience/JWKS correspondentes. Nenhuma variável de ambiente ou claim foi alterada.

## Próximas provas necessárias

- Obter claims decodificados de um JWT de teste sem registrar ou publicar o token completo nem dados pessoais. A fábrica do cliente já consome a sessão Supabase existente, mas ainda não foi conectada a nenhuma tela.
- Confirmar issuer, audience, JWKS URL, role e `app_metadata.tenant_id` emitidos pelo projeto Supabase/Lovable.
- Executar testes com usuário sem tenant, tenant válido, token expirado e segundo tenant.
- Definir uma única autoridade de sessão e documentar o comportamento do login Google.
- Somente depois ligar uma tela de leitura a `GET /api/tenant/decisions`; análise POST fica para fase posterior.

## Limites desta auditoria

A auditoria foi somente leitura. Nenhum arquivo do repositório Lovable, login publicado, sessão, banco, segredo, serviço Render ou posição DEMO foi alterado. Nenhum token de usuário foi obtido ou exposto.
