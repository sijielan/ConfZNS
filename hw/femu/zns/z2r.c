/*
 * Z2R and fixed-granularity zone-to-resource mappings for FEMU/ConfZNS.
 * See z2r.h for the model. Everything here runs on the single NVMe poller thread
 * (multipoller_enabled=0), except the stats dumper, which only reads counters.
 */
#include "../nvme.h"
#include "./zns.h"
#include "./z2r.h"
#include <x86intrin.h>
#include <math.h>

#define Z2R_LOG(fmt, ...) fprintf(stderr, "[Z2R] " fmt "\n", ## __VA_ARGS__)

static const char *cls_name[Z2R_NCLASS] = { "HW", "CW", "HR", "CR" };

/* ------------------------------------------------------------------ helpers */

static inline uint64_t umax(uint64_t a, uint64_t b) { return a > b ? a : b; }
static inline uint64_t umin(uint64_t a, uint64_t b) { return a < b ? a : b; }

static inline uint32_t plane_id(Z2R *z, uint32_t ch, uint32_t chip, uint32_t pl)
{
    return (ch * z->nchip + chip) * z->npl + pl;
}
static inline uint32_t pl_chip(Z2R *z, uint32_t pid) { return pid / z->npl; }
static inline uint32_t pl_ch(Z2R *z, uint32_t pid) { return pid / z->npl / z->nchip; }
static inline uint32_t chip_in_ch(Z2R *z, uint32_t pid) { return (pid / z->npl) % z->nchip; }

static inline void hist_add(Z2RHist *h, uint64_t v)
{
    uint32_t b;
    if (v < 16) {
        b = v;
    } else {
        uint32_t e = 63 - __builtin_clzll(v);
        b = (e - 3) * 16 + ((v >> (e - 4)) & 15);
        if (b >= Z2R_HBUCKETS) {
            b = Z2R_HBUCKETS - 1;
        }
    }
    h->b[b]++;
    h->cnt++;
    h->sum += v;
}

static inline uint64_t xfer_ns(Z2R *z, uint64_t bytes)
{
    return (bytes * z->xfer_ns_per_kib + 1023) / 1024;
}

/* ------------------------------------------------------------ 2-bit tags */

static inline int tag_get(Z2RZone *zn, uint64_t p)
{
    return (zn->tag[p >> 5] >> ((p & 31) * 2)) & 3;
}
static inline void tag_set(Z2RZone *zn, uint64_t p, int c)
{
    uint64_t *w = &zn->tag[p >> 5];
    uint32_t sh = (p & 31) * 2;
    *w = (*w & ~(3ULL << sh)) | ((uint64_t)c << sh);
}

/*
 * ZSSG lookup: group offset r of zone page p = checkpoint + number of earlier pages of
 * the same class since the checkpoint (mask + popcount over at most C/32 words).
 */
static inline uint64_t zssg_lookup(Z2R *z, Z2RZone *zn, uint64_t p, int *cls)
{
    static const uint64_t pat[4] = { 0, 0x5555555555555555ULL, 0xAAAAAAAAAAAAAAAAULL,
                                     0xFFFFFFFFFFFFFFFFULL };
    const uint64_t lo = 0x5555555555555555ULL;
    int c = tag_get(zn, p);
    uint64_t ci = p / z->ckpt_c;
    uint64_t r = zn->ckpt[ci][c];
    uint64_t w0 = (ci * z->ckpt_c) >> 5, w1 = p >> 5;
    for (uint64_t w = w0; w < w1; w++) {
        uint64_t x = zn->tag[w] ^ pat[c];
        r += __builtin_popcountll(~(x | (x >> 1)) & lo);
    }
    uint32_t rem = p & 31;
    if (rem) {
        uint64_t x = zn->tag[w1] ^ pat[c];
        uint64_t m = ~(x | (x >> 1)) & lo & ((1ULL << (rem * 2)) - 1);
        r += __builtin_popcountll(m);
    }
    *cls = c;
    return r;
}

/* ---------------------------------------------------- fixed mappings */

/* map a zone page to (plane id, block in plane, page in block); false if unmapped */
static bool map_fixed(Z2R *z, uint64_t zi, uint64_t p, uint32_t *pid, uint32_t *blk)
{
    uint32_t g = zi / z->zones_per_slot, j = zi % z->zones_per_slot;
    uint32_t S, q, ch = 0, chip = 0, pl = 0, jj = j, bpz;

    switch (z->scheme) {
    case Z2R_SCH_BLC: {
        uint32_t cps = z->nch / z->nslots;          /* channels per channel set */
        uint32_t set = g / z->pack, u = g % z->pack;
        uint32_t zps = z->zones_per_slot / z->pack;  /* zones a packed slot may use */
        if (j >= zps) {
            j %= zps;
        }
        jj = u * zps + j;
        S = cps * z->nchip * z->npl;
        q = p % S;
        chip = q % z->nchip;
        ch = set * cps + (q / z->nchip) % cps;
        pl = q / z->nchip / cps;
        break;
    }
    case Z2R_SCH_CP: {
        uint32_t cps = z->nchip / z->nslots;
        S = z->nch * cps * z->npl;
        q = p % S;
        ch = q % z->nch;
        chip = g * cps + (q / z->nch) % cps;
        pl = q / z->nch / cps;
        break;
    }
    case Z2R_SCH_PL: {
        uint32_t pps = z->npl / z->nslots;
        S = z->nch * z->nchip * pps;
        q = p % S;
        ch = q % z->nch;
        chip = (q / z->nch) % z->nchip;
        pl = g * pps + q / z->nch / z->nchip;
        break;
    }
    case Z2R_SCH_BLB:
        S = z->nplanes;
        q = p % S;
        ch = q % z->nch;
        chip = (q / z->nch) % z->nchip;
        pl = q / z->nch / z->nchip;
        jj = zi;
        break;
    case Z2R_SCH_MU: {
        uint32_t m = z->mu, G = z->nchips_total / m;
        uint32_t grp = zi % G, ci;
        jj = zi / G;
        S = m * z->npl;
        q = p % S;
        ci = grp * m + q % m;          /* chip index in channel-fastest order */
        ch = ci % z->nch;
        chip = ci / z->nch;
        pl = q / m;
        break;
    }
    default:
        return false;
    }
    bpz = z->zone_pages / ((uint64_t)S * z->ppb);
    *pid = plane_id(z, ch, chip, pl);
    *blk = jj * bpz + (p / S) / z->ppb;
    if (*blk >= z->nblk) {
        *blk %= z->nblk;
    }
    return true;
}

/* ------------------------------------------------------ pools (Z2R) */

static void pool_build(Z2R *z, Z2RPool *pool, uint32_t chip_lo, uint32_t chip_hi, bool reverse)
{
    uint32_t n = z->nch * (chip_hi - chip_lo) * z->npl, i = 0;
    pool->pl = g_new0(uint32_t, n);
    pool->n = n;
    pool->cur = 0;
    pool->last = -1;
    if (z->mporder) {
        /* plane fastest, then channel, then chip: a stripe covers whole chips, so its pages on one
         * chip form one multi-plane program (k=4: one chip, k=16: one chip per channel) */
        for (uint32_t chip = chip_lo; chip < chip_hi; chip++) {
            for (uint32_t ch = 0; ch < z->nch; ch++) {
                for (uint32_t pl = 0; pl < z->npl; pl++) {
                    pool->pl[i++] = plane_id(z, ch, chip, pl);
                }
            }
        }
    } else {
    /* channel fastest, then plane, then chip: successive allocations advance channel by channel */
    for (uint32_t chip = chip_lo; chip < chip_hi; chip++) {
        for (uint32_t pl = 0; pl < z->npl; pl++) {
            for (uint32_t ch = 0; ch < z->nch; ch++) {
                pool->pl[i++] = plane_id(z, ch, chip, pl);
            }
        }
    }
    }
    if (reverse) {
        for (uint32_t a = 0, b = n - 1; a < b; a++, b--) {
            uint32_t t = pool->pl[a];
            pool->pl[a] = pool->pl[b];
            pool->pl[b] = t;
        }
    }
}

