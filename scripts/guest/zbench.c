/*
 * zbench: UDP float-streaming benchmark for raw / CPU-compressed / NIC-compressed
 * transfers. Runs in the simulated guests (static binary, built on the host by
 * experiments/zfp_bench.py) and on the host for the offline subcommands.
 *
 * Modes (--mode):
 *   raw  plain UDP, not marked: the NIC leaves it alone
 *   cpu  compressed in software (zfp_sw.c, bit-exact with the NIC) before
 *        sendto and decompressed after recvfrom; not marked
 *   nic  plain UDP marked with DSCP 13: the NICs compress/decompress
 *
 * Network subcommands (data on UDP 5555, control on UDP 5557):
 *   zbench recv     --mode M --w W --pkt P --data D
 *   zbench send IP  --mode M --w W --pkt P --data D --count N [--rate-mbps R]
 *   zbench echo     --mode M --w W --pkt P --data D
 *   zbench pingpong IP --mode M --w W --pkt P --data D --count N
 *
 * Offline subcommands (no network):
 *   zbench quality    --w W --pkt P --data D   ratio + error over the dataset
 *   zbench compress   W IN OUT                 one payload, for scripts/test_zfp_sw.py
 *   zbench decompress IN OUT
 *
 * --data is a file of little-endian fp32 values, or "sine" for a generated
 * smooth signal. Payloads are consecutive --pkt byte slices of it, cycled.
 *
 * Every role ends by printing one line "ZBENCH {json}" (scripts/collect.py).
 *
 * Timing uses CLOCK_MONOTONIC, which follows simulated time in synchronized
 * simulations. CPU time is getrusage() over the measured phase only.
 */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <math.h>
#include <netinet/in.h>
#include <netinet/ip.h>
#include <poll.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

#include "zfp_sw.h"

#define DATA_PORT 5555
#define CTRL_PORT 5557
#define DSCP 13
#define MAX_PKT 1472
#define BUF_CAP 2048

enum mode { MODE_RAW, MODE_CPU, MODE_NIC };
static const char *mode_names[] = {"raw", "cpu", "nic"};

struct opts {
    enum mode mode;
    int w;
    size_t pkt;
    const char *data;
    long count;
    double rate_mbps;
    const char *ip;
    double timeout_s;
};

/* ------------------------------------------------------------------ utils */

static void die(const char *fmt, ...)
{
    va_list ap;
    va_start(ap, fmt);
    fprintf(stderr, "zbench: ");
    vfprintf(stderr, fmt, ap);
    fprintf(stderr, "\n");
    va_end(ap);
    exit(1);
}

static double now(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec + ts.tv_nsec * 1e-9;
}

static void cpu_times(double *user, double *sys)
{
    struct rusage ru;
    getrusage(RUSAGE_SELF, &ru);
    *user = ru.ru_utime.tv_sec + ru.ru_utime.tv_usec * 1e-6;
    *sys = ru.ru_stime.tv_sec + ru.ru_stime.tv_usec * 1e-6;
}

static void sleep_until(double t)
{
    struct timespec ts;
    ts.tv_sec = (time_t)t;
    ts.tv_nsec = (long)((t - ts.tv_sec) * 1e9);
    while (clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &ts, NULL) == EINTR)
        ;
}

static int cmp_double(const void *a, const void *b)
{
    double x = *(const double *)a, y = *(const double *)b;
    return x < y ? -1 : x > y;
}

/* ---------------------------------------------------------------- dataset */

struct dataset {
    uint8_t *bytes;
    size_t nslices;
    size_t pkt;
    uint8_t *expect; /* per slice: what the receiving app should get */
};

static uint8_t *load_floats(const char *spec, size_t *len)
{
    if (strcmp(spec, "sine") == 0) {
        size_t n = 65536;
        float *v = malloc(n * 4);
        for (size_t i = 0; i < n; i++)
            v[i] = (float)(50.0 * sin(0.01 * i) + 10.0 * sin(0.173 * i));
        *len = n * 4;
        return (uint8_t *)v;
    }
    FILE *f = fopen(spec, "rb");
    if (!f)
        die("cannot open %s: %s", spec, strerror(errno));
    fseek(f, 0, SEEK_END);
    long n = ftell(f);
    fseek(f, 0, SEEK_SET);
    uint8_t *b = malloc(n > 0 ? n : 1);
    if (fread(b, 1, n, f) != (size_t)n)
        die("short read on %s", spec);
    fclose(f);
    *len = (size_t)n;
    return b;
}

