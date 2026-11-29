#ifndef __FEMU_Z2R_H
#define __FEMU_Z2R_H

/*
 * Z2R: zone-to-resource mapping study for ZNS SSDs (CCGrid 2027).
 *
 * This module replaces ConfZNS' static arithmetic zone->plane mapping with an explicit
 * flash geometry (channel / chip / plane / block / 16 KiB page) and one of several
 * zone-to-resource mapping schemes:
 *
 *   BL-C  channel-level   each tenant slot owns nch/4 channels
 *   CP    chip-level      each tenant slot owns nchip/4 chips in every channel (shares buses)
 *   PL    plane-level     each tenant slot owns npl/4 planes in every chip (shares chips)
 *   BL-B  block-level     zone = one block on every plane (full-device superblock)
 *   MU    ConfZNS MU-n    zone spans n chips, zone z uses chip group z mod (nchips/n)
 *   Z2R   on-demand block allocation with four dispatch pools and ZSSG addressing
 *   eZNS* host striping over one-block zones (emulated in the device), S blocks wide
 *   eZNS*+M  eZNS* whose stripes keep read-dominant and write-dominant tenants on
 *            disjoint chips (the host learns the mapping)
 *
 * Host data still lives in the linear DRAM backend; the mapping only decides which
 * flash resources a request occupies (timing) and how much capacity a tenant holds.
 *
 * Timing model (FCFS reservation, like FEMU/ConfZNS):
 *   A1  chips of one channel serialize data transfers on the channel bus
 *   A2  one command/address register per chip: operations on different planes of a
 *       chip serialize unless they form one multi-plane operation (same op, distinct
 *       planes, issued by one request). indep_plane=1 relaxes A2 for reads only:
 *       a read occupies its plane; program/erase still occupy the whole chip.
 *   A3  16 KiB pages programmed independently; a partially filled page waits in the
 *       controller write buffer and is programmed by the write that completes it.
 */


#define Z2R_NCLASS 4
enum { Z2R_HW = 0, Z2R_CW = 1, Z2R_HR = 2, Z2R_CR = 3 };

enum z2r_scheme {
    Z2R_SCH_LEGACY = 0, /* untouched ConfZNS timing */
    Z2R_SCH_BLC = 1,
    Z2R_SCH_CP = 2,
    Z2R_SCH_PL = 3,
    Z2R_SCH_BLB = 4,
    Z2R_SCH_Z2R = 5,
    Z2R_SCH_MU = 6,
    Z2R_SCH_EZNS = 7,
    Z2R_SCH_EZNSM = 8,
};

#define Z2R_MAX_SLOTS 16
#define Z2R_HBUCKETS (48 * 16) /* log2 x 16 linear sub-buckets, ns */

typedef struct Z2RHist {
    uint64_t cnt;
    uint64_t sum;
    uint64_t b[Z2R_HBUCKETS];
} Z2RHist;

typedef struct Z2RSlotStats {
    Z2RHist rd, wr, rst;
    uint64_t rd_pages, wr_pages;   /* flash pages read / appended (A, R totals) */
    uint64_t rd_bytes, wr_bytes;
    uint64_t resets, erases;
    uint64_t blocks_now, blocks_peak; /* blocks held (Z2R/eZNS) */
    uint64_t zones_nonempty_now, zones_nonempty_peak;
    uint64_t cls_pages[Z2R_NCLASS];  /* pages written per class (Z2R) */
    uint64_t buf_hits;
} Z2RSlotStats;

typedef struct Z2RStripe {
    uint64_t r0;        /* first group offset in this stripe */
    uint32_t b0;        /* index of its first block in Z2RGroup.blk */
    uint32_t k;         /* width */
} Z2RStripe;

typedef struct Z2RGroup {
    uint32_t *blk;      /* global block ids, stripe-ordered */
    uint32_t nblk, cap;
    uint32_t k;         /* width of the next stripe */
    uint64_t wp;        /* pages in this group */
    Z2RStripe *st;      /* stripe table (a handful of entries per group, not per page) */
    uint32_t nst, stcap;
    uint64_t st_t0;     /* when the current stripe was allocated */
} Z2RGroup;

typedef struct Z2RZone {
    uint32_t slot;
    uint64_t pages_started;       /* flash pages that received at least one sector */
    uint64_t pages_done;          /* flash pages programmed (complete) */
    uint64_t *tag;                /* packed 2-bit class tags, 32 per word */
    uint32_t (*ckpt)[Z2R_NCLASS]; /* group counts before page i*C */
    Z2RGroup g[Z2R_NCLASS];
    /* monitor (zone label) */
    uint64_t A, R;                /* window counters (pages), halved every tick */
    int8_t label;                 /* current write label */
    int8_t last_label;            /* label of the previous incarnation (inherit) */
    uint64_t touched_blocks;      /* fixed schemes: blocks with data */
    uint32_t *vr;                 /* verify mode: group offset recorded at write time */
} Z2RZone;

typedef struct Z2RPool {
    uint32_t *pl;   /* plane ids */
    uint32_t n;
    uint32_t cur;
    int32_t last;   /* last plane handed out */
} Z2RPool;

typedef struct Z2RPlane {
    uint32_t *freeq;    /* FIFO of free block indices (within plane) */
    uint32_t head, cnt;
} Z2RPlane;

