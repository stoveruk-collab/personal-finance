#!/usr/bin/env bash
set -euo pipefail

# Update the existing service without replacing its database/OAuth configuration.
PROJECT_ID="${PROJECT_ID:-personal-finance-wm-2026}"
REGION="${REGION:-europe-west2}"
SERVICE_NAME="${SERVICE_NAME:-personal-finance}"
MCP_CLIENT_ID="${MCP_CLIENT_ID:-personal-finance-chatgpt}"
MCP_REDIRECT_URI="${MCP_REDIRECT_URI:-https://chatgpt.com/connector_platform_oauth_redirect}"
MCP_SECRET_NAME="${MCP_SECRET_NAME:-personal-finance-mcp-client-secret}"
repo_root="$(cd "$(dirname "$0")/.." && pwd)"
gcloud_cmd=("$repo_root/scripts/gcloud-codex.sh")

service_url="$("${gcloud_cmd[@]}" run services describe "$SERVICE_NAME" --project "$PROJECT_ID" --region "$REGION" --format='value(status.url)')"
"${gcloud_cmd[@]}" secrets versions describe latest --secret "$MCP_SECRET_NAME" --project "$PROJECT_ID" --format='value(state)'

# gcloud uploads the source tree before Docker evaluates its ignore file.
# Stage only the files required by this app's Docker build.
deploy_source="$(mktemp -d "${TMPDIR:-/tmp}/finance-mcp-source.XXXXXX")"
cp "$repo_root/Dockerfile" "$repo_root/pyproject.toml" "$repo_root/setup.py" "$repo_root/.gcloudignore" "$repo_root/.dockerignore" "$deploy_source/"
cp -R "$repo_root/src" "$repo_root/config" "$deploy_source/"

"${gcloud_cmd[@]}" run deploy "$SERVICE_NAME" \
  --quiet --project "$PROJECT_ID" --region "$REGION" --source "$deploy_source" \
  --update-env-vars="MCP_ENABLED=1,PUBLIC_BASE_URL=${service_url},MCP_PUBLIC_URL=${service_url}/mcp,MCP_CLIENT_ID=${MCP_CLIENT_ID},MCP_REDIRECT_URI=${MCP_REDIRECT_URI},ALLOW_DEV_LOGIN=0" \
  --update-secrets="MCP_CLIENT_SECRET=${MCP_SECRET_NAME}:latest"