static inline bool plane_has_free(Z2R *z, uint32_t pid) { return z->planes[pid].cnt > 0; }

static uint32_t plane_take(Z2R *z, uint32_t pid)
{
    Z2RPlane *P = &z->planes[pid];
    uint32_t b = P->freeq[P->head];
    P->head = (P->head + 1) % z->nblk;
    P->cnt--;
    return pid * z->nblk + b;
}

static void plane_give(Z2R *z, uint32_t gblk)
{
    uint32_t pid = gblk / z->nblk;
    Z2RPlane *P = &z->planes[pid];
    P->freeq[(P->head + P->cnt) % z->nblk] = gblk % z->nblk;
    P->cnt++;
}

/*
 * Next plane from a pool for a stripe under construction. strict: skip planes already in
 * the stripe, channels already in the stripe (when the stripe is at most nch wide) and the
 * plane the opposite-hotness pool handed out last (its head).
 */
static int pool_next(Z2R *z, Z2RPool *pool, Z2RPool *opp, const uint32_t *stripe, uint32_t ns,
                     uint32_t k, int strict)
{
    for (uint32_t t = 0; t < pool->n; t++) {
        uint32_t idx = (pool->cur + t) % pool->n;
        uint32_t pid = pool->pl[idx];
        bool bad = !plane_has_free(z, pid);
        for (uint32_t s = 0; s < ns && !bad; s++) {
            uint32_t sp = stripe[s] / z->nblk;
            if (sp == pid) {
                bad = true;
            } else if (strict >= 1 && !z->mporder && k <= z->nch && pl_ch(z, sp) == pl_ch(z, pid)) {
                bad = true;
            }
        }
        if (!bad && strict >= 2 && opp && opp->last == (int32_t)pid) {
            bad = true;
        }
        if (!bad) {
            pool->cur = (idx + 1) % pool->n;
            pool->last = pid;
            return pid;
        }
    }
    return -1;
}

/* pool order for class c: own pool, opposite hotness on the same side, then the other side */
static inline int side_of(int c) { return c >= Z2R_HR; }   /* 0 write side, 1 read side */

/* rdguard: a pool holding data that is being read is not idle, even if nobody writes to it; a
 * writer lent its chips would put programs in front of those reads (online only: offline labels
 * already mark a pool of read tenants as used) */
static bool class_read_active(Z2R *z, int c)
{
    /* counted on the pool's chips, not by the class tag: data a stripe spilled into another
     * pool is protected there too */
    uint64_t cur = 0, prev = 0;
    if (!z->rdguard) {
        return false;
    }
    for (uint32_t i = 0; i < z->nchip && i < 16; i++) {
        if (z->pool_chips[c] & (1u << i)) {
            cur += z->chip_rd[i];
            prev += z->chip_rd_prev[i];
        }
    }
    return cur >= z->rdguard || prev >= z->rdguard;
}

static bool side_idle(Z2R *z, int s)
{
    if (!z->online) {
        return !z->side_static[s];
    }
    if (class_read_active(z, 2 * s) || class_read_active(z, 2 * s + 1)) {
        z->rdguard_blocks++;
        return false;
    }
    return z->now - z->side_last[s] > 2 * z->tick_ns;
}

static bool class_idle(Z2R *z, int c)
{
    if (!z->online) {
        return !z->class_static[c];
    }
    if (!z->rdg_cross && class_read_active(z, c)) {
        z->rdguard_blocks++;
        return false;
    }
    return z->now - z->class_last[c] > 2 * z->tick_ns;
}

/* may class `req` take planes of pool `c`? rdg_cross: read-active pools are refused only across
 * sides (like offline, where a side with labelled tenants is never lent), never within a side */
static bool lend_ok(Z2R *z, int c, int req)
{
    if (!class_idle(z, c)) {
        return false;
    }
    if (z->rdg_cross && side_of(c) != side_of(req) && class_read_active(z, c)) {
        z->rdguard_blocks++;
        return false;
    }
    return true;
}

static int z2r_pick_plane(Z2R *z, int c, const uint32_t *stripe, uint32_t ns, uint32_t k, bool stay)
{
    int order[4];
    int side_opp = c ^ 1;                 /* HW<->CW, HR<->CR */
    int other_same = (c + 2) % 4, other_opp = other_same ^ 1;
    order[0] = c; order[1] = side_opp; order[2] = other_same; order[3] = other_opp;
    /* elastic Layer 1: while no class of the other side is being written, stripes alternate
     * between the two sides, so a read-only (or write-only) mix still uses every chip */
    uint32_t unit = z->mporder ? ns / z->npl : ns;   /* alternate whole chips under mporder */
    if (z->elastic2 && z->l2chip && (z->elastic2_all || c == Z2R_HW || c == Z2R_HR)) {
        /* elastic3 (elastic2_all off): only hot classes rotate over idle pools; cold classes keep
         * the one-pool rule below, so light tenants stay isolated */
        /* rotate the stripe over the own pool and every idle pool, so one or two tenants still
         * spread over all chips; busy pools are never borrowed from (Borrow handles exhaustion) */
        int cand[4], nc = 0;
        cand[nc++] = c;
        if (class_idle(z, side_opp)) {
            cand[nc++] = side_opp;
        }
        /* rdside: read classes rotate over the read side only (see the Layer 1 rule below) */
        bool own_side = stay;
        if (!own_side && lend_ok(z, other_same, c)) {
            cand[nc++] = other_same;
        }
        if (!own_side && lend_ok(z, other_opp, c)) {
            cand[nc++] = other_opp;
        }
        int pick = cand[unit % nc];
        if (pick != c) {
            int rest = 1;
            order[0] = pick;
            order[1] = c;
            for (int q = 0; q < 4; q++) {
                if (q != pick && q != c) {
                    order[++rest] = q;
                }
            }
            z->elastic_picks++;
        }
    } else if (z->elastic4 && (c == Z2R_CW || c == Z2R_CR) &&
               !(class_idle(z, Z2R_HW) && class_idle(z, Z2R_HR))) {
        /* elastic4: while some hot class is active, cold classes never borrow: the idle chips go
         * to the hot classes and light tenants keep chips of their own */
    } else if (z->elastic && z->l2chip && (unit & 1) && class_idle(z, side_opp)) {
        /* chip-level Layer 2: borrow the idle other-hotness pool of the same side first */
        order[0] = side_opp; order[1] = c;
        z->elastic_picks++;
    } else if (z->elastic && (unit & 1) && !stay &&
               side_idle(z, !side_of(c))) {
        /* rdside: never for read classes online: read data placed on the write side cannot move
         * away when a writer arrives there later (a fill before the writers start) */
        order[0] = other_same; order[1] = c; order[2] = other_opp; order[3] = side_opp;
        z->elastic_picks++;
    }
    for (int strict = 2; strict >= 0; strict--) {
        for (int i = 0; i < 4; i++) {
            int pc = order[i];
            int pid = pool_next(z, &z->pool[pc], &z->pool[pc ^ 1], stripe, ns, k, strict);
            if (pid >= 0) {
                return pid;
            }
        }
    }
    return -1;
}

/* eZNS*: small zones numbered like BL-B planes; take the next free small zone in order */
static int ezns_pick_plane(Z2R *z, Z2RZone *zn, const uint32_t *stripe, uint32_t ns, uint32_t k)
{
    if (z->scheme == Z2R_SCH_EZNSM) {
        /* mapping-aware host: read-dominant tenants on the read-side chips, others on the
         * write side; falls back to anywhere when that half is exhausted */
        int c = z->ha_rd[zn->slot] ? Z2R_HR : Z2R_HW;
        for (int strict = 1; strict >= 0; strict--) {
            int pid = pool_next(z, &z->pool[c], NULL, stripe, ns, k, strict);
            if (pid >= 0) {
                return pid;
            }
        }
    }
    for (int strict = 1; strict >= 0; strict--) {
        int pid = pool_next(z, &z->all, NULL, stripe, ns, k, strict);
        if (pid >= 0) {
            return pid;
        }
    }
    return -1;
}

