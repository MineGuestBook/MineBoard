import hashlib
import os
from pathlib import Path

import pulumi
import pulumi_cloudflare as cloudflare
import pulumi_command as command

PROJECT_DIR = Path(__file__).resolve().parent
REPO_ROOT = PROJECT_DIR.parent

WORKER_SECRET_KEYS = (
    "MONGODB_URI",
    "RESEND_API_KEY",
    "GOOGLE_CLIENT_ID",
    "GOOGLE_CLIENT_SECRET",
    "SETUP_TOKEN",
)


def compute_dir_hash(base_dir: Path, *, ignore_dirs: set[str], ignore_files: set[str]) -> str:
    """Computes a deterministic SHA-256 hash over source files so Pulumi detects code updates."""
    if not base_dir.exists():
        return "missing"

    digest = hashlib.sha256()
    for root, dirs, files in os.walk(base_dir):
        dirs[:] = sorted(d for d in dirs if d not in ignore_dirs)
        for filename in sorted(files):
            if filename in ignore_files:
                continue
            file_path = Path(root) / filename
            rel_path = file_path.relative_to(base_dir).as_posix()
            digest.update(rel_path.encode("utf-8"))
            digest.update(b"\0")
            try:
                digest.update(file_path.read_bytes())
            except OSError:
                continue
            digest.update(b"\0")
    return digest.hexdigest()[:16]


def compute_secrets_fingerprint() -> str:
    """Computes a non-reversible fingerprint of present secret env vars without storing values in state."""
    digest = hashlib.sha256()
    present = []
    for key in WORKER_SECRET_KEYS:
        val = os.getenv(key)
        if val:
            present.append(key)
            digest.update(f"{key}={val}\n".encode("utf-8"))
    if not present:
        return "none"
    return digest.hexdigest()[:16]


# Carrega as configuracoes da stack ativa (dev ou prod), permitindo override via variaveis de ambiente no CI/CD
config = pulumi.Config()
account_id = os.getenv("CLOUDFLARE_ACCOUNT_ID") or config.require("accountId")
zone_id = os.getenv("CLOUDFLARE_ZONE_ID") or config.require("zoneId")
domain = os.getenv("ROOT_DOMAIN") or config.get("domain") or "nicolaspitz.dev"
current_stack = pulumi.get_stack()
default_subdomain = "prod" if current_stack == "prod" else "dev"
subdomain = os.getenv("SUBDOMAIN") or config.get("subdomain") or default_subdomain
worker_script = os.getenv("WORKER_SCRIPT") or config.get("workerScript") or f"guestbook-backend-{current_stack}"
r2_bucket_name = os.getenv("R2_BUCKET_NAME") or config.get("r2BucketName") or f"guestbook-avatars-{current_stack}"
pages_project_name = os.getenv("PAGES_PROJECT_NAME") or config.get("pagesProjectName") or f"mineboard-guestbook-{current_stack}"
production_branch = "main" if current_stack == "prod" else "dev"

# Suporta tanto dominio raiz (subdomain="@") quanto subdominio dedicado (ex: dev.nicolaspitz.dev)
is_root_domain = subdomain in ("@", "")
base_dns_name = "@" if is_root_domain else subdomain
wildcard_dns_name = "*" if is_root_domain else f"*.{subdomain}"
base_host = domain if is_root_domain else f"{subdomain}.{domain}"
app_url = f"https://{base_host}"
pages_origin = os.getenv("PAGES_ORIGIN_HOST") or config.get("pagesOriginHost") or f"https://{pages_project_name}.pages.dev"
email_from = os.getenv("EMAIL_FROM") or config.get("emailFrom") or ""
manage_deployments = (
    os.getenv("PULUMI_MANAGE_DEPLOYMENTS") or config.get("manageDeployments") or "true"
).strip().lower() not in ("false", "0", "no")

backend_hash = compute_dir_hash(
    REPO_ROOT / "backend",
    ignore_dirs={"node_modules", ".wrangler", "dist", "test", "scripts"},
    ignore_files={".dev.vars", ".secrets.json"},
)
frontend_hash = compute_dir_hash(
    REPO_ROOT / "frontend",
    ignore_dirs={"node_modules", "dist"},
    ignore_files=set(),
)
secrets_fingerprint = compute_secrets_fingerprint()

# 1. Registro DNS principal do ambiente
dns_record = cloudflare.DnsRecord(
    f"dns-record-{current_stack}",
    zone_id=zone_id,
    name=base_dns_name,
    content="192.0.2.1",
    type="A",
    ttl=1,
    proxied=True,
    comment=f"GuestBook DNS Base - Stack {current_stack}",
)

# 2. Registro DNS Wildcard para subdominios de perfis de usuarios (RN2)
wildcard_dns_record = cloudflare.DnsRecord(
    f"dns-wildcard-{current_stack}",
    zone_id=zone_id,
    name=wildcard_dns_name,
    content="192.0.2.1",
    type="A",
    ttl=1,
    proxied=True,
    comment=f"GuestBook Wildcard Subdomains (RN2) - Stack {current_stack}",
)

