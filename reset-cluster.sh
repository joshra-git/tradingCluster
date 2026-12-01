#!/usr/bin/env bash
set -euo pipefail

# Point the cluster at a NEW Alpaca paper account and start the ledger fresh.
#
#   ./reset-cluster.sh
#
# It asks for the new key and secret (typing is hidden, so they never end up
# in your shell history or on screen), checks they work, then:
#   - stops the controller and agents, so nothing acts on a half-reset state
#   - swaps in the new Alpaca key/secret (Claude key + Postgres password untouched)
#   - wipes the ledger: agents, trades, positions, competition scores, value history
#   - starts the controller, which re-creates the agents from the new account's
#     cash, each with its style from initial_agent_styles in the ConfigMap
#
# Deliberately does NOT touch the ConfigMap - every setting stays as it is.
# Kept on purpose: Claude spend history (api_usage, api_costs), market regime
# history, FX rates and the Telegram offset - none of those belong to an account.

NS="trading"
PAPER_API="https://paper-api.alpaca.markets"

read -rsp "New Alpaca paper API key ID: " NEW_KEY; echo
read -rsp "New Alpaca paper secret key: " NEW_SECRET; echo
if [ -z "$NEW_KEY" ] || [ -z "$NEW_SECRET" ]; then
  echo "Both are required - nothing changed."; exit 1
fi

echo "==> 1/6 Checking the new keys against Alpaca (nothing changed yet)"
ACCOUNT_JSON=$(curl -s -w '\n%{http_code}' \
  -H "APCA-API-KEY-ID: $NEW_KEY" -H "APCA-API-SECRET-KEY: $NEW_SECRET" \
  "$PAPER_API/v2/account")
HTTP_CODE=$(echo "$ACCOUNT_JSON" | tail -n1)
if [ "$HTTP_CODE" != "200" ]; then
  echo "Alpaca rejected those keys (HTTP $HTTP_CODE). Make sure they're PAPER keys. Nothing changed."
  exit 1
fi
NEW_CASH=$(echo "$ACCOUNT_JSON" | head -n -1 | python3 -c "import json,sys; print(json.load(sys.stdin)['cash'])")
CFG=$(kubectl -n "$NS" get configmap trading-tier-config -o jsonpath='{.data.config\.yaml}')
MIN_CAP=$(echo "$CFG" | awk '/^min_capital:/ {print $2}'); MIN_CAP=${MIN_CAP:-250}
PODS=$(echo "$CFG" | awk '/^initial_pod_count:/ {print $2}'); PODS=${PODS:-2}
NEEDED=$(python3 -c "print($MIN_CAP * $PODS)")
echo "    New account cash: \$$NEW_CASH (needs at least \$$NEEDED to seed $PODS agents)"
if python3 -c "import sys; sys.exit(0 if float('$NEW_CASH') >= $NEEDED else 1)"; then :; else
  echo "Not enough cash in the new account to start $PODS agents. Nothing changed."; exit 1
fi
read -rp "This wipes the current ledger and starts fresh on the new account. Continue? [y/N] " OK
[ "$OK" = "y" ] || [ "$OK" = "Y" ] || { echo "Cancelled - nothing changed."; exit 0; }

echo "==> 2/6 Stopping the controller and agents"
kubectl -n "$NS" scale deployment/controller --replicas=0
kubectl -n "$NS" delete deployment -l app=trading-agent --ignore-not-found
kubectl -n "$NS" wait --for=delete pod -l app=controller --timeout=120s 2>/dev/null || true

echo "==> 3/6 Saving the new Alpaca keys"
kubectl -n "$NS" patch secret trading-secrets --type merge \
  -p "{\"stringData\":{\"ALPACA_API_KEY\":\"$NEW_KEY\",\"ALPACA_SECRET_KEY\":\"$NEW_SECRET\"}}"
unset NEW_KEY NEW_SECRET

echo "==> 4/6 Clearing the ledger"
kubectl -n "$NS" exec postgres-0 -- psql -U trading -d trading -v ON_ERROR_STOP=1 -q -c "
  TRUNCATE agents, trades, capital_events, positions, decisions, market_scans,
           equity_snapshots, competition_baseline, competition_days, shortlist_cache
           RESTART IDENTITY CASCADE;
  UPDATE unallocated_pool SET balance = 0;"
echo "    ledger cleared"

echo "==> 5/6 Starting the controller (it creates fresh agents from the new account)"
kubectl -n "$NS" scale deployment/controller --replicas=1
kubectl -n "$NS" rollout status deployment/controller --timeout=180s
for _ in $(seq 1 30); do
  [ "$(kubectl -n "$NS" get deployment -l app=trading-agent -o name 2>/dev/null | wc -l)" -ge "$PODS" ] && break
  sleep 5
done

echo "==> 6/6 Result"
kubectl -n "$NS" exec deploy/controller -- python3 -c "
import alpaca_client, db
a = alpaca_client.trading_client.get_account()
print(f'  Alpaca cash:    \${float(a.cash):,.2f}   (paper: {alpaca_client.PAPER})')
print(f'  Open positions: {len(alpaca_client.trading_client.get_all_positions())}')
agents = db.list_active_agents()
if not agents:
    print('  NO AGENTS CREATED - check: kubectl -n trading logs deploy/controller | grep bootstrap')
for ag in agents:
    print(f\"  {ag['name']}: \${float(ag['current_balance']):,.2f}  style={db.agent_style(ag)}\")
print(f'  Competition starting values set: {len(db.competition_baselines())}')
"
echo
kubectl -n "$NS" get pods