static void group_push(Z2RGroup *g, uint32_t b)
{
    if (g->nblk == g->cap) {
        g->cap = g->cap ? g->cap * 2 : 16;
        g->blk = g_renew(uint32_t, g->blk, g->cap);
    }
    g->blk[g->nblk++] = b;
}

/* allocate a new stripe of k blocks for group c of zone zn */
static void z2r_alloc_stripe(Z2R *z, Z2RZone *zn, int c)
{
    Z2RGroup *g = &zn->g[c];
    uint32_t stripe[256];
    uint32_t k;
    if (z->adaptk && z->scheme == Z2R_SCH_Z2R && g->nst) {
        /* the previous stripe is full: if it filled within 3x the time its k planes need to
         * program one block each in parallel, the group is bandwidth-bound -> widen; if it took
         * more than 12x, it is slow -> narrow (less capacity slack) */
        uint64_t dt = z->now - g->st_t0, ideal = (uint64_t)z->ppb * z->t_wr;
        if (dt < 3 * ideal && g->k < z->k_hot) {
            g->k = g->k * 2 > z->k_hot ? z->k_hot : g->k * 2;
            z->k_grow++;
        } else if (dt > 12 * ideal && g->k > z->k_cold) {
            g->k = g->k / 2 < z->k_cold ? z->k_cold : g->k / 2;
            z->k_shrink++;
        }
    }
    k = g->k;
    /* rdside: read-class data with no read evidence yet (a fill or bulk load labelled read only
     * because its group does not reset) stays on the read side: a writer may show up on idle
     * write-side chips later and the data cannot move. Groups that are already being read may
     * still borrow the idle write side */
    bool stay = false;
    if (z->rdside && z->online && side_of(c) == 1) {
        uint64_t A, R;
        if (z->ogroup > 1) {
            uint64_t gi = (zn - z->zones) / z->ogroup;
            A = z->gA[gi];
            R = z->gR[gi];
        } else {
            A = zn->A;
            R = zn->R;
        }
        stay = R * 100 < A || (A == 0 && R == 0);
    }
    if (g->nst == g->stcap) {
        g->stcap = g->stcap ? g->stcap * 2 : 8;
        g->st = g_renew(Z2RStripe, g->st, g->stcap);
    }
    g->st[g->nst].r0 = g->wp;
    g->st[g->nst].b0 = g->nblk;
    g->st[g->nst].k = k;
    g->nst++;
    g->st_t0 = z->now;
    for (uint32_t i = 0; i < k; i++) {
        int pid;
        if (z->scheme == Z2R_SCH_Z2R) {
            pid = z2r_pick_plane(z, c, stripe, i, k, stay);
        } else {
            pid = ezns_pick_plane(z, zn, stripe, i, k);
        }
        if (pid < 0) {
            Z2R_LOG("FATAL: out of free blocks (zone slot %u class %s)", zn->slot, cls_name[c]);
            abort();
        }
        stripe[i] = plane_take(z, pid);
        group_push(g, stripe[i]);
        z->slot_chip[zn->slot][pl_chip(z, pid) % z->nchip & 15]++;
    }
    if (getenv("Z2R_DBG_STRIPES")) {
        static int dbg;
        if (dbg++ < 200) {
            uint32_t h[16] = {0};
            for (uint32_t i = 0; i < k; i++) {
                h[pl_chip(z, stripe[i] / z->nblk) % z->nchip & 15]++;
            }
            Z2R_LOG("stripe slot %u zone %lu class %s k %u t %lu chips %u/%u/%u/%u idle %d%d%d%d rdact %d%d%d%d",
                    zn->slot, (unsigned long)(zn - z->zones), cls_name[c], k, z->now / 1000000, h[0], h[1], h[2], h[3],
                    class_idle(z, 0), class_idle(z, 1), class_idle(z, 2), class_idle(z, 3),
                    class_read_active(z, 0), class_read_active(z, 1), class_read_active(z, 2), class_read_active(z, 3));
        }
    }
    z->slot[zn->slot].blocks_now += k;
    z->slot[zn->slot].blocks_peak = umax(z->slot[zn->slot].blocks_peak, z->slot[zn->slot].blocks_now);
}

/* group offset r -> block: binary search of the stripe table, then the stripe arithmetic */
static inline uint32_t stripe_blk(Z2RGroup *g, uint64_t r, uint32_t ppb, uint32_t *page)
{
    uint32_t lo = 0, hi = g->nst;
    while (hi - lo > 1) {
        uint32_t mid = (lo + hi) / 2;
        if (g->st[mid].r0 <= r) {
            lo = mid;
        } else {
            hi = mid;
        }
    }
    Z2RStripe *s = &g->st[lo];
    uint64_t w = r - s->r0;
    *page = w / s->k;
    return g->blk[s->b0 + w % s->k];
}

static inline bool dynamic_scheme(Z2R *z)
{
    return z->scheme == Z2R_SCH_Z2R || z->scheme == Z2R_SCH_EZNS || z->scheme == Z2R_SCH_EZNSM;
}

/* -------------------------------------------------------- monitor */

static int zone_default_label(Z2R *z, Z2RZone *zn)
{
    if (!z->online) {
        return z->offline_label[zn->slot] >= 0 ? z->offline_label[zn->slot] : Z2R_CW;
    }
    if (z->ogroup > 1) {
        int8_t gl = z->glabel[(zn - z->zones) / z->ogroup];
        if (gl >= 0) {
            return gl;
        }
    }
    if (z->inherit && zn->last_label >= 0) {
        return zn->last_label;
    }
    /* defcr: no history yet. Data that is written before anything is known about it is most
     * likely loaded to be read (a fill, a bulk load); a real write stream is relabelled at the
     * next tick, a read set placed on the write side never moves */
    return z->defcr ? Z2R_CR : Z2R_CW;
}

static void monitor_tick(Z2R *z, uint64_t now)
{
    uint64_t sum = 0, nact = 0;
    z->last_tick = now;
    for (uint64_t i = 0; i < z->nzones; i++) {
        Z2RZone *zn = &z->zones[i];
        if (zn->A + zn->R) {
            /* activity in read-time units: a program costs rd_pct/100 reads (paper: 1) */
            sum += zn->R + zn->A * z->rd_pct / 100;
            nact++;
        }
    }
    if (z->online && nact && z->ogroup > 1) {
        /* zone-group labels: a zone being written has no read history of its own, so label the
         * group of ogroup neighbouring zones (a tenant's zone range / namespace) by its total */
        uint32_t G = z->ogroup, ng = (z->nzones + G - 1) / G;
        uint64_t gs = 0, ga = 0;
        for (uint32_t g = 0; g < ng; g++) {
            uint64_t A = 0, R = 0;
            for (uint64_t i = (uint64_t)g * G; i < (uint64_t)(g + 1) * G && i < z->nzones; i++) {
                A += z->zones[i].A;
                R += z->zones[i].R;
            }
            z->gA[g] = A;
            z->gR[g] = R;
            if (A + R) {
                gs += R + A * z->rd_pct / 100;
                ga++;
            }
        }
        z->hot_thr = ga ? gs * z->hot_pct / (100 * ga) : 0;
        for (uint32_t g = 0; g < ng; g++) {
            uint64_t A = z->gA[g], R = z->gR[g], a = R + A * z->rd_pct / 100;
            if (!a) {
                continue;
            }
            bool rd = R * 100 >= (uint64_t)z->rd_pct * A;
            if (z->rstaware && z->gRst[g] == 0 && !(z->rstnr && R * 100 >= A) &&
                !(z->rst_lim && z->gUnr[g] >= z->rst_lim)) {
                /* rst_lim: a load is finite; a group that keeps writing past rst_lim pages
                 * without a single reset is a writer whose file system has not started
                 * cleaning yet (a file server filling its space), so its cost decides */
                /* rstnr: only a group that is not being read is assumed to be loading data for
                 * later reads; a group that writes and reads but has not reset yet (a file
                 * server filling its file system) is classified by its cost like any other */
                /* no zone of the group was reset recently: data accumulates (e.g. a bulk load) and
                 * will be read; only groups that churn their zones are write-dominant */
                rd = true;
            }
            bool hot = a * 100 * ga > (uint64_t)z->hot_pct * gs;
            int l = rd ? (hot ? Z2R_HR : Z2R_CR) : (hot ? Z2R_HW : Z2R_CW);
            if (l != z->glabel[g]) {
                z->relabels++;
            }
            z->glabel[g] = l;
            for (uint64_t i = (uint64_t)g * G; i < (uint64_t)(g + 1) * G && i < z->nzones; i++) {
                z->zones[i].label = l;
                z->zones[i].last_label = l;
            }
        }
    } else if (z->online && nact) {
        for (uint64_t i = 0; i < z->nzones; i++) {
            Z2RZone *zn = &z->zones[i];
            uint64_t a = zn->R + zn->A * z->rd_pct / 100;
            if (!a) {
                continue;
            }
            bool rd = zn->R * 100 >= (uint64_t)z->rd_pct * zn->A;
            bool hot = a * 100 * nact > (uint64_t)z->hot_pct * sum;
            int l = rd ? (hot ? Z2R_HR : Z2R_CR) : (hot ? Z2R_HW : Z2R_CW);
            if (l != zn->label) {
                z->relabels++;
            }
            zn->label = l;
            zn->last_label = l;
        }
    }
    for (uint64_t i = 0; i < z->nzones; i++) {
        z->zones[i].A >>= 1;
        z->zones[i].R >>= 1;
    }
    for (uint64_t g = 0; z->ogroup > 1 && g < z->nzones / z->ogroup + 1; g++) {
        z->gRst[g] >>= 1;
    }
    if (z->gAcur) {
        memset(z->gAcur, 0, sizeof(uint64_t) * (z->nzones / (z->ogroup ? z->ogroup : 1) + 1));
    }
    for (int c = 0; c < Z2R_NCLASS; c++) {
        z->class_rd_prev[c] = z->class_rd[c];
        z->class_rd[c] = 0;
    }
    for (int c = 0; c < 16; c++) {
        z->chip_rd_prev[c] = z->chip_rd[c];
        z->chip_rd[c] = 0;
    }
}

