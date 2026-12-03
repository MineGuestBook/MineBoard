# Infraestrutura como Código (IaC) — Pulumi Cloudflare

## Stack
- **IaC Engine:** Pulumi (`pulumi>=3.0.0,<4.0.0`)
- **Providers:**
  - `pulumi-cloudflare` v6 (`>=6.0.0,<7.0.0`)
  - `pulumi-command` v1 (`>=1.0.0,<2.0.0`)
- **Linguagem / Gerenciador:** Python (`>=3.14` no `uv`, scripts compatíveis com Python `>=3.10`)
- **Stacks Configuradas:** `dev` (`Pulumi.dev.yaml`) e `prod` (`Pulumi.prod.yaml`)

## Recursos Provisionados e Ciclo de Vida Reversível (`__main__.py`)
1. **`cloudflare.DnsRecord` (`dns-record-<stack>`):** Registro DNS principal do ambiente (`dev.nicolaspitz.dev` / `prod.nicolaspitz.dev` ou `@` para domínio raiz) com proxy da Cloudflare ativo (`proxied=True`).
2. **`cloudflare.DnsRecord` (`dns-wildcard-<stack>`):** Registro DNS Wildcard (`*.dev.nicolaspitz.dev` / `*.prod.nicolaspitz.dev` ou `*`) para permitir subdomínios dinâmicos por usuário (`<username>.nicolaspitz.dev`, conforme **RN2**).
3. **`cloudflare.R2Bucket` (`r2-avatars-<stack>`):** Bucket do Cloudflare R2 (`guestbook-avatars-dev` / `guestbook-avatars-prod`) para armazenar fotos de perfil e assets de estilização (**RF3**).
4. **`command.local.Command` (`r2-cleaner-<stack>`, `depends_on=[avatars_bucket]`):** Hook de limpeza executado automaticamente no `pulumi destroy` para esvaziar todos os objetos do bucket R2 via API REST v4 da Cloudflare **antes** de deletar o bucket (evitando erro `HTTP 409 / Code 10008: Bucket is not empty`).
5. **`cloudflare.PagesProject` (`pages-frontend-<stack>`):** Projeto do Cloudflare Pages (`mineboard-guestbook-dev` / `mineboard-guestbook-prod`) para hospedar o frontend estático compilado de `/frontend/dist`.
6. **`command.local.Command` (`worker-deploy-<stack>`, `depends_on=[avatars_bucket]`):** Publica o Cloudflare Worker (`wrangler deploy`) e sincroniza secrets (`wrangler secret bulk`) em `create`/`update` (in-place, sem downtime), e remove o Worker script + secrets via API da Cloudflare (`DELETE /workers/scripts/<name>?force=true`) em `pulumi destroy`.
7. **`command.local.Command` (`pages-deploy-<stack>`, `depends_on=[pages_project]`):** Executa o build Vite (`npm run build`) e publica `/frontend/dist` no Cloudflare Pages em `create`/`update`, e purga deployments históricos via API antes do `PagesProject` ser deletado no `pulumi destroy`.
8. **`cloudflare.WorkersRoute` (`worker-route-<stack>` e `worker-wildcard-route-<stack>`, `depends_on=[worker_deploy]`):** Roteamento de borda conectando o domínio e os subdomínios wildcard ao Worker correspondente.

> **Ordem garantida pelo grafo de dependências:**
> - **`pulumi up`:** `R2Bucket` → `worker-deploy` → `WorkersRoute`; em paralelo `PagesProject` → `pages-deploy` e `DnsRecord`.
> - **`pulumi destroy`:** `WorkersRoute` → `worker-deploy` (deleta Worker/secrets) → `r2-cleaner` (esvazia R2) → `R2Bucket`; em paralelo `pages-deploy` (purga deployments) → `PagesProject` e `DnsRecord`.

## Scripts e Testes
- [`scripts/cf_lifecycle.py`](scripts/cf_lifecycle.py): CLI Python (apenas stdlib) com subcomandos idempotentes (`noop`, `empty-r2`, `deploy-worker`, `delete-worker`, `deploy-pages`, `purge-pages`).
- [`tests/test_cf_lifecycle.py`](tests/test_cf_lifecycle.py): Testes unitários (`unittest`) cobrindo paginação de limpeza do R2, preservação de `/` nas chaves, deleção forçada do Worker, purga de deployments do Pages e deploy/secrets.

## Comandos Principais
```bash
# Validar sintaxe Python e testes dos hooks (executado no CI)
python3 -m py_compile pulumi-prj/__main__.py pulumi-prj/scripts/cf_lifecycle.py
python3 -m unittest discover -s pulumi-prj/tests -v

# Visualizar mudanças planejadas na stack dev
cd pulumi-prj && uv run pulumi preview --stack dev

# Aplicar infraestrutura + deploy completo na stack dev
cd pulumi-prj && uv run pulumi up --stack dev

# Destruir infraestrutura + Worker + objetos R2 + Pages na stack dev
cd pulumi-prj && uv run pulumi destroy --stack dev
```
