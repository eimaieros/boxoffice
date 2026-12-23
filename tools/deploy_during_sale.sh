#!/usr/bin/env bash
# Deploy in the middle of a sale. Nobody should notice.
#
#   kubectl apply -k k8s
#   tools/deploy_during_sale.sh
#
# Buyers inside the cluster keep holding, checking out and paying while every
# web and worker pod is replaced. Fails if one buyer gets an error, if an order
# is never confirmed as paid, or if the stock doesn't add up at the end.
set -euo pipefail

# The demo event sells out in seconds. Give this one room.
kubectl exec statefulset/db -- psql -q -U postgres boxoffice \
  -c "UPDATE tickets_tickettype SET capacity = 1000000 WHERE id = 1"

kubectl run sale --image=boxoffice:dev --restart=Never --attach --rm --quiet --command -- \
  python tools/onsale.py --url http://web --seconds "${SECONDS_OPEN:-120}" --at-once 8 --pay &
sale=$!
sleep 15

kubectl rollout restart deployment/web deployment/worker
kubectl rollout status deployment/web --timeout=180s
kubectl rollout status deployment/worker --timeout=180s
if ! kill -0 "$sale" 2>/dev/null; then
  echo "The sale closed before the deploy was done, so this proved nothing." >&2
  exit 1
fi

wait "$sale"
kubectl exec deployment/web -- python manage.py audit_inventory