static void bus_advance(Z2R *z, uint32_t ch, uint64_t now);

static inline void monitor_maybe_tick(Z2R *z, uint64_t now)
{
    if (z->jit_bus) {
        for (uint32_t c = 0; c < z->nch; c++) {
            bus_advance(z, c, now);
        }
    }
    if (now - z->last_tick >= z->tick_ns) {
        monitor_tick(z, now);
    }
}

/* ------------------------------------------------------ timing core */

typedef struct Op {
    uint32_t pid;
    uint32_t bytes;   /* bytes moved over the channel */
    uint64_t ready;   /* writes: data in the chip's page register */
    int batch;
} Op;

typedef struct Batch {
    uint32_t chip;
    uint32_t mask;    /* planes in this multi-plane op */
    uint64_t ready;
    uint64_t end;
} Batch;

#define Z2R_MAX_OPS 4096
static Op ops[Z2R_MAX_OPS];
static Batch bats[Z2R_MAX_OPS];

/* group ops into multi-plane batches: an op joins the latest batch of its chip unless its
 * plane is already in it */
static int make_batches(Z2R *z, int nops)
{
    int nb = 0;
    static int last_of_chip[4096];
    for (uint32_t c = 0; c < z->nchips_total; c++) {
        last_of_chip[c] = -1;
    }
    for (int i = 0; i < nops; i++) {
        uint32_t chip = pl_chip(z, ops[i].pid), bit = 1u << (ops[i].pid % z->npl);
        int b = last_of_chip[chip];
        if (b < 0 || (bats[b].mask & bit)) {
            b = nb++;
            bats[b].chip = chip;
            bats[b].mask = 0;
            bats[b].ready = 0;
            last_of_chip[chip] = b;
        }
        bats[b].mask |= bit;
        bats[b].ready = umax(bats[b].ready, ops[i].ready);
        ops[i].batch = b;
    }
    return nb;
}

/* earliest time the whole chip is free for a program/erase */
static inline uint64_t chip_free_all(Z2R *z, uint32_t chip)
{
    uint64_t t = z->chip_next[chip];
    if (z->indep_plane) {
        for (uint32_t p = 0; p < z->npl; p++) {
            t = umax(t, z->pl_next[chip * z->npl + p]);
        }
    }
    return t;
}

/*
 * Gap-filling channel bus (jit_bus). The scalar "next free time" of FEMU/ConfZNS forces every
 * transfer after all earlier reservations; with write data moved to the chip on arrival, a burst
 * of writes reserved the bus far ahead of the programs it feeds, and later reads waited for
 * those reservations although the bus was idle meanwhile. Here each channel keeps a bitmap of
 * 1 us slots (about 1 s ahead), a transfer takes the earliest free run at or after the time it
 * can start, and write data is moved right before its program (a chip has one page register per
 * plane; the rest waits in controller DRAM).
 */
#define Z2R_BUS_SLOT_NS 1000ULL
#define Z2R_BUS_SLOTS (1ULL << 20)

static void bus_advance(Z2R *z, uint32_t ch, uint64_t now)
{
    uint64_t ns = now / Z2R_BUS_SLOT_NS, *m = z->busmap[ch];
    uint64_t b = z->busbase[ch];
    if (ns <= b) {
        return;
    }
    if (ns - b >= Z2R_BUS_SLOTS) {
        memset(m, 0, Z2R_BUS_SLOTS / 8);
    } else {
        for (uint64_t s = b; s < ns;) {
            uint64_t i = s % Z2R_BUS_SLOTS;
            if ((i & 63) == 0 && ns - s >= 64) {
                m[i >> 6] = 0;
                s += 64;
            } else {
                m[i >> 6] &= ~(1ULL << (i & 63));
                s++;
            }
        }
    }
    z->busbase[ch] = ns;
}

static inline bool bus_busy(uint64_t *m, uint64_t s)
{
    uint64_t i = s % Z2R_BUS_SLOTS;
    return (m[i >> 6] >> (i & 63)) & 1;
}

/* earliest start >= t of a free run of len ns on channel ch; reserves it */
static uint64_t bus_reserve(Z2R *z, uint32_t ch, uint64_t t, uint64_t len)
{
    uint64_t *m = z->busmap[ch];
    uint64_t n = (len + Z2R_BUS_SLOT_NS - 1) / Z2R_BUS_SLOT_NS;
    uint64_t s = (t + Z2R_BUS_SLOT_NS - 1) / Z2R_BUS_SLOT_NS;
    if (n == 0) {
        n = 1;
    }
    if (s < z->busbase[ch]) {
        s = z->busbase[ch];
    }
    for (;;) {
        if (s + n > z->busbase[ch] + Z2R_BUS_SLOTS) {
            return s * Z2R_BUS_SLOT_NS;      /* beyond the horizon: untracked */
        }
        uint64_t j;
        for (j = 0; j < n; j++) {
            uint64_t i = (s + j) % Z2R_BUS_SLOTS;
            if (m[i >> 6] == ~0ULL) {
                break;
            }
            if (bus_busy(m, s + j)) {
                break;
            }
        }
        if (j == n) {
            for (j = 0; j < n; j++) {
                uint64_t i = (s + j) % Z2R_BUS_SLOTS;
                m[i >> 6] |= 1ULL << (i & 63);
            }
            return s * Z2R_BUS_SLOT_NS;
        }
        /* skip past the busy slot (whole words at a time) */
        s = s + j + 1;
        while (s < z->busbase[ch] + Z2R_BUS_SLOTS) {
            uint64_t i = s % Z2R_BUS_SLOTS;
            if ((i & 63) == 0 && m[i >> 6] == ~0ULL) {
                s += 64;
            } else if (bus_busy(m, s)) {
                s++;
            } else {
                break;
            }
        }
    }
}

