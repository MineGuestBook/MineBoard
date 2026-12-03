#!/usr/bin/env python3
"""Cloudflare lifecycle helpers invoked by Pulumi (`pulumi-command`) and CI/CD.

Provides idempotent create/update/delete operations for resources whose runtime
artifacts live outside Pulumi's native Cloudflare provider:
  - Cloudflare Worker script deployment, secret sync, and deletion
  - Cloudflare R2 bucket emptying prior to R2Bucket deletion
  - Cloudflare Pages build/deploy and deployment purging prior to PagesProject deletion
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

CLOUDFLARE_API_BASE = "https://api.cloudflare.com/client/v4"
WORKER_SECRET_KEYS = (
    "MONGODB_URI",
    "RESEND_API_KEY",
    "GOOGLE_CLIENT_ID",
    "GOOGLE_CLIENT_SECRET",
    "SETUP_TOKEN",
)


class CloudflareApiError(RuntimeError):
    """Raised when a Cloudflare API call fails unexpectedly."""

    def __init__(self, status: int, message: str, payload: Any = None) -> None:
        super().__init__(f"Cloudflare API HTTP {status}: {message}")
        self.status = status
        self.payload = payload


def _require_api_token() -> str:
    token = os.getenv("CLOUDFLARE_API_TOKEN", "").strip()
    if not token:
        raise RuntimeError("CLOUDFLARE_API_TOKEN nao configurado no ambiente.")
    return token


def cf_api_request(
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
    allow_404: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Executes an authenticated request against the Cloudflare REST API v4."""
    auth_token = token or _require_api_token()
    url = f"{CLOUDFLARE_API_BASE}{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {
        "Authorization": f"Bearer {auth_token}",
        "Content-Type": "application/json",
    }
    req = urllib.request.Request(url, data=data, headers=headers, method=method)

    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            payload = json.loads(raw) if raw.strip() else {}
            if isinstance(payload, dict) and payload.get("success") is False:
                errors = payload.get("errors") or []
                raise CloudflareApiError(resp.status, json.dumps(errors), payload)
            return resp.status, payload if isinstance(payload, dict) else {"result": payload}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            payload = {"raw": raw}
        if allow_404 and exc.code == 404:
            return 404, payload if isinstance(payload, dict) else {}
        raise CloudflareApiError(exc.code, raw or str(exc), payload) from exc


def _resolve_repo_root() -> Path:
    # scripts/cf_lifecycle.py -> pulumi-prj/ -> repo root
    return Path(__file__).resolve().parent.parent.parent


def _resolve_cmd(binary: str) -> str:
    """Resolves npm/npx across POSIX and Windows environments."""
    if os.name == "nt":
        for candidate in (f"{binary}.cmd", f"{binary}.exe", binary):
            found = shutil.which(candidate)
            if found:
                return found
    return shutil.which(binary) or binary


def _run_subprocess(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
) -> None:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    print(f"[cf_lifecycle] ({cwd}) $ {' '.join(cmd)}", flush=True)
    subprocess.run(cmd, cwd=str(cwd), env=merged_env, check=True)


def _ensure_node_modules(project_dir: Path) -> None:
    if not (project_dir / "node_modules").exists():
        _run_subprocess([_resolve_cmd("npm"), "ci"], cwd=project_dir)


def _wrangler_cmd(backend_dir: Path) -> list[str]:
    local_bin = backend_dir / "node_modules" / ".bin" / (
        "wrangler.cmd" if os.name == "nt" else "wrangler"
    )
    if local_bin.exists():
        return [str(local_bin)]
    return [_resolve_cmd("npx"), "--yes", "wrangler"]


def cmd_noop(args: argparse.Namespace) -> int:
    print(f"[cf_lifecycle] noop ({args.label})", flush=True)
    return 0


