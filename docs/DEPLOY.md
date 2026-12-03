# Guia de Implantação (Deploy Independente / Fork)

Este documento descreve como qualquer pessoa (como o professor ou avaliador) pode implantar sua própria instância completa do **MineBoard (GuestBook)** na sua conta da **Cloudflare** e no **MongoDB Atlas**, seja via **GitHub Actions (CI/CD)** ou via linha de comando local.

---

## 1. Pré-requisitos

1. **Conta na Cloudflare** com um domínio próprio ativo na zona DNS (ex.: `meudominio.dev`).
   - Gere um **API Token** em *My Profile → API Tokens → Create Custom Token* com as permissões:
     - `Account → Workers R2 Storage: Edit`
     - `Account → Workers Scripts: Edit`
     - `Account → Cloudflare Pages: Edit`
     - `Zone → DNS: Edit`
     - `Zone → Workers Routes: Edit`
   - Anote o **Account ID** e o **Zone ID** na página inicial do domínio na Cloudflare.
2. **Cluster gratuito no MongoDB Atlas** (`M0 Free`):
   - Crie um usuário de banco e libere acesso de rede (`0.0.0.0/0` em *Network Access*, pois os IPs de saída do Cloudflare Workers são dinâmicos).
   - Copie a string de conexão (`mongodb+srv://usuario:senha@cluster...`).