static uint64_t time_reads(Z2R *z, int nops, uint64_t now)
{
    uint64_t done = now;
    int nb = make_batches(z, nops);
    for (int b = 0; b < nb; b++) {
        uint32_t chip = bats[b].chip;
        uint64_t st = umax(now, z->chip_next[chip]);
        if (z->indep_plane) {
            for (uint32_t p = 0; p < z->npl; p++) {
                if (bats[b].mask & (1u << p)) {
                    st = umax(st, z->pl_next[chip * z->npl + p]);
                }
            }
        }
        bats[b].end = st + z->t_rd;
        if (z->indep_plane) {
            for (uint32_t p = 0; p < z->npl; p++) {
                if (bats[b].mask & (1u << p)) {
                    z->pl_next[chip * z->npl + p] = bats[b].end;
                }
            }
        } else {
            z->chip_next[chip] = bats[b].end;
        }
    }
    for (int i = 0; i < nops; i++) {
        uint32_t ch = pl_ch(z, ops[i].pid);
        uint64_t x = xfer_ns(z, ops[i].bytes), xs;
        if (z->jit_bus) {
            xs = bus_reserve(z, ch, bats[ops[i].batch].end, x);
            done = umax(done, xs + x);
        } else {
            xs = umax(bats[ops[i].batch].end, z->ch_next[ch]);
            z->ch_next[ch] = xs + x;
            done = umax(done, z->ch_next[ch]);
        }
    }
    return done - now;
}

static uint64_t time_programs(Z2R *z, int nops, uint64_t now)
{
    uint64_t done = now;
    if (z->jit_bus) {
        static uint32_t cnt[Z2R_MAX_OPS];
        for (int i = 0; i < nops; i++) {
            ops[i].ready = now;
        }
        int nb = make_batches(z, nops);
        for (int b = 0; b < nb; b++) {
            cnt[b] = 0;
        }
        for (int i = 0; i < nops; i++) {
            cnt[ops[i].batch]++;
        }
        for (int b = 0; b < nb; b++) {
            uint32_t chip = bats[b].chip, ch = chip / z->nchip;
            uint64_t tot = cnt[b] * xfer_ns(z, z->pg_bytes);
            uint64_t cf = chip_free_all(z, chip);
            /* move the batch's data so that it lands when the chip can start programming */
            uint64_t want = umax(cf, now + tot) - tot;
            uint64_t xs = bus_reserve(z, ch, want, tot);
            uint64_t st = umax(xs + tot, cf);
            bats[b].end = st + z->t_wr;
            z->chip_next[chip] = bats[b].end;
            done = umax(done, bats[b].end);
        }
        return done - now;
    }
    for (int i = 0; i < nops; i++) {
        uint32_t ch = pl_ch(z, ops[i].pid);
        uint64_t xs = umax(now, z->ch_next[ch]);
        z->ch_next[ch] = xs + xfer_ns(z, ops[i].bytes);
        ops[i].ready = z->ch_next[ch];
    }
    int nb = make_batches(z, nops);
    for (int b = 0; b < nb; b++) {
        uint32_t chip = bats[b].chip;
        uint64_t st = umax(bats[b].ready, chip_free_all(z, chip));
        bats[b].end = st + z->t_wr;
        z->chip_next[chip] = bats[b].end;
        done = umax(done, bats[b].end);
    }
    return done - now;
}

static uint64_t time_erases(Z2R *z, int nops, uint64_t now)
{
    uint64_t done = now;
    for (int i = 0; i < nops; i++) {
        ops[i].ready = now;
    }
    int nb = make_batches(z, nops);
    for (int b = 0; b < nb; b++) {
        uint32_t chip = bats[b].chip;
        uint64_t st = umax(now, chip_free_all(z, chip));
        bats[b].end = st + z->t_er;
        z->chip_next[chip] = bats[b].end;
        done = umax(done, bats[b].end);
    }
    return done - now;
}

/* ----------------------------------------------------------- I/O */

static inline Z2RZone *zone_of(Z2R *z, uint64_t sector, uint64_t *off)
{
    uint64_t zi = sector / z->zone_sectors;
    if (zi >= z->nzones) {
        zi = z->nzones - 1;
    }
    *off = sector - zi * z->zone_sectors;
    return &z->zones[zi];
}

/* physical location of an already programmed page */
static bool locate(Z2R *z, Z2RZone *zn, uint64_t zi, uint64_t p, uint32_t *pid)
{
    if (dynamic_scheme(z)) {
        int c;
        uint64_t r;
        uint32_t page;
        if (z->e11_on) {
            uint64_t t0, t1;
            unsigned aux;
            _mm_lfence();
            t0 = __rdtscp(&aux);
            r = zssg_lookup(z, zn, p, &c);
            t1 = __rdtscp(&aux);
            _mm_lfence();
            hist_add(&z->e11, t1 - t0);
        } else {
            r = zssg_lookup(z, zn, p, &c);
        }
        if (z->verify) {
            if (zn->vr[p] == r) {
                z->verify_ok++;
            } else if (z->verify_bad++ < 20) {
                Z2R_LOG("ZSSG verify mismatch zone %lu page %lu: lookup r=%lu, written r=%u", zi, p, r, zn->vr[p]);
            }
        }
        if (r >= zn->g[c].wp) {
            return false;
        }
        *pid = stripe_blk(&zn->g[c], r, z->ppb, &page) / z->nblk;
        return true;
    }
    uint32_t blk;
    return map_fixed(z, zi, p, pid, &blk);
}

uint64_t z2r_read(FemuCtrl *n, uint64_t slba, uint32_t nlb, uint64_t now)
{
    Z2R *z = n->z2r;
    uint64_t spp = z->pg_bytes / z->lbasz;
    uint64_t s = slba, end = slba + nlb;
    int nops = 0;
    uint32_t slot = 0;
    uint64_t lat;

    monitor_maybe_tick(z, now);
    while (s < end) {
        uint64_t off, zi;
        Z2RZone *zn = zone_of(z, s, &off);
        uint64_t p = off / spp;
        uint64_t pe = umin(end, s - off % spp + spp);  /* end of this page */
        uint32_t bytes = (pe - s) * z->lbasz;
        zi = zn - z->zones;
        slot = zn->slot;
        zn->R++;
        z->slot[slot].rd_pages++;
        z->slot[slot].rd_bytes += bytes;
        if (p < zn->pages_started) {
            uint32_t pid;
            /* pages_started - pages_done <= 1: a partial page still in the write buffer */
            if (p < zn->pages_done && locate(z, zn, zi, p, &pid) && nops < Z2R_MAX_OPS) {
                if (dynamic_scheme(z)) {
                    z->class_rd[tag_get(zn, p)]++;
                }
                z->chip_rd[pl_chip(z, pid) % z->nchip & 15]++;
                ops[nops].pid = pid;
                ops[nops].bytes = bytes;
                ops[nops].ready = 0;
                nops++;
            } else {
                z->slot[slot].buf_hits++;
            }
        }
        s = pe;
    }
    lat = nops ? time_reads(z, nops, now) : 0;
    hist_add(&z->slot[slot].rd, lat);
    return lat;
}

