#!/usr/bin/env bash
# Run a lab command on part of a GPU, only while nobody needs the host (livestack_node/give_way.py).
#   LAB_PY=/path/to/venv/bin/python supervisor_lab/on_card.sh GIB -- supervisor_lab.train sft ...
# It is stopped the moment live work appears and started again after QUIET seconds (600) of silence; train.py resumes.
set -u
gib=$1; shift 2
cd "$(dirname "$0")/.."; export PYTHONPATH=. TOKENIZERS_PARALLELISM=false LAB_GIB=$gib
exec python3 -m livestack_node.give_way --owner supervisor-lab --gib "$gib" --quiet "${QUIET:-600}" -- "${LAB_PY:-python3}" -m "$@"