def cmd_empty_r2(args: argparse.Namespace) -> int:
    """Deletes all objects inside a Cloudflare R2 bucket via REST API v4."""
    account_id = args.account_id
    bucket_name = args.bucket_name
    token = _require_api_token()

    total_deleted = 0
    cursor: str | None = None
    seen_cursors: set[str] = set()

    for _ in range(1000):
        query = "?limit=1000"
        if cursor:
            query += f"&cursor={urllib.parse.quote(cursor, safe='')}"
        status, payload = cf_api_request(
            "GET",
            f"/accounts/{account_id}/r2/buckets/{bucket_name}/objects{query}",
            token=token,
            allow_404=True,
        )
        if status == 404:
            print(
                f"[cf_lifecycle] Bucket R2 '{bucket_name}' nao encontrado (ja removido).",
                flush=True,
            )
            return 0

        objects = payload.get("result") or []
        if not isinstance(objects, list) or not objects:
            break

        for obj in objects:
            key = obj.get("key") if isinstance(obj, dict) else None
            if not key:
                continue
            # Cloudflare R2 REST API exige que '/' na chave nao seja percent-encoded.
            quoted_key = urllib.parse.quote(str(key), safe="/")
            cf_api_request(
                "DELETE",
                f"/accounts/{account_id}/r2/buckets/{bucket_name}/objects/{quoted_key}",
                token=token,
                allow_404=True,
            )
            total_deleted += 1

        result_info = payload.get("result_info") or {}
        next_cursor = result_info.get("cursor") if isinstance(result_info, dict) else None
        if not next_cursor or next_cursor in seen_cursors:
            break
        seen_cursors.add(next_cursor)
        cursor = str(next_cursor)

    print(
        f"[cf_lifecycle] Bucket R2 '{bucket_name}' esvaziado ({total_deleted} objeto(s) removido(s)).",
        flush=True,
    )
    return 0