uint64_t z2r_write(FemuCtrl *n, uint64_t slba, uint32_t nlb, uint64_t now)
{
    Z2R *z = n->z2r;
    uint64_t spp = z->pg_bytes / z->lbasz;
    uint64_t off;
    Z2RZone *zn = zone_of(z, slba, &off);
    uint64_t zi = zn - z->zones;
    uint64_t p0 = off / spp, p1 = (off + nlb - 1) / spp, endoff = off + nlb;
    Z2RSlotStats *st = &z->slot[zn->slot];
    int nops = 0;
    uint64_t lat;

    monitor_maybe_tick(z, now);
    z->now = now;
    if (zn->pages_started == 0 && p0 == 0) {
        /* zone (re)opened */
        zn->label = zone_default_label(z, zn);
        st->zones_nonempty_now++;
        st->zones_nonempty_peak = umax(st->zones_nonempty_peak, st->zones_nonempty_now);
    }
    st->wr_bytes += (uint64_t)nlb * z->lbasz;
    for (uint64_t p = p0; p <= p1 && p < z->zone_pages; p++) {
        if (p >= zn->pages_started) {
            /* page starts now: its class is fixed here (label changes at page boundaries) */
            int c = dynamic_scheme(z) ? zn->label : 0;
            if (z->scheme == Z2R_SCH_EZNS || z->scheme == Z2R_SCH_EZNSM) {
                c = 0;
            }
            if (p % z->ckpt_c == 0) {
                /* all pages before p are complete, so group write pointers = tag counts */
                for (int k = 0; k < Z2R_NCLASS; k++) {
                    zn->ckpt[p / z->ckpt_c][k] = zn->g[k].wp;
                }
            }
            tag_set(zn, p, c);
            zn->pages_started = p + 1;
        }
        if ((p + 1) * spp <= endoff) {
            /* page complete: program it */
            uint32_t pid, blk;
            zn->A++;
            if (z->ogroup > 1) {
                z->gUnr[zi / z->ogroup]++;
                if (z->fastup && z->online) {
                    /* fastup: a writer that comes back to a group it left a while ago finds the
                     * group's decayed Cold-W label; once this tick's programs alone exceed the
                     * hot threshold, promote it now instead of at the next tick, so the Cold-W
                     * pool is not marked busy by a hot writer (and then never lent) */
                    uint64_t gi = zi / z->ogroup;
                    z->gAcur[gi]++;
                    if (z->glabel[gi] == Z2R_CW && z->hot_thr &&
                        z->gAcur[gi] * z->rd_pct / 100 > z->hot_thr) {
                        z->glabel[gi] = Z2R_HW;
                        for (uint64_t i = gi * z->ogroup; i < (gi + 1) * z->ogroup && i < z->nzones; i++) {
                            z->zones[i].label = Z2R_HW;
                        }
                        z->fastups++;
                    }
                }
            }
            zn->pages_done = p + 1;
            st->wr_pages++;
            if (dynamic_scheme(z)) {
                int c = tag_get(zn, p);
                Z2RGroup *g = &zn->g[c];
                uint32_t page;
                if (g->nst == 0 || g->wp == g->st[g->nst - 1].r0 + (uint64_t)g->st[g->nst - 1].k * z->ppb) {
                    z2r_alloc_stripe(z, zn, c);
                }
                pid = stripe_blk(g, g->wp, z->ppb, &page) / z->nblk;
                z->side_last[side_of(c)] = now;
                z->class_last[c] = now;
                if (z->verify) {
                    zn->vr[p] = g->wp;
                }
                g->wp++;
                st->cls_pages[c]++;
            } else {
                map_fixed(z, zi, p, &pid, &blk);
            }
            if (nops < Z2R_MAX_OPS) {
                ops[nops].pid = pid;
                ops[nops].bytes = z->pg_bytes;
                nops++;
            }
        }
    }
    lat = nops ? time_programs(z, nops, now) : 0;
    hist_add(&st->wr, lat);
    return lat;
}

uint64_t z2r_reset(FemuCtrl *n, uint32_t zidx, uint64_t now)
{
    Z2R *z = n->z2r;
    Z2RZone *zn = &z->zones[zidx];
    Z2RSlotStats *st = &z->slot[zn->slot];
    int nops = 0;
    uint64_t lat = 0;

    monitor_maybe_tick(z, now);
    st->resets++;
    if (z->ogroup > 1 && zn->pages_started) {
        z->gRst[zidx / z->ogroup] += 8;   /* decays by half per tick: remembered for ~4 ticks */
        z->gUnr[zidx / z->ogroup] = 0;
    }
    if (zn->pages_started == 0) {
        hist_add(&st->rst, 0);
        return 0;
    }
    if (dynamic_scheme(z)) {
        for (int c = 0; c < Z2R_NCLASS; c++) {
            Z2RGroup *g = &zn->g[c];
            for (uint32_t i = 0; i < g->nblk; i++) {
                if (nops < Z2R_MAX_OPS) {
                    ops[nops++].pid = g->blk[i] / z->nblk;
                }
                z->blk_erase[g->blk[i]]++;
                z->slot_chip[zn->slot][pl_chip(z, g->blk[i] / z->nblk) % z->nchip & 15]--;
                plane_give(z, g->blk[i]);
            }
            st->blocks_now -= g->nblk;
            st->erases += g->nblk;
            g->nblk = 0;
            g->wp = 0;
            g->nst = 0;
        }
    } else {
        /* erase every block that holds data of this zone */
        static uint8_t seen[1 << 20];
        uint32_t list[4096];
        uint32_t nl = 0;
        for (uint64_t p = 0; p < zn->pages_started; p++) {
            uint32_t pid, blk;
            map_fixed(z, zidx, p, &pid, &blk);
            uint32_t gb = pid * z->nblk + blk;
            if (gb < sizeof(seen) && !seen[gb] && nl < 4096) {
                seen[gb] = 1;
                list[nl++] = gb;
            }
        }
        for (uint32_t i = 0; i < nl; i++) {
            seen[list[i]] = 0;
            z->blk_erase[list[i]]++;
            if (nops < Z2R_MAX_OPS) {
                ops[nops++].pid = list[i] / z->nblk;
            }
        }
        st->erases += nl;
    }
    lat = nops ? time_erases(z, nops, now) : 0;
    memset(zn->tag, 0, (z->zone_pages / 32 + 1) * sizeof(uint64_t));
    zn->pages_started = 0;
    zn->pages_done = 0;
    zn->last_label = zn->label;
    zn->A = zn->R = 0;
    if (st->zones_nonempty_now) {
        st->zones_nonempty_now--;
    }
    hist_add(&st->rst, lat);
    return lat;
}

/* ----------------------------------------------------- stats dump */

static void dump_hist(FILE *f, const char *pfx, Z2RHist *h)
{
    fprintf(f, "%s %lu %lu", pfx, h->cnt, h->sum);
    for (int b = 0; b < Z2R_HBUCKETS; b++) {
        if (h->b[b]) {
            fprintf(f, " %d:%lu", b, h->b[b]);
        }
    }
    fputc('\n', f);
}

static void z2r_dump(Z2R *z)
{
    char tmp[4096];
    snprintf(tmp, sizeof(tmp), "%s.tmp", z->stats_path);
    FILE *f = fopen(tmp, "w");
    if (!f) {
        return;
    }
    fprintf(f, "T %ld relabels %lu tsc_per_ns %.6f verify_ok %lu verify_bad %lu elastic_picks %lu k_grow %lu k_shrink %lu rdguard_blocks %lu cls_rd %lu/%lu/%lu/%lu fastups %lu\n",
            qemu_clock_get_ns(QEMU_CLOCK_REALTIME), z->relabels, z->tsc_per_ns, z->verify_ok, z->verify_bad, z->elastic_picks, z->k_grow, z->k_shrink,
            z->rdguard_blocks, z->class_rd_prev[0], z->class_rd_prev[1], z->class_rd_prev[2], z->class_rd_prev[3], z->fastups);
    for (uint32_t s = 0; s < z->nslots; s++) {
        Z2RSlotStats *st = &z->slot[s];
        char pfx[32];
        fprintf(f, "S %u rd_pages %lu wr_pages %lu rd_bytes %lu wr_bytes %lu resets %lu erases %lu "
                "blocks_now %lu blocks_peak %lu zones_now %lu zones_peak %lu "
                "cls_HW %lu cls_CW %lu cls_HR %lu cls_CR %lu buf_hits %lu\n",
                s, st->rd_pages, st->wr_pages, st->rd_bytes, st->wr_bytes, st->resets, st->erases,
                st->blocks_now, st->blocks_peak, st->zones_nonempty_now, st->zones_nonempty_peak,
                st->cls_pages[0], st->cls_pages[1], st->cls_pages[2], st->cls_pages[3], st->buf_hits);
        snprintf(pfx, sizeof(pfx), "H %u rd", s);
        dump_hist(f, pfx, &st->rd);
        snprintf(pfx, sizeof(pfx), "H %u wr", s);
        dump_hist(f, pfx, &st->wr);
        snprintf(pfx, sizeof(pfx), "H %u rst", s);
        dump_hist(f, pfx, &st->rst);
    }
    dump_hist(f, "E11", &z->e11);
    fprintf(f, "L");
    for (uint64_t i = 0; i < z->nzones; i++) {
        if (z->zones[i].pages_started) {
            fprintf(f, " %lu:%s", i, cls_name[z->zones[i].label & 3]);
        }
    }
    fputc('\n', f);
    /* per-chip erase spread (wear) */
    uint64_t emax = 0, esum = 0;
    for (uint64_t b = 0; b < (uint64_t)z->nplanes * z->nblk; b++) {
        emax = umax(emax, z->blk_erase[b]);
        esum += z->blk_erase[b];
    }
    fprintf(f, "W erase_sum %lu erase_max %lu\n", esum, emax);
    if (dynamic_scheme(z)) {
        /* P <slot> <blocks held on chip index 0..nchip-1 of every channel> */
        for (uint32_t sl = 0; sl < z->nslots; sl++) {
            fprintf(f, "P %u", sl);
            for (uint32_t c = 0; c < z->nchip && c < 16; c++) {
                fprintf(f, " %u", z->slot_chip[sl][c]);
            }
            fprintf(f, "\n");
        }
    }
    fclose(f);
    rename(tmp, z->stats_path);
}