/* One compress + decompress, like the NIC pair does. */
static void roundtrip(const uint8_t *in, size_t len, int w, uint8_t *out)
{
    uint8_t c[BUF_CAP], d[BUF_CAP];
    size_t clen = zfp_sw_compress(in, len, w, c);
    if (!clen || zfp_sw_decompress(c, clen, d, sizeof d) != len)
        die("codec roundtrip failed (len %zu, w %d)", len, w);
    memcpy(out, d, len);
}

static void dataset_init(struct dataset *ds, const struct opts *o, int need_expect)
{
    size_t len;
    ds->bytes = load_floats(o->data, &len);
    ds->pkt = o->pkt;
    ds->nslices = len / o->pkt;
    if (ds->nslices == 0)
        die("dataset %s (%zu B) smaller than one packet", o->data, len);
    ds->expect = NULL;
    if (!need_expect)
        return;
    ds->expect = malloc(ds->nslices * o->pkt);
    for (size_t i = 0; i < ds->nslices; i++) {
        const uint8_t *s = ds->bytes + i * o->pkt;
        if (o->mode == MODE_RAW)
            memcpy(ds->expect + i * o->pkt, s, o->pkt);
        else
            roundtrip(s, o->pkt, o->w, ds->expect + i * o->pkt);
    }
}

static const uint8_t *slice(const struct dataset *ds, size_t i)
{
    return ds->bytes + (i % ds->nslices) * ds->pkt;
}

/* Which slice a received payload is, or -1. Tries `hint` first. */
static long match_slice(const struct dataset *ds, const uint8_t *buf, size_t len, size_t hint)
{
    if (len != ds->pkt)
        return -1;
    for (size_t k = 0; k < ds->nslices; k++) {
        size_t i = (hint + k) % ds->nslices;
        if (memcmp(buf, ds->expect + i * ds->pkt, len) == 0)
            return (long)i;
    }
    return -1;
}

struct quality {
    double max_abs, max_rel, rmse, psnr, range;
    size_t n;
};

/* Error of the expected (decoded) data against the original, finite values only. */
static struct quality dataset_quality(const struct dataset *ds)
{
    struct quality q = {0};
    double sq = 0, lo = INFINITY, hi = -INFINITY;
    size_t n = ds->nslices * ds->pkt / 4;
    const float *a = (const float *)ds->bytes, *b = (const float *)ds->expect;
    for (size_t i = 0; i < n; i++) {
        if (!isfinite(a[i]) || !isfinite(b[i]))
            continue;
        double e = fabs((double)a[i] - (double)b[i]);
        if (e > q.max_abs)
            q.max_abs = e;
        if (a[i] != 0 && e / fabs(a[i]) > q.max_rel)
            q.max_rel = e / fabs(a[i]);
        sq += e * e;
        if (a[i] < lo)
            lo = a[i];
        if (a[i] > hi)
            hi = a[i];
        q.n++;
    }
    q.rmse = q.n ? sqrt(sq / q.n) : 0;
    q.range = q.n ? hi - lo : 0;
    q.psnr = q.rmse > 0 ? 20 * log10(q.range / q.rmse) : INFINITY;
    return q;
}

/* ---------------------------------------------------------------- sockets */

static int udp_socket(int port, int tos)
{
    int s = socket(AF_INET, SOCK_DGRAM, 0);
    if (s < 0)
        die("socket: %s", strerror(errno));
    int big = 8 << 20;
    setsockopt(s, SOL_SOCKET, SO_RCVBUF, &big, sizeof big);
    if (tos)
        setsockopt(s, IPPROTO_IP, IP_TOS, &tos, sizeof tos);
    if (port) {
        struct sockaddr_in a = {.sin_family = AF_INET, .sin_port = htons(port)};
        a.sin_addr.s_addr = htonl(INADDR_ANY);
        if (bind(s, (struct sockaddr *)&a, sizeof a) < 0)
            die("bind %d: %s", port, strerror(errno));
    }
    return s;
}