def cmd_deploy_worker(args: argparse.Namespace) -> int:
    """Deploys the Cloudflare Worker via Wrangler and syncs non-empty secrets."""
    target_env = args.env or os.getenv("TARGET_ENV", "dev")
    root_domain = args.root_domain or os.getenv("ROOT_DOMAIN", "nicolaspitz.dev")
    app_url = args.app_url or os.getenv("APP_URL", "")
    pages_origin = args.pages_origin or os.getenv("PAGES_ORIGIN", "")
    email_from = args.email_from if args.email_from is not None else os.getenv("EMAIL_FROM", "")

    if not app_url or not pages_origin:
        raise RuntimeError("APP_URL e PAGES_ORIGIN sao obrigatorios para deploy-worker.")

    backend_dir = Path(args.backend_dir).resolve() if args.backend_dir else _resolve_repo_root() / "backend"
    _ensure_node_modules(backend_dir)

    wrangler = _wrangler_cmd(backend_dir)
    deploy_cmd = [
        *wrangler,
        "deploy",
        "--env",
        target_env,
        "--var",
        f"ROOT_DOMAIN:{root_domain}",
        "--var",
        f"APP_URL:{app_url}",
        "--var",
        f"PAGES_ORIGIN:{pages_origin}",
    ]
    if email_from:
        deploy_cmd.extend(["--var", f"EMAIL_FROM:{email_from}"])

    _run_subprocess(deploy_cmd, cwd=backend_dir)

    secrets = {k: os.environ[k] for k in WORKER_SECRET_KEYS if os.getenv(k)}
    if secrets:
        print(
            f"[cf_lifecycle] Sincronizando secrets do Worker ({target_env}): {', '.join(secrets.keys())}",
            flush=True,
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            secrets_file = Path(tmpdir) / "secrets.json"
            secrets_file.write_text(json.dumps(secrets), encoding="utf-8")
            _run_subprocess(
                [*wrangler, "secret", "bulk", str(secrets_file), "--env", target_env],
                cwd=backend_dir,
            )

    return 0


def cmd_delete_worker(args: argparse.Namespace) -> int:
    """Deletes a Cloudflare Worker script (and its secrets) via REST API v4."""
    account_id = args.account_id
    worker_name = args.worker_name
    token = _require_api_token()

    status, _ = cf_api_request(
        "DELETE",
        f"/accounts/{account_id}/workers/scripts/{urllib.parse.quote(worker_name, safe='')}?force=true",
        token=token,
        allow_404=True,
    )
    if status == 404:
        print(
            f"[cf_lifecycle] Worker '{worker_name}' nao encontrado (ja removido).",
            flush=True,
        )
    else:
        print(f"[cf_lifecycle] Worker '{worker_name}' removido com sucesso.", flush=True)
    return 0


def cmd_deploy_pages(args: argparse.Namespace) -> int:
    """Builds the Vite frontend and deploys static assets to Cloudflare Pages."""
    project_name = args.project_name or os.getenv("PAGES_PROJECT_NAME", "")
    branch = args.branch or os.getenv("PRODUCTION_BRANCH", "dev")
    root_domain = args.root_domain or os.getenv("ROOT_DOMAIN", "nicolaspitz.dev")

    if not project_name:
        raise RuntimeError("PAGES_PROJECT_NAME e obrigatorio para deploy-pages.")

    repo_root = _resolve_repo_root()
    frontend_dir = Path(args.frontend_dir).resolve() if args.frontend_dir else repo_root / "frontend"
    backend_dir = Path(args.backend_dir).resolve() if args.backend_dir else repo_root / "backend"

    _ensure_node_modules(frontend_dir)
    _run_subprocess(
        [_resolve_cmd("npm"), "run", "build"],
        cwd=frontend_dir,
        env={"VITE_ROOT_DOMAIN": root_domain},
    )

    wrangler = _wrangler_cmd(backend_dir)
    _run_subprocess(
        [
            *wrangler,
            "pages",
            "deploy",
            "dist",
            "--project-name",
            project_name,
            "--branch",
            branch,
            "--commit-dirty=true",
        ],
        cwd=frontend_dir,
    )
    return 0


def cmd_purge_pages(args: argparse.Namespace) -> int:
    """Purges historical deployments of a Cloudflare Pages project before deletion."""
    account_id = args.account_id
    project_name = args.project_name
    token = _require_api_token()
    encoded_project = urllib.parse.quote(project_name, safe="")

    deleted = 0
    skipped_active: set[str] = set()
    page = 1

    for _ in range(200):
        status, payload = cf_api_request(
            "GET",
            f"/accounts/{account_id}/pages/projects/{encoded_project}/deployments?per_page=25&page={page}",
            token=token,
            allow_404=True,
        )
        if status == 404:
            print(
                f"[cf_lifecycle] Projeto Pages '{project_name}' nao encontrado (ja removido).",
                flush=True,
            )
            return 0

        deployments = payload.get("result") or []
        if not isinstance(deployments, list) or not deployments:
            break

        progressed = False
        for dep in deployments:
            dep_id = dep.get("id") if isinstance(dep, dict) else None
            if not dep_id or dep_id in skipped_active:
                continue
            try:
                cf_api_request(
                    "DELETE",
                    f"/accounts/{account_id}/pages/projects/{encoded_project}/deployments/{dep_id}?force=true",
                    token=token,
                    allow_404=True,
                )
                deleted += 1
                progressed = True
            except CloudflareApiError as exc:
                # A Cloudflare impede deletar individualmente o ultimo deployment ativo de producao;
                # ele sera removido automaticamente quando o Pulumi deletar o PagesProject logo em seguida.
                if exc.status in (400, 409):
                    skipped_active.add(str(dep_id))
                    continue
                raise

        if progressed:
            # Como itens foram removidos, reconsulta a partir da pagina 1 para nao pular registros.
            page = 1
        else:
            result_info = payload.get("result_info") or {}
            total_pages = result_info.get("total_pages") if isinstance(result_info, dict) else None
            if isinstance(total_pages, int) and page < total_pages:
                page += 1
            else:
                break

    print(
        f"[cf_lifecycle] Deployments historicos do Pages '{project_name}' limpos "
        f"({deleted} removido(s), {len(skipped_active)} ativo(s) delegado(s) ao PagesProject destroy).",
        flush=True,
    )
    return 0


def _extract_worker_deployments(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalizes Cloudflare Worker deployments response across list and envelope shapes."""
    result = payload.get("result")
    if isinstance(result, list):
        return [item for item in result if isinstance(item, dict)]
    if isinstance(result, dict):
        items = result.get("deployments") or result.get("items") or []
        if isinstance(items, list):
            return [item for item in items if isinstance(item, dict)]
    return []


def _extract_version_id(deployment: dict[str, Any]) -> str | None:
    versions = deployment.get("versions")
    if isinstance(versions, list) and versions:
        first = versions[0]
        if isinstance(first, dict) and first.get("version_id"):
            return str(first["version_id"])
    return None


def _get_worker_deployments(account_id: str, worker_name: str, token: str) -> list[dict[str, Any]]:
    encoded_worker = urllib.parse.quote(worker_name, safe="")
    status, payload = cf_api_request(
        "GET",
        f"/accounts/{account_id}/workers/scripts/{encoded_worker}/deployments",
        token=token,
        allow_404=True,
    )
    if status == 404:
        return []
    return _extract_worker_deployments(payload)


def _get_pages_production_deployments(account_id: str, project_name: str, token: str) -> list[dict[str, Any]]:
    encoded_project = urllib.parse.quote(project_name, safe="")
    status, payload = cf_api_request(
        "GET",
        f"/accounts/{account_id}/pages/projects/{encoded_project}/deployments?env=production&per_page=10",
        token=token,
        allow_404=True,
    )
    if status == 404:
        return []
    result = payload.get("result") or []
    return [item for item in result if isinstance(item, dict)]


def cmd_snapshot(args: argparse.Namespace) -> int:
    """Captures active Worker version and Pages production deployment prior to a deploy."""
    token = _require_api_token()
    worker_deployments = _get_worker_deployments(args.account_id, args.worker_name, token)
    pages_deployments = _get_pages_production_deployments(args.account_id, args.project_name, token)

    worker_version_id = _extract_version_id(worker_deployments[0]) if worker_deployments else None
    pages_deployment_id: str | None = None
    for dep in pages_deployments:
        stage = dep.get("latest_stage") if isinstance(dep.get("latest_stage"), dict) else {}
        if stage.get("status") in (None, "success") and dep.get("id"):
            pages_deployment_id = str(dep["id"])
            break

    snapshot = {
        "target_env": args.env,
        "account_id": args.account_id,
        "worker_name": args.worker_name,
        "project_name": args.project_name,
        "had_existing_env": bool(worker_version_id or pages_deployment_id),
        "prev_worker_version_id": worker_version_id,
        "prev_pages_deployment_id": pages_deployment_id,
    }

    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(snapshot, indent=2), encoding="utf-8")
    print(
        f"[cf_lifecycle] Snapshot salvo em {output_path}: "
        f"had_existing_env={snapshot['had_existing_env']}, "
        f"worker_version={worker_version_id or 'none'}, "
        f"pages_deployment={pages_deployment_id or 'none'}",
        flush=True,
    )
    return 0


def _http_get(url: str, *, timeout: float = 15.0) -> tuple[int, str]:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "MineBoard-CD-Healthcheck/1.0"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return resp.status, body
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return exc.code, body


def cmd_healthcheck(args: argparse.Namespace) -> int:
    """Validates backend /health JSON and frontend availability after deploy."""
    health_url = f"{args.app_url.rstrip('/')}/health"
    frontend_url = f"{(args.pages_origin or args.app_url).rstrip('/')}/"
    retries = max(1, int(args.retries))
    delay = max(0.0, float(args.delay))

    last_error = ""
    for attempt in range(1, retries + 1):
        try:
            status, body = _http_get(health_url)
            if status != 200:
                raise RuntimeError(f"GET {health_url} retornou HTTP {status}")
            data = json.loads(body)
            if not isinstance(data, dict) or data.get("status") != "ok":
                raise RuntimeError(f"GET {health_url} payload inesperado: {body[:200]}")

            fe_status, fe_body = _http_get(frontend_url)
            if fe_status != 200 or not fe_body.strip():
                raise RuntimeError(f"GET {frontend_url} retornou HTTP {fe_status}")

            print(
                f"[cf_lifecycle] Health check OK na tentativa {attempt}/{retries} "
                f"({health_url} -> status=ok, {frontend_url} -> HTTP 200).",
                flush=True,
            )
            return 0
        except Exception as exc:
            last_error = str(exc)
            print(
                f"[cf_lifecycle] Health check tentativa {attempt}/{retries} falhou: {last_error}",
                flush=True,
            )
            if attempt < retries and delay > 0:
                time.sleep(delay)

    print(f"[cf_lifecycle] Health check falhou apos {retries} tentativa(s): {last_error}", file=sys.stderr)
    return 1


def _rollback_pages_deployment(account_id: str, project_name: str, deployment_id: str, token: str) -> None:
    encoded_project = urllib.parse.quote(project_name, safe="")
    encoded_dep = urllib.parse.quote(deployment_id, safe="")
    cf_api_request(
        "POST",
        f"/accounts/{account_id}/pages/projects/{encoded_project}/deployments/{encoded_dep}/rollback",
        token=token,
    )
    print(
        f"[cf_lifecycle] Cloudflare Pages '{project_name}' revertido para o deployment '{deployment_id}'.",
        flush=True,
    )


def cmd_rollback(args: argparse.Namespace) -> int:
    """Reverts Worker and Pages to previous healthy versions, or destroys failed initial stacks."""
    token = _require_api_token()
    repo_root = _resolve_repo_root()
    backend_dir = Path(args.backend_dir).resolve() if args.backend_dir else repo_root / "backend"
    pulumi_dir = Path(args.pulumi_dir).resolve() if args.pulumi_dir else repo_root / "pulumi-prj"

    snapshot: dict[str, Any] = {}
    if args.snapshot and Path(args.snapshot).exists():
        snapshot = json.loads(Path(args.snapshot).read_text(encoding="utf-8"))

    target_env = args.env or snapshot.get("target_env") or os.getenv("TARGET_ENV", "dev")
    account_id = args.account_id or snapshot.get("account_id") or os.getenv("CLOUDFLARE_ACCOUNT_ID", "")
    worker_name = args.worker_name or snapshot.get("worker_name") or f"guestbook-backend-{target_env}"
    project_name = args.project_name or snapshot.get("project_name") or f"mineboard-guestbook-{target_env}"
    reason = args.reason or f"CD rollback ({target_env})"

    had_existing_env = True if args.manual else bool(snapshot.get("had_existing_env", False))

    # Caso 1: Falha durante o provisionamento inicial de um ambiente novo -> destroi recursos parciais.
    if not had_existing_env and not args.manual:
        print(
            f"[cf_lifecycle] Ambiente '{target_env}' nao existia antes do deploy falho. "
            "Executando reversao completa dos recursos parciais...",
            flush=True,
        )
        if os.getenv("PULUMI_ACCESS_TOKEN"):
            _run_subprocess(
                [_resolve_cmd("uv"), "run", "pulumi", "destroy", "--stack", target_env, "--yes"],
                cwd=pulumi_dir,
            )
            return 0

        # Fallback sem Pulumi Cloud: remove Worker e purga Pages diretamente via API
        if account_id:
            cmd_delete_worker(argparse.Namespace(account_id=account_id, worker_name=worker_name))
            cmd_purge_pages(argparse.Namespace(account_id=account_id, project_name=project_name))
        return 0

    # Caso 2: Ambiente ja existia (ou rollback manual) -> reverte Worker e Pages para a versao anterior.
    errors: list[str] = []

    # 2a. Rollback do Worker via Wrangler
    prev_worker_version = snapshot.get("prev_worker_version_id")
    if args.manual and not prev_worker_version and account_id:
        deps = _get_worker_deployments(account_id, worker_name, token)
        if len(deps) >= 2:
            prev_worker_version = _extract_version_id(deps[1])

    if prev_worker_version or args.manual:
        try:
            _ensure_node_modules(backend_dir)
            wrangler = _wrangler_cmd(backend_dir)
            rb_cmd = [*wrangler, "rollback"]
            if prev_worker_version:
                rb_cmd.append(str(prev_worker_version))
            rb_cmd.extend(["--env", target_env, "--yes", "--message", reason])
            _run_subprocess(rb_cmd, cwd=backend_dir)
        except Exception as exc:
            errors.append(f"Worker rollback falhou: {exc}")
    else:
        print("[cf_lifecycle] Nenhuma versao anterior do Worker encontrada para rollback.", flush=True)

    # 2b. Rollback do Cloudflare Pages via API REST v4
    prev_pages_dep = snapshot.get("prev_pages_deployment_id")
    if args.manual and not prev_pages_dep and account_id:
        pages_deps = [
            d
            for d in _get_pages_production_deployments(account_id, project_name, token)
            if (d.get("latest_stage") or {}).get("status") in (None, "success") and d.get("id")
        ]
        if len(pages_deps) >= 2:
            prev_pages_dep = str(pages_deps[1]["id"])

    if prev_pages_dep and account_id:
        try:
            _rollback_pages_deployment(account_id, project_name, str(prev_pages_dep), token)
        except Exception as exc:
            errors.append(f"Pages rollback falhou: {exc}")
    else:
        print("[cf_lifecycle] Nenhum deployment anterior do Pages encontrado para rollback.", flush=True)

    if errors:
        for err in errors:
            print(f"[cf_lifecycle] ERRO: {err}", file=sys.stderr)
        return 1

    print(f"[cf_lifecycle] Rollback concluido com sucesso para o ambiente '{target_env}'.", flush=True)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Cloudflare lifecycle helpers for Pulumi and CD")
    sub = parser.add_subparsers(dest="command", required=True)

    p_noop = sub.add_parser("noop", help="No-op hook for delete-only Pulumi Command resources")
    p_noop.add_argument("--label", default="hook")
    p_noop.set_defaults(func=cmd_noop)

    p_r2 = sub.add_parser("empty-r2", help="Empty all objects in a Cloudflare R2 bucket")
    p_r2.add_argument("--account-id", required=True)
    p_r2.add_argument("--bucket-name", required=True)
    p_r2.set_defaults(func=cmd_empty_r2)

    p_w_dep = sub.add_parser("deploy-worker", help="Deploy Cloudflare Worker and sync secrets")
    p_w_dep.add_argument("--env", default=None)
    p_w_dep.add_argument("--root-domain", default=None)
    p_w_dep.add_argument("--app-url", default=None)
    p_w_dep.add_argument("--pages-origin", default=None)
    p_w_dep.add_argument("--email-from", default=None)
    p_w_dep.add_argument("--backend-dir", default=None)
    p_w_dep.set_defaults(func=cmd_deploy_worker)

    p_w_del = sub.add_parser("delete-worker", help="Delete Cloudflare Worker script via REST API")
    p_w_del.add_argument("--account-id", required=True)
    p_w_del.add_argument("--worker-name", required=True)
    p_w_del.set_defaults(func=cmd_delete_worker)

    p_p_dep = sub.add_parser("deploy-pages", help="Build and deploy frontend to Cloudflare Pages")
    p_p_dep.add_argument("--project-name", default=None)
    p_p_dep.add_argument("--branch", default=None)
    p_p_dep.add_argument("--root-domain", default=None)
    p_p_dep.add_argument("--frontend-dir", default=None)
    p_p_dep.add_argument("--backend-dir", default=None)
    p_p_dep.set_defaults(func=cmd_deploy_pages)

    p_p_purge = sub.add_parser("purge-pages", help="Purge historical Pages deployments before project delete")
    p_p_purge.add_argument("--account-id", required=True)
    p_p_purge.add_argument("--project-name", required=True)
    p_p_purge.set_defaults(func=cmd_purge_pages)

    p_snap = sub.add_parser("snapshot", help="Capture live Worker & Pages deployment IDs before deploy")
    p_snap.add_argument("--env", required=True)
    p_snap.add_argument("--account-id", required=True)
    p_snap.add_argument("--worker-name", required=True)
    p_snap.add_argument("--project-name", required=True)
    p_snap.add_argument("--output", required=True)
    p_snap.set_defaults(func=cmd_snapshot)

    p_hc = sub.add_parser("healthcheck", help="Validate /health and frontend availability post-deploy")
    p_hc.add_argument("--app-url", required=True)
    p_hc.add_argument("--pages-origin", default=None)
    p_hc.add_argument("--retries", type=int, default=6)
    p_hc.add_argument("--delay", type=float, default=5.0)
    p_hc.set_defaults(func=cmd_healthcheck)

    p_rb = sub.add_parser("rollback", help="Rollback Worker & Pages or destroy failed initial stack")
    p_rb.add_argument("--env", default=None)
    p_rb.add_argument("--account-id", default=None)
    p_rb.add_argument("--worker-name", default=None)
    p_rb.add_argument("--project-name", default=None)
    p_rb.add_argument("--snapshot", default=None)
    p_rb.add_argument("--manual", action="store_true")
    p_rb.add_argument("--reason", default=None)
    p_rb.add_argument("--backend-dir", default=None)
    p_rb.add_argument("--pulumi-dir", default=None)
    p_rb.set_defaults(func=cmd_rollback)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
