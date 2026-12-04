for w in 21 45 29; do
  ZFP_BLOCK_BITS=$w ./setup.sh corundum > logs/build-w$w.log 2>&1 || { echo "build W=$w failed"; break; }
  for p in 256 1472; do
    MODE=nic ZFP_W=$w PKT=$p simbricks-run --verbose experiments/zfp_bench.py > logs/nic-w$w-p$p.log 2>&1
  done
done