static struct sockaddr_in addr(const char *ip, int port)
{
    struct sockaddr_in a = {.sin_family = AF_INET, .sin_port = htons(port)};
    if (inet_pton(AF_INET, ip, &a.sin_addr) != 1)
        die("bad ip %s", ip);
    return a;
}

/* recvfrom with a timeout in seconds; returns -1 on timeout */
static ssize_t recv_timeout(int s, void *buf, size_t cap, double timeout, struct sockaddr_in *from)
{
    struct pollfd p = {.fd = s, .events = POLLIN};
    int ms = timeout < 0 ? -1 : (int)(timeout * 1000);
    if (poll(&p, 1, ms) <= 0)
        return -1;
    socklen_t fl = sizeof *from;
    return recvfrom(s, buf, cap, 0, (struct sockaddr *)from, &fl);
}

static void ctrl_send(int s, const struct sockaddr_in *to, const char *msg)
{
    sendto(s, msg, strlen(msg), 0, (const struct sockaddr *)to, sizeof *to);
}

/* Data socket for a mode: nic mode marks it for the NIC. */
static int data_socket(enum mode m, int port)
{
    return udp_socket(port, m == MODE_NIC ? DSCP << 2 : 0);
}

/*
 * Build what goes into sendto for a payload. Returns its length; adds the
 * time spent compressing to *codec_s.
 */
static size_t encode_payload(const struct opts *o, const uint8_t *p, uint8_t *out, double *codec_s)
{
    if (o->mode != MODE_CPU) {
        memcpy(out, p, o->pkt);
        return o->pkt;
    }
    double t = now();
    size_t n = zfp_sw_compress(p, o->pkt, o->w, out);
    *codec_s += now() - t;
    return n;
}

/* Turn a received datagram into the payload; returns its length or 0. */
static size_t decode_payload(const struct opts *o, const uint8_t *in, size_t len, uint8_t *out,
                             double *codec_s)
{
    if (o->mode != MODE_CPU) {
        memcpy(out, in, len);
        return len;
    }
    double t = now();
    size_t n = zfp_sw_decompress(in, len, out, BUF_CAP);
    *codec_s += now() - t;
    return n;
}

/* UDP payload bytes on the wire for one original payload */
static size_t wire_payload(const struct opts *o)
{
    return o->mode == MODE_RAW ? o->pkt : zfp_sw_compressed_size(o->pkt, o->w);
}

static void print_common(const struct opts *o)
{
    printf("\"mode\": \"%s\", \"w\": %d, \"pkt\": %zu, \"data\": \"%s\"", mode_names[o->mode],
           o->mode == MODE_RAW ? 0 : o->w, o->pkt, o->data);
}

/* -------------------------------------------------------------- send/recv */

