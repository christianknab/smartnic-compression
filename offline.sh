gcc -O2 -o /tmp/zbench scripts/guest/zbench.c scripts/guest/zfp_sw.c -lm
for d in zfp_compress_decompress/32_2048.bin zfp_compress_decompress/noisy_float.bin sine; do
  for w in 21 29 45; do
    for p in 64 256 512 1024 1472; do
      /tmp/zbench quality --w $w --pkt $p --data $d
    done
  done
done | grep ZBENCH | tee results/quality.txt