#!/bin/bash
set -euo pipefail

APP_DIR="${APP_DIR:-/app}"
PYTHON="${PYTHON:-python3}"
SOLUTION_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

cp "$SOLUTION_DIR/train_predict_reference.py" "$APP_DIR/train_predict.py"
cd "$APP_DIR"
"$PYTHON" train_predict.py \
    --train-accounts "$APP_DIR/train_accounts.csv" \
    --train-transactions "$APP_DIR/train_transactions.csv" \
    --eval-accounts "$APP_DIR/eval_sample_accounts.csv" \
    --eval-transactions "$APP_DIR/eval_sample_transactions.csv" \
    --out "$APP_DIR/output/preds.csv"