static int cmd_recv(const struct opts *o)
{
    struct dataset ds;
    dataset_init(&ds, o, 1);
    struct quality q = dataset_quality(&ds);
    int ds_sock = data_socket(o->mode, DATA_PORT);
    int cs = udp_socket(CTRL_PORT, 0);
    printf("recv: ready, %zu slices\n", ds.nslices);
    fflush(stdout);

    /* handshake: answer HELLO with READY until the first data packet */
    struct sockaddr_in peer;
    uint8_t buf[BUF_CAP], pl[BUF_CAP];
    for (;;) {
        ssize_t n = recv_timeout(cs, buf, sizeof buf - 1, o->timeout_s, &peer);
        if (n < 0)
            die("recv: no sender within %.0f s", o->timeout_s);
        buf[n] = 0;
        if (strncmp((char *)buf, "HELLO", 5) == 0) {
            ctrl_send(cs, &peer, "READY");
            break;
        }
    }

    long got = 0, ok = 0, bad = 0, sent = -1;
    size_t wire_bytes = 0, hint = 0;
    double t_first = 0, t_last = 0, codec_s = 0, u0, s0, u1, s1;
    cpu_times(&u0, &s0);
    struct pollfd p[2] = {{.fd = ds_sock, .events = POLLIN}, {.fd = cs, .events = POLLIN}};
    double idle_deadline = now() + o->timeout_s;
    while (sent < 0 || got < sent) {
        double left = idle_deadline - now();
        if (left <= 0)
            break;
        if (poll(p, 2, (int)(left * 1000) + 1) <= 0)
            continue;
        if (p[0].revents & POLLIN) {
            ssize_t n = recv(ds_sock, buf, sizeof buf, 0);
            if (n > 0) {
                double t = now();
                if (!got)
                    t_first = t;
                t_last = t;
                got++;
                wire_bytes += n;
                size_t plen = decode_payload(o, buf, n, pl, &codec_s);
                long i = plen ? match_slice(&ds, pl, plen, hint) : -1;
                if (i >= 0) {
                    ok++;
                    hint = i + 1;
                } else {
                    bad++;
                }
            }
        }
        if (p[1].revents & POLLIN) {
            ssize_t n = recv_timeout(cs, buf, sizeof buf - 1, 0, &peer);
            if (n > 0) {
                buf[n] = 0;
                /* first END: wait 20 ms for stragglers (the sender repeats it) */
                if (sent < 0 && sscanf((char *)buf, "END %ld", &sent) == 1)
                    idle_deadline = now() + 0.02;
            }
        }
        if (sent < 0)
            idle_deadline = now() + o->timeout_s;
    }
    cpu_times(&u1, &s1);

    double el = t_last - t_first;
    double payload_bits = (double)got * o->pkt * 8;
    printf("ZBENCH {\"role\": \"recv\", ");
    print_common(o);
    printf(", \"sent\": %ld, \"got\": %ld, \"verified\": %ld, \"corrupt\": %ld, \"loss\": %.6f, "
           "\"udp_payload_bytes\": %zu, \"elapsed_s\": %.9f, \"goodput_mbps\": %.3f, "
           "\"udp_mbps\": %.3f, \"cpu_user_s\": %.6f, \"cpu_sys_s\": %.6f, \"codec_s\": %.6f, "
           "\"max_abs_err\": %.6g, \"max_rel_err\": %.6g, \"rmse\": %.6g, \"psnr_db\": %.3f}\n",
           sent, got, ok, bad, sent > 0 ? 1.0 - (double)got / sent : 0.0, wire_bytes, el,
           el > 0 ? payload_bits / el / 1e6 : 0, el > 0 ? wire_bytes * 8.0 / el / 1e6 : 0,
           u1 - u0, s1 - s0, codec_s, q.max_abs, q.max_rel, q.rmse, q.psnr);
    fflush(stdout);
    /* let the sender exit (peer: where its last END came from) */
    for (int i = 0; i < 3; i++)
        ctrl_send(cs, &peer, "DONE");
    return bad ? 2 : 0;
}

/* HELLO until READY: the receiver is bound and ARP is resolved */
static void handshake(int cs, const struct sockaddr_in *ctrl, double timeout)
{
    uint8_t buf[64];
    struct sockaddr_in from;
    double deadline = now() + timeout;
    while (now() < deadline) {
        ctrl_send(cs, ctrl, "HELLO");
        ssize_t n = recv_timeout(cs, buf, sizeof buf - 1, 0.005, &from);
        if (n >= 5 && memcmp(buf, "READY", 5) == 0)
            return;
    }
    die("no READY from %s within %.0f s", inet_ntoa(ctrl->sin_addr), timeout);
}