typedef struct Z2R {
    /* params */
    int scheme;
    uint32_t nch, nchip, npl, nblk, ppb; /* ppb = 16 KiB pages per block */
    uint32_t nplanes, nchips_total;
    uint64_t pg_bytes;
    uint32_t lbasz;                      /* host LBA size, bytes */
    uint64_t zone_pages, nzones, zone_sectors;
    uint32_t nslots, zones_per_slot;
    uint64_t t_rd, t_wr, t_er;           /* ns */
    uint64_t xfer_ns_per_kib;            /* channel bus, ns per KiB */
    bool indep_plane;
    bool online;
    bool inherit;
    uint32_t k_hot, k_cold, ezns_s;
    uint32_t ckpt_c;
    uint64_t tick_ns;
    uint32_t hot_pct;
    uint32_t rd_pct;                     /* read-dominant if R*100 >= rd_pct*A */
    bool elastic;                        /* elastic Layer 1: use the other side while it is idle */
    bool adaptk;                         /* stripe width follows the group's write rate, k_cold..k_hot */
    bool l2chip;                         /* Layer 2 separates hot and cold classes by chip */
    bool jit_bus;                        /* gap-filling channel bus; write data moves just before its program */
    bool mporder;                        /* pools list planes chip by chip (multi-plane friendly stripes) */
    bool propcols;                       /* offline: chip columns per class in proportion to class cost */
    double class_w[Z2R_NCLASS];          /* offline label weights (cost) per class */
    uint32_t ogroup;                     /* online: label groups of this many neighbouring zones */
    int8_t *glabel;                      /* per zone group */
    uint64_t *gA, *gR;
    bool rstaware;                       /* online groups without recent resets count as read-dominant */
    bool elastic2;                       /* elastic lending rotates over all idle pools */
    bool elastic2_all;                   /* ... for every class (elastic2) or hot classes only (elastic3) */
    bool elastic4;                       /* elastic3 + cold classes never borrow while a hot class is active */
    uint64_t *gRst;                      /* per group: decayed reset count */
    uint32_t rdguard;                    /* online: a pool whose data got >= this many page reads in the
                                          * current or last tick is busy (not lent); 0 = writes only */
    bool defcr;                          /* online: data of a group without a label yet goes to CR */
    uint64_t class_rd[Z2R_NCLASS], class_rd_prev[Z2R_NCLASS]; /* page reads per class, this / last tick */
    uint64_t rdguard_blocks;             /* lending refused because the pool was read-active */
    uint32_t slot_chip[Z2R_MAX_SLOTS][16]; /* blocks held per slot per chip index in a channel */
    uint64_t chip_rd[16], chip_rd_prev[16]; /* page reads per chip index (all channels), this / last tick */
    uint32_t pool_chips[Z2R_NCLASS];     /* chip indices (bitmask) a class pool's planes are on */
    bool rdside;                         /* online: read data without read evidence never borrows write-side chips */
    bool rstnr;                          /* rstaware only for groups that are not being read */
    bool rdg_cross;                      /* rdguard only refuses lending across sides */
    uint64_t *gUnr;                      /* per group: pages programmed since its last reset */
    bool fastup;                         /* promote a Cold-W group to Hot-W within a tick */
    uint64_t hot_thr, fastups;           /* last tick's hot threshold (cost units) */
    uint64_t *gAcur;                     /* per group: pages programmed in the current tick */
    uint64_t rst_lim;                    /* rstaware stops assuming a load after this many pages (0: never) */
    uint64_t **busmap;                   /* per channel: 1 us slots, ring of Z2R_BUS_SLOTS */
    uint64_t *busbase;                   /* per channel: first slot still tracked (absolute) */
    bool class_static[Z2R_NCLASS];       /* offline: some tenant has this label */
    uint64_t class_last[Z2R_NCLASS];     /* online: last program of a page of this class */
    uint64_t k_grow, k_shrink;           /* stripes widened / narrowed */
    bool side_static[2];                 /* offline: side 0 (write) / 1 (read) has a labeled tenant */
    uint64_t side_last[2];               /* online: last program of a page whose class is on the side */
    uint64_t now;                        /* time of the command being processed */
    uint64_t elastic_picks;              /* planes taken from the other side because it was idle */
    uint32_t pack, mu;
    int8_t offline_label[Z2R_MAX_SLOTS];
    bool ha_rd[Z2R_MAX_SLOTS];           /* eZNS*+M: slot is read-dominant */

    /* resources */
    uint64_t *ch_next, *chip_next, *pl_next;

    /* allocation */
    Z2RPlane *planes;
    Z2RPool pool[Z2R_NCLASS];
    Z2RPool all;          /* eZNS*: all planes in small-zone order */
    Z2RZone *zones;
    uint64_t *blk_erase;  /* per global block */

    /* monitor */
    uint64_t last_tick;

    /* stats */
    Z2RSlotStats slot[Z2R_MAX_SLOTS];
    Z2RHist e11;          /* ZSSG lookup time, ns x 16 (see z2r.c) */
    double tsc_per_ns;
    bool e11_on;
    bool verify;
    uint64_t verify_ok, verify_bad;
    uint64_t relabels;
    char *stats_path;
    QemuThread stats_thread;
    volatile bool stop;
} Z2R;

struct FemuCtrl;
struct NvmeZone;

int z2r_init(struct FemuCtrl *n);
uint64_t z2r_read(struct FemuCtrl *n, uint64_t slba, uint32_t nlb, uint64_t now);
uint64_t z2r_write(struct FemuCtrl *n, uint64_t slba, uint32_t nlb, uint64_t now);
uint64_t z2r_reset(struct FemuCtrl *n, uint32_t zidx, uint64_t now);

#endif