static void *z2r_stats_thread(void *arg)
{
    Z2R *z = arg;
    while (!z->stop) {
        z2r_dump(z);
        usleep(500 * 1000);
    }
    return NULL;
}

/* -------------------------------------------------------------- init */

static int parse_class(const char *s)
{
    for (int c = 0; c < Z2R_NCLASS; c++) {
        if (!strncmp(s, cls_name[c], 2)) {
            return c;
        }
    }
    return -1;
}

static double measure_tsc(void)
{
    uint64_t c0 = __rdtsc(), t0 = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
    usleep(100000);
    uint64_t c1 = __rdtsc(), t1 = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
    return (double)(c1 - c0) / (double)(t1 - t0);
}

int z2r_init(FemuCtrl *n)
{
    Z2R *z;
    NvmeNamespace *ns = &n->namespaces[0];
    uint32_t lbasz = 1 << zns_ns_lbads(ns);

    if (!n->z2r_scheme) {
        n->z2r = NULL;
        return 0;
    }
    z = n->z2r = g_new0(Z2R, 1);
    z->lbasz = lbasz;
    z->scheme = n->z2r_scheme;
    z->nch = n->z2r_nch;
    z->nchip = n->z2r_nchip;
    z->npl = n->z2r_npl;
    z->nblk = n->z2r_nblk;
    z->pg_bytes = 16 * KiB;
    z->ppb = (uint64_t)n->z2r_blk_mb * MiB / z->pg_bytes;
    z->nplanes = z->nch * z->nchip * z->npl;
    z->nchips_total = z->nch * z->nchip;
    z->zone_sectors = n->zone_size;
    z->zone_pages = n->zone_size * lbasz / z->pg_bytes;
    z->nzones = n->num_zones;
    z->nslots = n->z2r_nslots;
    z->zones_per_slot = z->nzones / z->nslots;
    z->t_rd = n->z2r_rd_us * 1000ULL;
    z->t_wr = n->z2r_wr_us * 1000ULL;
    z->t_er = n->z2r_er_us * 1000ULL;
    z->xfer_ns_per_kib = n->z2r_xfer_mbps ? (1000000000ULL * 1024 / ((uint64_t)n->z2r_xfer_mbps * MiB)) : 0;
    z->indep_plane = n->z2r_indep_plane;
    z->online = n->z2r_online;
    z->inherit = n->z2r_inherit;
    z->k_hot = n->z2r_k_hot;
    z->k_cold = n->z2r_k_cold;
    z->ezns_s = n->z2r_ezns_s;
    z->ckpt_c = n->z2r_ckpt;
    z->tick_ns = n->z2r_tick_ms * 1000000ULL;
    z->hot_pct = n->z2r_hot_pct;
    z->rd_pct = n->z2r_rd_pct ? n->z2r_rd_pct : 100;
    z->elastic = n->z2r_elastic;
    z->adaptk = n->z2r_adaptk;
    z->l2chip = n->z2r_l2chip;
    z->jit_bus = n->z2r_jit_bus;
    z->mporder = n->z2r_mporder;
    z->propcols = n->z2r_propcols;
    z->ogroup = n->z2r_ogroup;
    z->rstaware = n->z2r_rstaware;
    z->elastic2 = n->z2r_elastic2 || n->z2r_elastic3;
    z->elastic2_all = n->z2r_elastic2;
    z->elastic4 = n->z2r_elastic4;
    z->rdguard = n->z2r_rdguard;
    z->rdside = n->z2r_rdside;
    z->rstnr = n->z2r_rstnr;
    z->rdg_cross = n->z2r_rdg_cross;
    z->rst_lim = (uint64_t)n->z2r_rst_lim_mb * 1048576 / z->pg_bytes;
    z->defcr = n->z2r_defcr;
    if (z->elastic4) {
        z->elastic2 = true;
    }
    z->gRst = g_new0(uint64_t, n->num_zones + 1);
    z->gUnr = g_new0(uint64_t, n->num_zones + 1);
    z->fastup = n->z2r_fastup;
    z->gAcur = g_new0(uint64_t, n->num_zones + 1);
    z->glabel = g_new(int8_t, n->num_zones + 1);
    memset(z->glabel, -1, n->num_zones + 1);
    z->gA = g_new0(uint64_t, n->num_zones + 1);
    z->gR = g_new0(uint64_t, n->num_zones + 1);
    z->pack = n->z2r_pack ? n->z2r_pack : 1;
    z->mu = n->z2r_mu ? n->z2r_mu : 4;
    z->e11_on = n->z2r_e11;
    z->verify = n->z2r_verify;

    uint64_t phys = (uint64_t)z->nplanes * z->nblk * z->ppb * z->pg_bytes;
    uint64_t logical = (uint64_t)n->memsz * MiB;
    if (phys != logical || z->ckpt_c % 32 || z->nslots > Z2R_MAX_SLOTS || z->nzones % z->nslots ||
        z->npl > 32 || z->nchips_total > 4096) {
        Z2R_LOG("bad geometry: phys %lu B != devsz %lu B, or C %% 32, or slots", phys, logical);
        abort();
    }
    if (z->scheme == Z2R_SCH_BLB && z->zone_pages != (uint64_t)z->nplanes * z->ppb) {
        Z2R_LOG("BL-B needs zone = one block per plane: zone %lu pages, planes x ppb %lu",
                z->zone_pages, (uint64_t)z->nplanes * z->ppb);
        abort();
    }
    /* offline labels, one per slot: "HW/CR/HR/CW" (QEMU -device options cannot contain commas) */
    for (uint32_t s = 0; s < Z2R_MAX_SLOTS; s++) {
        z->offline_label[s] = -1;        /* no tenant */
    }
    if (n->z2r_labels) {
        const char *p = n->z2r_labels;
        for (uint32_t s = 0; s < z->nslots && *p; s++) {
            int c = parse_class(p);
            double wt = (p[0] && p[1] && p[2] == '=') ? strtod(p + 3, NULL) : 1.0;
            if (c >= 0) {
                z->class_w[c] += wt;
                z->offline_label[s] = c;
                z->side_static[side_of(c)] = true;
                z->class_static[c] = true;
                z->ha_rd[s] = (c == Z2R_HR || c == Z2R_CR);
            }
            while (*p && *p != ',' && *p != '/' && *p != ':') {
                p++;
            }
            if (*p) {
                p++;
            }
        }
    }

    z->ch_next = g_new0(uint64_t, z->nch);
    if (z->jit_bus) {
        z->busmap = g_new0(uint64_t *, z->nch);
        z->busbase = g_new0(uint64_t, z->nch);
        for (uint32_t c = 0; c < z->nch; c++) {
            z->busmap[c] = g_malloc0(Z2R_BUS_SLOTS / 8);
            z->busbase[c] = qemu_clock_get_ns(QEMU_CLOCK_REALTIME) / Z2R_BUS_SLOT_NS;
        }
    }
    z->chip_next = g_new0(uint64_t, z->nchips_total);
    z->pl_next = g_new0(uint64_t, z->nplanes);
    z->blk_erase = g_new0(uint64_t, (uint64_t)z->nplanes * z->nblk);
    z->planes = g_new0(Z2RPlane, z->nplanes);
    for (uint32_t p = 0; p < z->nplanes; p++) {
        z->planes[p].freeq = g_new0(uint32_t, z->nblk);
        for (uint32_t b = 0; b < z->nblk; b++) {
            z->planes[p].freeq[b] = b;
        }
        z->planes[p].cnt = z->nblk;
    }
    /* Layer 1: the low half of every channel's chips is the write side, the high half the
     * read side. Layer 2: hot and cold pools of one side walk its planes in opposite order. */
    uint32_t half = z->nchip / 2 ? z->nchip / 2 : 1;
    if (z->propcols && !z->online && z->scheme == Z2R_SCH_Z2R) {
        /* load-proportional chips: unit u = chip (u / nch) of channel (u % nch), so consecutive units
         * spread over channels; each labeled class gets units in proportion to its tenants' cost
         * (at least one), write classes first, read classes last */
        uint32_t U = z->nchips_total;
        static const int ord[4] = { Z2R_HW, Z2R_CW, Z2R_CR, Z2R_HR };
        double tot = 0, share[4] = { 0 };
        int cols[4] = { 0 }, np = 0, sum = 0;
        /* square-root rule: a class gets chips in proportion to sqrt(cost), which leaves light classes
         * headroom (their queueing grows with utilization) and still gives heavy classes most chips */
        double sw[4] = { 0 };
        for (int c = 0; c < 4; c++) {
            if (z->class_w[c] > 0) {
                sw[c] = sqrt(z->class_w[c]);
                tot += sw[c];
                np++;
            }
        }
        for (int c = 0; c < 4 && np; c++) {
            if (z->class_w[c] > 0) {
                share[c] = sw[c] / tot * U;
                cols[c] = share[c] < 1 ? 1 : (int)share[c];
                sum += cols[c];
            }
        }
        while (np && sum > (int)U) {          /* take from the class most above its share */
            int b = -1;
            for (int c = 0; c < 4; c++) {
                if (cols[c] > 1 && (b < 0 || cols[c] - share[c] > cols[b] - share[b])) {
                    b = c;
                }
            }
            if (b < 0) {
                break;
            }
            cols[b]--;
            sum--;
        }
        while (np && sum < (int)U) {          /* give to the class most below its share */
            int b = -1;
            for (int c = 0; c < 4; c++) {
                if (cols[c] && (b < 0 || share[c] - cols[c] > share[b] - cols[b])) {
                    b = c;
                }
            }
            cols[b]++;
            sum++;
        }
        uint32_t lo = 0;
        for (int i = 0; i < 4; i++) {
            int c = ord[i];
            if (cols[c]) {
                Z2RPool *pool = &z->pool[c];
                uint32_t k = 0;
                pool->n = cols[c] * z->npl;
                pool->pl = g_new0(uint32_t, pool->n);
                pool->cur = 0;
                pool->last = -1;
                for (uint32_t pl = 0; pl < z->npl; pl++) {
                    for (uint32_t u = lo; u < lo + cols[c]; u++) {
                        pool->pl[k++] = plane_id(z, u % z->nch, u / z->nch, pl);
                    }
                }
                Z2R_LOG("propcols: class %s weight %.3f -> %d chips (units [%u,%u))", cls_name[c],
                        z->class_w[c], cols[c], lo, lo + cols[c]);
                lo += cols[c];
            }
        }
        for (int c = 0; c < 4; c++) {                /* unlabeled classes share a labeled pool */
            if (!cols[c]) {
                int src = -1;
                for (int d = 0; d < 4; d++) {
                    if (cols[d] && (src < 0 || side_of(d) == side_of(c))) {
                        src = d;
                    }
                }
                if (src < 0) {
                    pool_build(z, &z->pool[c], 0, z->nchip, false);   /* no labels at all */
                } else {
                    z->pool[c] = z->pool[src];
                    z->pool[c].cur = 0;
                }
            }
        }
        z->elastic = false;
    } else if (z->l2chip && half >= 2) {
        /* Layer 2 by chip: under A2 planes of one chip do not isolate, so hot and cold classes
         * of a side get disjoint chips (the elastic rule lends a pool's chips while it is idle) */
        uint32_t q = half / 2;
        pool_build(z, &z->pool[Z2R_HW], 0, q, false);
        pool_build(z, &z->pool[Z2R_CW], q, half, false);
        pool_build(z, &z->pool[Z2R_HR], z->nchip - half, z->nchip - half + q, false);
        pool_build(z, &z->pool[Z2R_CR], z->nchip - half + q, z->nchip, false);
    } else {
        pool_build(z, &z->pool[Z2R_HW], 0, half, false);
        pool_build(z, &z->pool[Z2R_CW], 0, half, true);
        pool_build(z, &z->pool[Z2R_HR], z->nchip - half, z->nchip, false);
        pool_build(z, &z->pool[Z2R_CR], z->nchip - half, z->nchip, true);
    }
    for (int c = 0; c < Z2R_NCLASS; c++) {
        z->pool_chips[c] = 0;
        for (uint32_t i = 0; i < z->pool[c].n; i++) {
            z->pool_chips[c] |= 1u << (pl_chip(z, z->pool[c].pl[i]) % z->nchip & 15);
        }
    }
    /* eZNS*: all planes in BL-B small-zone order (q -> ch fastest, then chip, then plane) */
    z->all.n = z->nplanes;
    z->all.pl = g_new0(uint32_t, z->nplanes);
    z->all.last = -1;
    for (uint32_t q = 0; q < z->nplanes; q++) {
        z->all.pl[q] = plane_id(z, q % z->nch, (q / z->nch) % z->nchip, q / z->nch / z->nchip);
    }

    z->zones = g_new0(Z2RZone, z->nzones);
    for (uint64_t i = 0; i < z->nzones; i++) {
        Z2RZone *zn = &z->zones[i];
        zn->slot = i / z->zones_per_slot;
        zn->tag = g_new0(uint64_t, z->zone_pages / 32 + 1);
        zn->ckpt = g_malloc0(sizeof(*zn->ckpt) * (z->zone_pages / z->ckpt_c + 1));
        zn->label = zone_default_label(z, zn);
        zn->last_label = -1;
        if (z->verify) {
            zn->vr = g_new0(uint32_t, z->zone_pages);
        }
        for (int c = 0; c < Z2R_NCLASS; c++) {
            bool hot = (c == Z2R_HW || c == Z2R_HR);
            zn->g[c].k = (z->scheme == Z2R_SCH_Z2R) ? (hot ? z->k_hot : z->k_cold) : z->ezns_s;
        }
    }
    z->tsc_per_ns = measure_tsc();
    z->last_tick = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);

    Z2R_LOG("scheme %d geometry %ux%ux%u planes x %u blocks x %u pages (16 KiB); zone %lu pages; "
            "%lu zones, %u slots; t_r/t_w/t_e %lu/%lu/%lu ns; bus %lu ns/KiB; indep_plane %d; "
            "online %d inherit %d; k hot/cold %u/%u; eZNS S %u; C %u; tick %lu ms; hot %u%%; "
            "pack %u; mu %u; labels %s",
            z->scheme, z->nch, z->nchip, z->npl, z->nblk, z->ppb, z->zone_pages, z->nzones,
            z->nslots, z->t_rd, z->t_wr, z->t_er, z->xfer_ns_per_kib, z->indep_plane, z->online,
            z->inherit, z->k_hot, z->k_cold, z->ezns_s, z->ckpt_c, z->tick_ns / 1000000,
            z->hot_pct, z->pack, z->mu, n->z2r_labels ? n->z2r_labels : "-");

    if (n->z2r_stats) {
        z->stats_path = g_strdup(n->z2r_stats);
        qemu_thread_create(&z->stats_thread, "z2r-stats", z2r_stats_thread, z, QEMU_THREAD_JOINABLE);
    }
    return 0;
}