# 3. Bucket Cloudflare R2 para armazenamento de avatares e assets de estilizacao (RF3)
avatars_bucket = cloudflare.R2Bucket(
    f"r2-avatars-{current_stack}",
    account_id=account_id,
    name=r2_bucket_name,
)

# 3b. Hook de limpeza do R2: depende do bucket para que no `pulumi destroy` todos os objetos
#     sejam removidos via API da Cloudflare ANTES do Pulumi tentar deletar o bucket (evita HTTP 409).
r2_cleaner = command.local.Command(
    f"r2-cleaner-{current_stack}",
    create="python scripts/cf_lifecycle.py noop --label r2-cleaner",
    update="python scripts/cf_lifecycle.py noop --label r2-cleaner",
    delete=f"python scripts/cf_lifecycle.py empty-r2 --account-id {account_id} --bucket-name {r2_bucket_name}",
    add_previous_output_in_env=False,
    opts=pulumi.ResourceOptions(depends_on=[avatars_bucket]),
)

# 4. Projeto Cloudflare Pages para hospedar o frontend estatico (Vite + TS)
pages_project = cloudflare.PagesProject(
    f"pages-frontend-{current_stack}",
    account_id=account_id,
    name=pages_project_name,
    production_branch=production_branch,
)

worker_route_deps: list[pulumi.Resource] = []

if manage_deployments:
    # 5. Deploy do Cloudflare Worker (backend) e sincronizacao de secrets rastreados pelo Pulumi.
    #    - Em `create`/`update`: executa in-place sem chamar `delete` (zero downtime).
    #    - Em `pulumi destroy`: remove o script do Worker (e secrets) via API antes do bucket R2.
    worker_deploy = command.local.Command(
        f"worker-deploy-{current_stack}",
        create="python scripts/cf_lifecycle.py deploy-worker",
        update="python scripts/cf_lifecycle.py deploy-worker",
        delete=f"python scripts/cf_lifecycle.py delete-worker --account-id {account_id} --worker-name {worker_script}",
        environment={
            "TARGET_ENV": current_stack,
            "ROOT_DOMAIN": domain,
            "APP_URL": app_url,
            "PAGES_ORIGIN": pages_origin,
            "EMAIL_FROM": email_from,
            "BACKEND_HASH": backend_hash,
            "SECRETS_FINGERPRINT": secrets_fingerprint,
        },
        add_previous_output_in_env=False,
        opts=pulumi.ResourceOptions(depends_on=[avatars_bucket]),
    )
    worker_route_deps.append(worker_deploy)

    # 6. Build e Deploy do Frontend no Cloudflare Pages rastreados pelo Pulumi.
    #    - Em `pulumi destroy`: purga deployments historicos antes do PagesProject ser removido.
    pages_deploy = command.local.Command(
        f"pages-deploy-{current_stack}",
        create="python scripts/cf_lifecycle.py deploy-pages",
        update="python scripts/cf_lifecycle.py deploy-pages",
        delete=f"python scripts/cf_lifecycle.py purge-pages --account-id {account_id} --project-name {pages_project_name}",
        environment={
            "PAGES_PROJECT_NAME": pages_project_name,
            "PRODUCTION_BRANCH": production_branch,
            "ROOT_DOMAIN": domain,
            "FRONTEND_HASH": frontend_hash,
        },
        add_previous_output_in_env=False,
        opts=pulumi.ResourceOptions(depends_on=[pages_project]),
    )

worker_route_opts = pulumi.ResourceOptions(depends_on=worker_route_deps) if worker_route_deps else None

# 7. Rota do Cloudflare Worker para o dominio principal da stack
worker_route = cloudflare.WorkersRoute(
    f"worker-route-{current_stack}",
    zone_id=zone_id,
    pattern=f"{base_host}/*",
    script=worker_script,
    opts=worker_route_opts,
)

# 8. Rota Wildcard do Cloudflare Worker para capturar subdominios de usuarios (<username>.<base_host>/*)
wildcard_worker_route = cloudflare.WorkersRoute(
    f"worker-wildcard-route-{current_stack}",
    zone_id=zone_id,
    pattern=f"*.{base_host}/*",
    script=worker_script,
    opts=worker_route_opts,
)

# Outputs exportados no terminal
pulumi.export("stack", current_stack)
pulumi.export("zone_id", zone_id)
pulumi.export("record_name", dns_record.name)
pulumi.export("wildcard_record_name", wildcard_dns_record.name)
pulumi.export("worker_script", worker_script)
pulumi.export("worker_route_pattern", worker_route.pattern)
pulumi.export("wildcard_route_pattern", wildcard_worker_route.pattern)
pulumi.export("r2_bucket_name", avatars_bucket.name)
pulumi.export("pages_project_name", pages_project.name)
pulumi.export("app_url", app_url)
pulumi.export("pages_origin", pages_origin)
pulumi.export("backend_hash", backend_hash)
pulumi.export("frontend_hash", frontend_hash)
pulumi.export("managed_deployments", manage_deployments)
