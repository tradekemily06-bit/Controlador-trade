# Lovable draft review — local-data cleanup

Date: 2026-12-24
Project: `5ac29040-3697-4216-aa0a-f1e924942a7d`
Draft: `drft_01majd5f72f9kb4pwrpdgy6kpn`
Draft SHA: `dcfe81fab5b5153c93086c1f27bd23ddf5bbf6b3`

## Verified improvement in the draft

Compared with the published source, this draft replaces
`localStorage.clear()` with removal of only the three known panel keys:
`ind`, `fin`, and `acc`.

This avoids clearing unrelated origin storage and the Supabase browser
session key.

## Remaining UX defect

The draft retains both:
- confirmation: `Apagar todos os dados?`
- button: `Apagar todos os dados`

Those labels overstate the action. It clears only three local panel
preferences and does not delete account data or the Supabase session.

## Required final wording and behavior

Use:
- Button: `Limpar dados locais do painel`
- Confirmation: `Limpar as preferências locais do painel? Sua sessão e os dados da conta serão mantidos.`

Keep the implementation scoped to `ind`, `fin`, and `acc`.
Do not clear Supabase auth storage, cookies, IndexedDB, or other keys.
Do not change sign-out behavior; the separate `Sair da conta` action remains
the explicit session-ending control.

## Acceptance checks

1. Seed localStorage with `ind`, `fin`, `acc`, an unrelated sentinel key,
   and the current Supabase auth storage key.
2. Confirm the cleanup action.
3. Verify only `ind`, `fin`, and `acc` are removed.
4. Verify the sentinel key and Supabase auth key remain unchanged.
5. Verify cancel leaves every key unchanged.
6. Verify the UI text accurately says it clears local panel preferences only.

## Release status

The draft remains unaccepted. The published source still uses
`localStorage.clear()`. Do not accept or publish this draft until the
remaining wording is corrected and the checks above pass.

No live project, database, or account data was changed by this review.