static int cmd_send(const struct opts *o)
{
    struct dataset ds;
    dataset_init(&ds, o, 0);
    int s = data_socket(o->mode, 0);
    int cs = udp_socket(0, 0);
    struct sockaddr_in dst = addr(o->ip, DATA_PORT), ctrl = addr(o->ip, CTRL_PORT);
    handshake(cs, &ctrl, o->timeout_s);

    uint8_t out[BUF_CAP];
    size_t wire_bytes = 0;
    long errs = 0;
    double codec_s = 0, u0, s0, u1, s1;
    double gap = o->rate_mbps > 0 ? o->pkt * 8.0 / (o->rate_mbps * 1e6) : 0;
    cpu_times(&u0, &s0);
    double t0 = now();
    for (long i = 0; i < o->count; i++) {
        if (gap > 0)
            sleep_until(t0 + i * gap);
        size_t n = encode_payload(o, slice(&ds, i), out, &codec_s);
        if (sendto(s, out, n, 0, (struct sockaddr *)&dst, sizeof dst) < 0)
            errs++;
        wire_bytes += n;
    }
    double t1 = now();
    cpu_times(&u1, &s1);

    /* tell the receiver how many to expect, until it reports DONE */
    char msg[64];
    snprintf(msg, sizeof msg, "END %ld", o->count);
    uint8_t buf[64];
    struct sockaddr_in from;
    double deadline = now() + o->timeout_s;
    int done = 0;
    while (!done && now() < deadline) {
        ctrl_send(cs, &ctrl, msg);
        ssize_t n = recv_timeout(cs, buf, sizeof buf, 0.01, &from);
        done = n >= 4 && memcmp(buf, "DONE", 4) == 0;
    }

    double el = t1 - t0;
    double payload_bits = (double)o->count * o->pkt * 8;
    size_t wire_pl = o->mode == MODE_NIC ? o->count * wire_payload(o) : wire_bytes;
    printf("ZBENCH {\"role\": \"send\", ");
    print_common(o);
    printf(", \"count\": %ld, \"send_errors\": %ld, \"rate_mbps\": %.3f, "
           "\"payload_bytes\": %.0f, \"wire_udp_payload_bytes\": %zu, \"elapsed_s\": %.9f, "
           "\"offered_mbps\": %.3f, \"cpu_user_s\": %.6f, \"cpu_sys_s\": %.6f, "
           "\"codec_s\": %.6f, \"receiver_done\": %d}\n",
           o->count, errs, o->rate_mbps, payload_bits / 8, wire_pl, el,
           el > 0 ? payload_bits / el / 1e6 : 0, u1 - u0, s1 - s0, codec_s, done);
    fflush(stdout);
    return done ? 0 : 3;
}

/* -------------------------------------------------------------- ping-pong */

static int cmd_echo(const struct opts *o)
{
    struct dataset ds;
    dataset_init(&ds, o, 0);
    int s = data_socket(o->mode, DATA_PORT);
    int cs = udp_socket(CTRL_PORT, 0);
    printf("echo: ready\n");
    fflush(stdout);

    uint8_t buf[BUF_CAP], pl[BUF_CAP], out[BUF_CAP];
    struct sockaddr_in from;
    double codec_s = 0;
    long n_echo = 0;
    struct pollfd p[2] = {{.fd = s, .events = POLLIN}, {.fd = cs, .events = POLLIN}};
    for (;;) {
        if (poll(p, 2, (int)(o->timeout_s * 1000)) <= 0)
            die("echo: idle for %.0f s", o->timeout_s);
        if (p[1].revents & POLLIN) {
            ssize_t n = recv_timeout(cs, buf, sizeof buf - 1, 0, &from);
            if (n <= 0)
                continue;
            buf[n] = 0;
            if (strncmp((char *)buf, "HELLO", 5) == 0)
                ctrl_send(cs, &from, "READY");
            else if (strncmp((char *)buf, "END", 3) == 0) {
                ctrl_send(cs, &from, "DONE");
                break;
            }
        }
        if (p[0].revents & POLLIN) {
            ssize_t n = recv_timeout(s, buf, sizeof buf, 0, &from);
            if (n <= 0)
                continue;
            /* full app path: decode what arrived, encode the reply */
            size_t plen = decode_payload(o, buf, n, pl, &codec_s);
            size_t m = encode_payload(o, plen ? pl : buf, out, &codec_s);
            sendto(s, out, m, 0, (struct sockaddr *)&from, sizeof from);
            n_echo++;
        }
    }
    printf("ZBENCH {\"role\": \"echo\", ");
    print_common(o);
    printf(", \"echoed\": %ld, \"codec_s\": %.6f}\n", n_echo, codec_s);
    fflush(stdout);
    return 0;
}

