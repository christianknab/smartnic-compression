for p in 256 1472; do
  MODE=raw PKT=$p simbricks-run --verbose experiments/zfp_bench.py > logs/raw-p$p.log 2>&1
done
for w in 21 29 45; do for p in 256 1472; do
  MODE=cpu ZFP_W=$w PKT=$p simbricks-run --verbose experiments/zfp_bench.py > logs/cpu-w$w-p$p.log 2>&1
done; done