#!/usr/bin/env bash
# Run a lab command on part of a GPU, asking the host's YakGrid broker for the memory first.
#   LAB_PY=/path/to/venv/bin/python supervisor_lab/on_card.sh GIB -- supervisor_lab.train sft ...
# Asks again every 30 s while the card is busy, for up to 8 h; the lease ends with the command.
set -u
gib=$1; shift 2
cd "$(dirname "$0")/.."; export PYTHONPATH=. TOKENIZERS_PARALLELISM=false LAB_GIB=$gib
dev=$(curl -s http://127.0.0.1:8799/status | python3 -c 'import json,sys,socket; print(socket.gethostname()+"/"+next(iter(json.load(sys.stdin)["local_gpus"]["cards"])))')
for _ in $(seq 960); do
  python3 -m livestack_node.exclusive_run --device-id "$dev" --owner supervisor-lab --shared \
    --min-free-gib "$gib" -- "${LAB_PY:-python3}" -m "$@"; code=$?
  [ $code = 75 ] || exit $code
  sleep 30
done
exit 75