static int cmd_pingpong(const struct opts *o)
{
    struct dataset ds;
    dataset_init(&ds, o, 1);
    /* nic mode: replies must go to DATA_PORT for the NIC to compress them */
    int s = data_socket(o->mode, o->mode == MODE_NIC ? DATA_PORT : 0);
    int cs = udp_socket(0, 0);
    struct sockaddr_in dst = addr(o->ip, DATA_PORT), ctrl = addr(o->ip, CTRL_PORT);
    handshake(cs, &ctrl, o->timeout_s);

    /*
     * Expected reply: the payload after one round trip in each direction.
     * With lossy compression that is roundtrip(roundtrip(x)), so the
     * comparison is against that, not ds.expect.
     */
    uint8_t buf[BUF_CAP], pl[BUF_CAP], out[BUF_CAP], want[BUF_CAP];
    double *rtt = malloc(o->count * sizeof *rtt);
    double codec_s = 0;
    long lost = 0, ok = 0, bad = 0, n_rtt = 0;
    for (long i = 0; i < o->count; i++) {
        const uint8_t *x = slice(&ds, i);
        if (o->mode == MODE_RAW)
            memcpy(want, x, o->pkt);
        else
            roundtrip(ds.expect + (i % ds.nslices) * o->pkt, o->pkt, o->w, want);

        double t0 = now();
        size_t n = encode_payload(o, x, out, &codec_s);
        sendto(s, out, n, 0, (struct sockaddr *)&dst, sizeof dst);
        struct sockaddr_in from;
        ssize_t r = recv_timeout(s, buf, sizeof buf, 1.0, &from);
        if (r < 0) {
            lost++;
            continue;
        }
        size_t plen = decode_payload(o, buf, r, pl, &codec_s);
        double t1 = now();
        rtt[n_rtt++] = t1 - t0;
        if (plen == o->pkt && memcmp(pl, want, plen) == 0)
            ok++;
        else
            bad++;
    }
    for (int k = 0; k < 100; k++) {
        ctrl_send(cs, &ctrl, "END");
        struct sockaddr_in from;
        ssize_t n = recv_timeout(cs, buf, sizeof buf, 0.01, &from);
        if (n >= 4 && memcmp(buf, "DONE", 4) == 0)
            break;
    }

    qsort(rtt, n_rtt, sizeof *rtt, cmp_double);
    double sum = 0;
    for (long i = 0; i < n_rtt; i++)
        sum += rtt[i];
    printf("ZBENCH {\"role\": \"pingpong\", ");
    print_common(o);
    printf(", \"count\": %ld, \"replies\": %ld, \"verified\": %ld, \"corrupt\": %ld, "
           "\"lost\": %ld, \"wire_udp_payload\": %zu, \"rtt_min_us\": %.3f, "
           "\"rtt_median_us\": %.3f, \"rtt_p99_us\": %.3f, \"rtt_mean_us\": %.3f, "
           "\"rtt_max_us\": %.3f, \"codec_s\": %.6f}\n",
           o->count, n_rtt, ok, bad, lost, wire_payload(o), n_rtt ? rtt[0] * 1e6 : 0,
           n_rtt ? rtt[n_rtt / 2] * 1e6 : 0, n_rtt ? rtt[(long)(n_rtt * 0.99)] * 1e6 : 0,
           n_rtt ? sum / n_rtt * 1e6 : 0, n_rtt ? rtt[n_rtt - 1] * 1e6 : 0, codec_s);
    fflush(stdout);
    return bad || lost ? 2 : 0;
}

/* ---------------------------------------------------------------- offline */

static int cmd_quality(struct opts o)
{
    o.mode = MODE_CPU;
    struct dataset ds;
    double t = now();
    dataset_init(&ds, &o, 1);
    double el = now() - t;
    struct quality q = dataset_quality(&ds);
    size_t wire = zfp_sw_compressed_size(o.pkt, o.w);
    printf("ZBENCH {\"role\": \"quality\", ");
    print_common(&o);
    printf(", \"slices\": %zu, \"floats\": %zu, \"payload_ratio\": %.4f, \"block_ratio\": %.4f, "
           "\"max_abs_err\": %.6g, \"max_rel_err\": %.6g, \"rmse\": %.6g, \"range\": %.6g, "
           "\"psnr_db\": %.3f, \"roundtrip_ns_per_float\": %.2f}\n",
           ds.nslices, q.n, (double)o.pkt / wire, 128.0 / o.w, q.max_abs, q.max_rel, q.rmse,
           q.range, q.psnr, el / (ds.nslices * o.pkt / 4) * 1e9);
    return 0;
}

