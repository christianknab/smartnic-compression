scripts/run_sync.py \
  pp:raw:1472 pp:cpu:1472 pp:nic:1472 \
  pp:raw:256  pp:nic:256 \
  stream:raw:1472 stream:cpu:1472 stream:nic:1472 \
  > logs/run_sync.out 2>&1 &

tail -f logs/run_sync.out