3. **Conta gratuita no Pulumi Cloud** ([app.pulumi.com](https://app.pulumi.com)):
   - Gere um **Access Token** em *Settings → Access Tokens*.
4. *(Opcional)* **Resend API Key** (para envio real de emails) e credenciais **OAuth 2.0 Google**. Se omitidos, o sistema funciona normalmente e simula o envio de emails nos logs.

---

## 2. Implantação Automática via GitHub Actions (Recomendado)

1. Faça um **Fork** deste repositório no GitHub.
2. No seu fork, acesse **Settings → Secrets and variables → Actions**.
3. Na aba **Secrets**, cadastre:

| Secret | Obrigatório? | Descrição |
|---|:---:|---|
| `CLOUDFLARE_API_TOKEN` | **Sim** | Token de API da Cloudflare com permissões de Workers, Pages, R2 e DNS |
| `CLOUDFLARE_ACCOUNT_ID` | **Sim** | ID da sua conta Cloudflare |
| `CLOUDFLARE_ZONE_ID` | **Sim** | ID da zona DNS do seu domínio na Cloudflare |
| `PULUMI_ACCESS_TOKEN` | **Sim** | Token do Pulumi Cloud para provisionar DNS, Wildcard DNS, R2 e Pages |
| `MONGODB_URI` | **Sim** | String de conexão `mongodb+srv://...` do seu cluster MongoDB Atlas |
| `RESEND_API_KEY` | Opcional | Chave da API do Resend para notificações e recuperação de senha |
| `GOOGLE_CLIENT_ID` | Opcional | Client ID do Google OAuth 2.0 |
| `GOOGLE_CLIENT_SECRET` | Opcional | Client Secret do Google OAuth 2.0 |
| `SETUP_TOKEN` | Opcional | Token administrativo para proteger `/api/setup/indexes` e `/api/setup/seed` |

4. Na aba **Variables** (Repository Variables), cadastre para usar seu próprio domínio:

| Variável | Exemplo | Default (se omitido) | Descrição |
|---|---|---|---|
| `ROOT_DOMAIN` | `meudominio.dev` | `nicolaspitz.dev` | Domínio raiz gerenciado na Cloudflare |
| `DEV_SUBDOMAIN` | `dev` | `dev` | Subdomínio da stack `dev` (`dev.meudominio.dev`) |
| `PROD_SUBDOMAIN` | `@` ou `prod` | `prod` | Subdomínio da stack `prod` (`@` = domínio raiz) |
| `PAGES_PROJECT_PREFIX` | `mineboard-prof` | `mineboard-guestbook` | Prefixo único do projeto Cloudflare Pages (deve ser globalmente único na Cloudflare) |
| `EMAIL_FROM` | `MineBoard <noreply@meudominio.dev>` | `MineBoard <noreply@nicolaspitz.dev>` | Remetente usado pelo Resend (o domínio precisa estar verificado no Resend) |

5. **Disparar Deploy, Rollback ou Destroy:**
   - **Automático:** Qualquer `push` na branch `dev` publica o ambiente `dev`, e qualquer `push` na `main` publica `prod`.
   - **Manual:** Vá na aba **Actions → CD — Deploy, Rollback & Destroy Cloudflare**, clique em **Run workflow**, e escolha:
     - `action`:
       - `deploy`: captura snapshot pré-deploy, sobe infraestrutura + Worker + Pages via Pulumi (`pulumi-command`) e executa *health check* (`GET /health` + frontend).
       - `rollback`: reverte manualmente o Worker (`wrangler rollback`) e o Cloudflare Pages (`POST .../rollback`) para a versão estável imediatamente anterior.
       - `destroy`: derruba 100% da stack na ordem reversa via `pulumi destroy`.
     - `environment`: `dev` ou `prod`

---

## 3. Reversibilidade Total e Rollback Automático

Todo o ciclo de vida da aplicação é rastreado e reversível:

- **Reversibilidade no Pulumi (`pulumi-command`):** além de DNS, Wildcard DNS, Rotas, Bucket R2 e Projeto Pages, o [`pulumi-prj/__main__.py`](../pulumi-prj/__main__.py) também gerencia via `command.local.Command` e [`pulumi-prj/scripts/cf_lifecycle.py`](../pulumi-prj/scripts/cf_lifecycle.py):
  - **Deploy e remoção do Worker:** no `pulumi destroy`, as `WorkersRoute` são removidas antes do Worker script + secrets (`DELETE /workers/scripts/<name>?force=true`).
  - **Limpeza do Bucket R2:** um hook dependente do `R2Bucket` esvazia todos os objetos do bucket via API REST da Cloudflare antes da exclusão do bucket, evitando o erro `HTTP 409 / Code 10008 (Bucket is not empty)`.
  - **Build/Deploy e purga do Pages:** no `pulumi destroy`, deployments históricos são purgados via API antes da exclusão do `PagesProject`, evitando bloqueios por excesso de deployments.
- **Rollback automático em falhas de CD (`if: failure()`):**
  - Antes de iniciar o deploy, o pipeline salva um snapshot com o `version_id` ativo do Worker e o `deployment_id` ativo de produção do Pages.
  - Após o `pulumi up`, o pipeline executa um *health check* em `GET /health` e na página inicial do frontend.
  - Se qualquer etapa ou o *health check* falhar:
    - **Ambiente já existente:** o workflow reverte automaticamente o Worker (`wrangler rollback <version_id> --yes`) e o Pages (`POST .../deployments/<id>/rollback`) para o snapshot anterior.
    - **Ambiente novo (provisionamento inicial falho):** o workflow executa `pulumi destroy --yes` para não deixar recursos parciais órfãos na conta Cloudflare.

---

## 4. Implantação Manual via Terminal (Local)

Caso prefira subir diretamente da sua máquina (um único `pulumi up` provisiona infra + backend + frontend, e um único `pulumi destroy` reverte tudo):

```bash
# 1. Exporte suas credenciais
export CLOUDFLARE_API_TOKEN="seu_token_cloudflare"
export CLOUDFLARE_ACCOUNT_ID="seu_account_id"
export CLOUDFLARE_ZONE_ID="seu_zone_id"
export ROOT_DOMAIN="meudominio.dev"
export SUBDOMAIN="dev"
export PAGES_PROJECT_NAME="mineboard-meu-projeto-dev"
export MONGODB_URI="mongodb+srv://usuario:senha@cluster..."

# 2. Provisionar infra + publicar Worker (com secrets) + buildar e publicar Pages via Pulumi
cd pulumi-prj
uv sync
uv run pulumi login
uv run pulumi stack select --create dev
uv run pulumi up --stack dev --yes
```

Para destruir 100% da infraestrutura e dos artefatos provisionados depois dos testes (incluindo Worker, secrets, objetos no R2 e deployments do Pages):

```bash
cd pulumi-prj && uv run pulumi destroy --stack dev --yes
```
