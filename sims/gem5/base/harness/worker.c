/*
 * mlps-gem5-worker - demand-skalierter Rechenkern fuer den gem5-SE-Lauf im
 * util/tlm-Top (R7, D68). Gegenstueck zum Renode-Gast (renode-worker.c) bzw.
 * zu den DRAMSys-Zugriffsbatches: argv[1] = Arbeitseinheiten (units),
 * argv[2] = Speicher-Stride in Bytes.
 *
 * FREESTANDING (Befund 14./15. Anlauf): der statische libc-Start nutzt
 * LDXR/STXR-Atomics, und deren LLSC-Requests togglen im util/tlm-Pfad eine
 * getExtraData-Assertion tief im gem5-Core (upstream-Demos fuhren nie echte
 * SE-Binaries). Ohne libc gibt es keine Atomics, kein TLS, kein rseq -
 * exakt die bare-Kernel-Philosophie des Renode-Gasts. Eigenes _start liest
 * argc/argv vom SE-Stack, Exit via svc #0 (aarch64: x8=93, exit).
 *
 * Jede Arbeitseinheit macht einen Lese-Modifizier-Schreib-Zugriff auf ein
 * Feld mit dem gewaehlten Stride (Wrap am Feldende) plus etwas ALU-Arbeit
 * (xorshift) - der Speicherverkehr laeuft durch den TLM-Transaktor in die
 * SystemC-Seite, gem5 misst die zyklennahe Zeit.
 *
 * Determinismus: datenunabhaengige Schleife, feste Adressfolge, keine
 * Syscalls in der Messschleife -> gleiche argv ergeben dieselbe Tickzahl.
 * Build: aarch64-linux-gnu-gcc -static -nostdlib -O2
 */

typedef unsigned long long u64;

#define ARENA_BYTES (4u * 1024u * 1024u) /* 4 MiB: groesser als L2-typisch */

static volatile u64 arena[ARENA_BYTES / sizeof(u64)];

/*
 * .data-Anker (Befund 18. Anlauf): ohne initialisierte RW-Daten erzeugt der
 * Linker ein reines .bss-LOAD-Segment mit filesz=0 und p_offset HINTER dem
 * Dateiende (1808 B, Offset 0xfe8) - gem5s Loader prueft offset+size gegen
 * die Dateigroesse und panikt ("Segment outside the bounds of the image
 * data"). Ein einziges initialisiertes Wort macht das Segment im File real.
 */
static volatile u64 dataAnchor = 0x4d4c5053ull; /* "MLPS" */

static u64 parse_u64(const char* s)
{
    u64 v = 0;
    while (*s >= '0' && *s <= '9') {
        v = v * 10u + (u64)(*s++ - '0');
    }
    return v;
}

static void work(u64 units, u64 stride)
{
    u64 idxStep = stride / sizeof(u64);
    if (idxStep == 0) {
        idxStep = 1u;
    }
    u64 x = 0x9E3779B97F4A7C15ull ^ dataAnchor; /* fester Seed + Anker-Referenz */
    u64 idx = 0;
    const u64 slots = ARENA_BYTES / sizeof(u64);
    for (u64 i = 0; i < units; i++) {
        /* xorshift64 - ALU-Anteil je Einheit */
        x ^= x << 13;
        x ^= x >> 7;
        x ^= x << 17;
        /* Speicher-Anteil: RMW mit Stride, Wrap am Feldende */
        arena[idx] = arena[idx] + x;
        idx += idxStep;
        if (idx >= slots) {
            idx -= slots;
        }
    }
}

/* SE-Stack beim Entry: sp[0]=argc, sp[1..]=argv. */
void start_c(long* sp)
{
    long argc = sp[0];
    char** argv = (char**)(sp + 1);
    u64 units = (argc > 1) ? parse_u64(argv[1]) : 1000u;
    u64 stride = (argc > 2) ? parse_u64(argv[2]) : 64u;
    if (stride == 0) {
        stride = 64u;
    }
    work(units, stride);
    /* exit(arena[0] & 0x7f) - Ergebnis "verbrauchen" + sauberer SE-Exit. */
    register long x0 __asm__("x0") = (long)(arena[0] & 0x7f);
    register long x8 __asm__("x8") = 93; /* aarch64 __NR_exit */
    __asm__ volatile("svc #0" ::"r"(x0), "r"(x8) : "memory");
    for (;;) { /* nicht erreicht */
    }
}

__asm__(".global _start\n"
        "_start:\n"
        "    mov x0, sp\n"
        "    b   start_c\n");
