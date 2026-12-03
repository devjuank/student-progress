#!/usr/bin/env bash
# Creates .env from .env.example with random secrets. Never overwrites an existing .env: the data volumes
# only open with the secrets they were created with.
set -euo pipefail
cd "$(dirname "$0")"
if [ -e .env ]; then echo ".env already exists; nothing to do"; exit 0; fi

umask 077
while IFS= read -r line; do
  case "$line" in
    LANGFUSE_INIT_PROJECT_PUBLIC_KEY=) line="${line}pk-lf-$(openssl rand -hex 16)" ;;
    LANGFUSE_INIT_PROJECT_SECRET_KEY=) line="${line}sk-lf-$(openssl rand -hex 16)" ;;
    LANGFUSE_INIT_USER_PASSWORD=) line="${line}$(openssl rand -hex 12)" ;;
    \#*) ;;
    *=) line="${line}$(openssl rand -hex 32)" ;;
  esac
  printf '%s\n' "$line"
done < .env.example > .env.tmp
mv .env.tmp .env
echo "created infra/langfuse/.env with random secrets"