static int cmd_compress(int argc, char **argv)
{
    if (argc != 3)
        die("usage: zbench compress W IN OUT");
    size_t len;
    uint8_t *in = load_floats(argv[1], &len);
    uint8_t *out = malloc(zfp_sw_compressed_size(len, atoi(argv[0])));
    size_t n = zfp_sw_compress(in, len, atoi(argv[0]), out);
    if (!n)
        die("cannot compress %zu bytes", len);
    FILE *f = fopen(argv[2], "wb");
    fwrite(out, 1, n, f);
    fclose(f);
    return 0;
}

static int cmd_decompress(int argc, char **argv)
{
    if (argc != 2)
        die("usage: zbench decompress IN OUT");
    size_t len;
    uint8_t *in = load_floats(argv[0], &len);
    uint8_t *out = malloc(70000);
    size_t n = zfp_sw_decompress(in, len, out, 70000);
    if (!n)
        die("not a valid compressed payload");
    FILE *f = fopen(argv[1], "wb");
    fwrite(out, 1, n, f);
    fclose(f);
    return 0;
}

/* ------------------------------------------------------------------- main */

static void parse(struct opts *o, int argc, char **argv, int want_ip)
{
    *o = (struct opts){.mode = MODE_RAW, .w = 29, .pkt = 1472, .data = "sine",
                       .count = 1000, .timeout_s = 60};
    int i = 0;
    if (want_ip) {
        if (argc < 1)
            die("missing ip");
        o->ip = argv[i++];
    }
    for (; i < argc; i++) {
        const char *k = argv[i], *v = i + 1 < argc ? argv[i + 1] : NULL;
        if (!v)
            die("missing value for %s", k);
        i++;
        if (!strcmp(k, "--mode")) {
            o->mode = !strcmp(v, "raw") ? MODE_RAW : !strcmp(v, "cpu") ? MODE_CPU
                    : !strcmp(v, "nic") ? MODE_NIC : (die("bad mode %s", v), MODE_RAW);
        } else if (!strcmp(k, "--w")) {
            o->w = atoi(v);
        } else if (!strcmp(k, "--pkt")) {
            o->pkt = strtoul(v, NULL, 0);
        } else if (!strcmp(k, "--data")) {
            o->data = v;
        } else if (!strcmp(k, "--count")) {
            o->count = atol(v);
        } else if (!strcmp(k, "--rate-mbps")) {
            o->rate_mbps = atof(v);
        } else if (!strcmp(k, "--timeout")) {
            o->timeout_s = atof(v);
        } else {
            die("unknown option %s", k);
        }
    }
    if (o->w != 21 && o->w != 29 && o->w != 45)
        die("--w must be 21, 29 or 45");
    if (o->pkt % 4 || o->pkt < ZFP_SW_MIN_PAYLOAD || o->pkt > MAX_PKT)
        die("--pkt must be a multiple of 4 in [%d, %d]", ZFP_SW_MIN_PAYLOAD, MAX_PKT);
}

int main(int argc, char **argv)
{
    if (argc < 2)
        die("usage: zbench recv|send|echo|pingpong|quality|compress|decompress ...");
    const char *cmd = argv[1];
    struct opts o;
    if (!strcmp(cmd, "compress"))
        return cmd_compress(argc - 2, argv + 2);
    if (!strcmp(cmd, "decompress"))
        return cmd_decompress(argc - 2, argv + 2);
    int ip = !strcmp(cmd, "send") || !strcmp(cmd, "pingpong");
    parse(&o, argc - 2, argv + 2, ip);
    if (!strcmp(cmd, "recv"))
        return cmd_recv(&o);
    if (!strcmp(cmd, "send"))
        return cmd_send(&o);
    if (!strcmp(cmd, "echo"))
        return cmd_echo(&o);
    if (!strcmp(cmd, "pingpong"))
        return cmd_pingpong(&o);
    if (!strcmp(cmd, "quality"))
        return cmd_quality(o);
    die("unknown command %s", cmd);
    return 1;
}
