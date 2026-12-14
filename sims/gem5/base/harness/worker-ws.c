/*
 * mlps-gem5-worker-ws - the demand-scaled kernel of worker.c with a working set
 * (LR4, E55). argv[1] = work units, argv[2] = stride in bytes, argv[3] = working
 * set in bytes: the read-modify-write accesses wrap at the end of the working set
 * instead of the end of the 4 MiB arena, so a job whose working set fits into the
 * caches hits them after its first pass and a larger one keeps missing. Without
 * argv[3] (or 0) it wraps at the arena like worker.c.
 *
 * A separate binary, so that worker.c and the times of every existing gem5 run stay
 * byte-identical (E23). Same freestanding build as worker.c (own _start, exit via
 * svc #0, see there). Deterministic: data-independent loop, fixed address sequence.
 * Build: aarch64-linux-gnu-gcc -static -no-pie -nostartfiles -O2 -ffp-contract=off
 */

typedef unsigned long long u64;

#define ARENA_BYTES (4u * 1024u * 1024u) /* 4 MiB: larger than the L2 */

static volatile u64 arena[ARENA_BYTES / sizeof(u64)];

/* .data anchor as in worker.c: gem5's loader needs a real RW segment in the file. */
static volatile u64 dataAnchor = 0x4d4c5053ull; /* "MLPS" */

static u64 parse_u64(const char* s)
{
    u64 v = 0;
    while (*s >= '0' && *s <= '9') {
        v = v * 10u + (u64)(*s++ - '0');
    }
    return v;
}

static void work(u64 units, u64 stride, u64 workset)
{
    u64 idxStep = stride / sizeof(u64);
    if (idxStep == 0) {
        idxStep = 1u;
    }
    u64 slots = ARENA_BYTES / sizeof(u64);
    if (workset > 0 && workset < ARENA_BYTES) {
        slots = workset / sizeof(u64);
        if (slots < idxStep) {
            slots = idxStep; /* at least one access per pass */
        }
    }
    u64 x = 0x9E3779B97F4A7C15ull ^ dataAnchor;
    u64 idx = 0;
    for (u64 i = 0; i < units; i++) {
        /* xorshift64 - ALU part per unit */
        x ^= x << 13;
        x ^= x >> 7;
        x ^= x << 17;
        /* memory part: RMW with the stride, wrap at the end of the working set */
        arena[idx] = arena[idx] + x;
        idx += idxStep;
        if (idx >= slots) {
            idx -= slots;
        }
    }
}

/* SE stack at entry: sp[0]=argc, sp[1..]=argv. */
void start_c(long* sp)
{
    long argc = sp[0];
    char** argv = (char**)(sp + 1);
    u64 units = (argc > 1) ? parse_u64(argv[1]) : 1000u;
    u64 stride = (argc > 2) ? parse_u64(argv[2]) : 64u;
    u64 workset = (argc > 3) ? parse_u64(argv[3]) : 0u;
    if (stride == 0) {
        stride = 64u;
    }
    work(units, stride, workset);
    register long x0 __asm__("x0") = (long)(arena[0] & 0x7f);
    register long x8 __asm__("x8") = 93; /* aarch64 __NR_exit */
    __asm__ volatile("svc #0" ::"r"(x0), "r"(x8) : "memory");
    for (;;) { /* not reached */
    }
}

__asm__(".global _start\n"
        "_start:\n"
        "    mov x0, sp\n"
        "    b   start_c\n");
