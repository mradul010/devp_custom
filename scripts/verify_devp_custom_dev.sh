#!/usr/bin/env bash
set -euo pipefail

BENCH_DIR="${BENCH_DIR:-$(cd "$(dirname "$0")/../../.." && pwd)}"
SITE="${1:-dev.com}"
DELIVERY_NOTE="${2:?Usage: $0 [site] [delivery-note]}"
cd "$BENCH_DIR"

echo "Bench: $BENCH_DIR"
echo "Site:  $SITE"
echo "Checking MariaDB..."
bench --site "$SITE" mariadb -e 'SELECT 1 AS connected' >/dev/null

echo "Checking installed applications..."
bench --site "$SITE" list-apps

echo "Applying migrations..."
bench --site "$SITE" migrate

echo "Clearing cache..."
bench --site "$SITE" clear-cache

echo "Building devp_custom assets..."
bench build --app devp_custom

echo "Verifying controller and hooks..."
bench --site "$SITE" execute devp_custom.scripts.diagnose_delivery_note_batch.run \
  --kwargs "{\"delivery_note\":\"$DELIVERY_NOTE\"}"

echo "Environment verification completed. Run the integration tests only with disposable records."
