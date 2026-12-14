/*
 * MlpsQueueingRs - queueing resource simulation as an FMI 3.0 CS FMU
 * (processor sharing, one active resource).
 *
 * MLPS profile v2 (decision D35 of the Eclipse prototype), backward
 * compatible with v1:
 *
 * v1 (setter semantics, D27/D31): set submitId (vr 1) first, then
 * submitDemand (vr 2); setting submitDemand enqueues. Completions as early
 * return from fmi3DoStep (completedId valid afterwards).
 *
 * v2 (event mode + clocks + binary, standard-conforming fmi3 pattern):
 *  - submission: in event mode set the binary descriptor (vr 8, 16 bytes LE:
 *    double id, double rawDemand), activate the input clock submitClock
 *    (vr 9); fmi3UpdateDiscreteStates enqueues and reports nextEventTime
 *    (next completion).
 *  - completion: fmi3DoStep stops at the event with earlyReturn AND
 *    eventHandlingNeeded; in event mode the output clock completedClock
 *    (vr 10) is active (read-once), completedId (vr 3) valid.
 *    Simultaneous completions yield further immediate events in the next
 *    fmi3DoStep (time progress 0) - same order as v1.
 * The profile is in the FMU manifest resources/mlps-profile.properties.
 *
 * Variables:
 *   vr 1  in  submitId          (v1) job id
 *   vr 2  in  submitDemand      (v1) raw demand; setting it enqueues!
 *   vr 3  out completedId       most recently completed job
 *   vr 4  out queueLength       jobs in the resource
 *   vr 5  out nextCompletion    absolute time of the next completion
 *                               (INF if empty) - for bridge wake-ups
 *   vr 6  out busy              0/1
 *   vr 7  in  processingRate    service time = demand / rate
 *   vr 8  in  submitJob         (v2) binary descriptor {id, rawDemand}
 *   vr 9  in  submitClock       (v2) input clock: trigger submission
 *   vr 10 out completedClock    (v2) output clock: completion
 *
 * Observables (E26, read-only; the MLPS extension GetObservables reads them
 * via modelDescription.xml). Counters run since the start of the instance,
 * means refer to the time since the start of observation (obs.start); they
 * do not change the simulation (own fields, no feedback):
 *   vr 11 submitted          enqueued jobs
 *   vr 12 completed          completed jobs
 *   vr 13 busyTime           time with at least one job [s]
 *   vr 14 queueArea          integral of the number of jobs over time [s]
 *   vr 15 elapsed            time since the start of observation [s]
 *   vr 16 utilizationMean    busyTime / elapsed
 *   vr 17 queueLengthMean    queueArea / elapsed
 *   vr 18 throughputMean     completed / elapsed [1/s]
 *   vr 19 remainingWork      sum of the remaining service times [s]
 *   vr 20 serviceTimeLast    service time of the most recently enqueued job [s]
 *   vr 21 serviceTimeMean    mean service time [s]
 *   vr 22 serviceTimeMax     largest service time [s]
 *   vr 23 demandLast         raw demand of the most recently enqueued job
 *   vr 24 demandTotal        sum of the raw demands
 *   vr 25 responseTimeLast   residence time of the most recently completed job [s]
 *   vr 26 responseTimeMean   mean residence time (own jobs only) [s]
 *   vr 27 responseTimeMax    largest residence time [s]
 *   vr 28 ewmaDemand         EWMA mean of the demands (NaN without C7 aggregation)
 *   vr 29 processingRate     effective service rate
 */
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define EXPORT __declspec(dllexport)

typedef struct {
    double id;
    double remaining;
    double arrival;   /* E26: enqueue time; NaN for jobs taken over */
} Job;

/* E26: observation (counters and sums), independent of the simulation state. */
typedef struct {
    double start;
    double submitted;
    double completed;
    double busyTime;
    double queueArea;
    double serviceLast;
    double serviceTotal;
    double serviceMax;
    double demandLast;
    double demandTotal;
    double responseLast;
    double responseTotal;
    double responseMax;
    double responseCount;
} Obs;

#define MAX_JOBS 4096

typedef struct {
    double time;
    Job jobs[MAX_JOBS];
    int jobCount;
    double pendingId;
    double completedId;
    double processingRate; /* vr 7; service time = demand / rate (as in the Slingshot RS) */
    /* --- MLPS profile v2 (event mode + clocks + binary, D35) --- */
    int eventModeUsed;      /* from fmi3InstantiateCoSimulation */
    int submitClockActive;  /* vr 9, input clock */
    int completedClockActive; /* vr 10, output clock (read-once) */
    int hasPendingBinary;
    double binId;           /* vr 8, binary descriptor {id, rawDemand} */
    double binDemand;
    /* --- C7 (D50): real abstraction gap coarse vs. detailed ---
     * If aggregateService != 0, coarse serves each job with the running EWMA
     * mean of the demands seen so far instead of the individual demand ->
     * resolves throughput (mean correct) but NOT contention (per-job
     * outliers/tail are lost). With uniform demands the EWMA converges to the
     * constant -> the old behavior (demand/rate) is kept. Default OFF (see
     * Instantiate): keeps the existing coarse<->detailed bit identity also
     * for non-uniform runs; for the C7/H1 experiments switch it on via the
     * env MLPS_COARSE_AGGREGATE=1. */
    int aggregateService;   /* 0 = demand/rate (old); 1 = EWMA */
    double ewmaAlpha;       /* smoothing (default 0.1) */
    double ewmaDemand;      /* running mean; valid from ewmaInit on */
    int ewmaInit;           /* 0 until the first demand seen */
    /* --- MLPSSYS1 (D69): deserializing a QEMU system state first keeps
     * remaining in DEMAND UNITS (Deserialize does not know the rate of the
     * target instance); fmi3SetFMUState then converts with the rate of the
     * RUNNING instance - so the coarse FMU builds its initial state itself
     * (units/rate) instead of taking over foreign service seconds. */
    int stateUnitsPending;  /* 1 = jobs[].remaining are still units */
    Obs obs;                /* E26: observables, belong to the instance */
} Instance;

/* E26: observe an enqueue (raw = raw demand, service = service time). */
static void obs_enqueue(Instance *inst, double raw, double service) {
    inst->obs.submitted += 1.0;
    inst->obs.demandLast = raw;
    inst->obs.demandTotal += raw;
    inst->obs.serviceLast = service;
    inst->obs.serviceTotal += service;
    if (service > inst->obs.serviceMax) {
        inst->obs.serviceMax = service;
    }
}

/* E26: observe a completion (job before removal). */
static void obs_complete(Instance *inst, const Job *job) {
    inst->obs.completed += 1.0;
    if (!isnan(job->arrival)) {
        const double r = inst->time - job->arrival;
        inst->obs.responseLast = r;
        inst->obs.responseTotal += r;
        inst->obs.responseCount += 1.0;
        if (r > inst->obs.responseMax) {
            inst->obs.responseMax = r;
        }
    }
}

static double obs_ratio(double a, double b) {
    return b > 0.0 ? a / b : NAN;
}

/* C7 (D50): effective demand for the service time. Without aggregation the
 * individual raw demand (old behavior, demand/rate). With aggregation the
 * running EWMA mean (start value = first demand) — resolves throughput, not
 * contention. The update happens exactly once per enqueue. */
static double effective_demand(Instance *inst, double rawDemand) {
    if (!inst->aggregateService) {
        return rawDemand;
    }
    if (!inst->ewmaInit) {
        inst->ewmaDemand = rawDemand;
        inst->ewmaInit = 1;
    } else {
        inst->ewmaDemand = inst->ewmaAlpha * rawDemand
                + (1.0 - inst->ewmaAlpha) * inst->ewmaDemand;
    }
    return inst->ewmaDemand;
}

static double next_completion_abs(const Instance *inst) {
    if (inst->jobCount == 0) {
        return INFINITY;
    }
    double minRemaining = inst->jobs[0].remaining;
    for (int i = 1; i < inst->jobCount; i++) {
        if (inst->jobs[i].remaining < minRemaining) {
            minRemaining = inst->jobs[i].remaining;
        }
    }
    /* processor sharing: all jobs share the resource */
    return inst->time + minRemaining * inst->jobCount;
}

/* Advance time by dt; returns 1 if a job completed meanwhile
 * (the instance time then stands at the completion time). */
static int advance(Instance *inst, double targetTime) {
    while (inst->time < targetTime) {
        if (inst->jobCount == 0) {
            inst->time = targetTime;
            return 0;
        }
        const double completion = next_completion_abs(inst);
        const double dt = (completion <= targetTime ? completion : targetTime) - inst->time;
        const double share = dt / inst->jobCount;
        for (int i = 0; i < inst->jobCount; i++) {
            inst->jobs[i].remaining -= share;
        }
        inst->time += dt;
        inst->obs.busyTime += dt;                              /* E26 */
        inst->obs.queueArea += dt * (double) inst->jobCount;   /* E26 */
        if (completion <= targetTime) {
            /* remove the earliest finished job (stable: smallest index) */
            int done = 0;
            for (int i = 1; i < inst->jobCount; i++) {
                if (inst->jobs[i].remaining < inst->jobs[done].remaining) {
                    done = i;
                }
            }
            obs_complete(inst, &inst->jobs[done]);             /* E26 */
            inst->completedId = inst->jobs[done].id;
            for (int i = done; i < inst->jobCount - 1; i++) {
                inst->jobs[i] = inst->jobs[i + 1];
            }
            inst->jobCount--;
            return 1;
        }
    }
    return 0;
}

EXPORT void *fmi3InstantiateCoSimulation(const char *instanceName, const char *instantiationToken,
        const char *resourcePath, int visible, int loggingOn, int eventModeUsed, int earlyReturnAllowed,
        const uint32_t *requiredIntermediateVariables, size_t nRequiredIntermediateVariables,
        void *instanceEnvironment, void *logMessage, void *intermediateUpdate) {
    (void) instanceName; (void) instantiationToken; (void) resourcePath; (void) visible;
    (void) loggingOn; (void) earlyReturnAllowed;
    (void) requiredIntermediateVariables; (void) nRequiredIntermediateVariables;
    (void) instanceEnvironment; (void) logMessage; (void) intermediateUpdate;
    Instance *inst = (Instance *) calloc(1, sizeof(Instance));
    if (inst != NULL) {
        inst->completedId = -1.0;
        inst->pendingId = -1.0;
        inst->processingRate = 1.0;
        inst->eventModeUsed = eventModeUsed; /* v2 if the master uses it */
        /* C7 (D50): EWMA aggregation controlled via env. Default OFF, so that
         * existing runs stay unchanged; for the C7/H1 experiments
         * MLPS_COARSE_AGGREGATE=1 (and optionally MLPS_COARSE_ALPHA=0.1). */
        const char *agg = getenv("MLPS_COARSE_AGGREGATE");
        inst->aggregateService = (agg != NULL && agg[0] != '0' && agg[0] != '\0'
                && agg[0] != 'f' && agg[0] != 'F') ? 1 : 0;
        const char *alpha = getenv("MLPS_COARSE_ALPHA");
        inst->ewmaAlpha = (alpha != NULL) ? atof(alpha) : 0.1;
        if (!(inst->ewmaAlpha > 0.0 && inst->ewmaAlpha <= 1.0)) {
            inst->ewmaAlpha = 0.1;
        }
        inst->ewmaDemand = 0.0;
        inst->ewmaInit = 0;
    }
    return inst;
}

EXPORT void fmi3FreeInstance(void *instance) {
    free(instance);
}

EXPORT int fmi3EnterInitializationMode(void *instance, int toleranceDefined, double tolerance,
        double startTime, int stopTimeDefined, double stopTime) {
    (void) toleranceDefined; (void) tolerance; (void) stopTimeDefined; (void) stopTime;
    ((Instance *) instance)->time = startTime;
    ((Instance *) instance)->obs.start = startTime;   /* E26 */
    return 0;
}

EXPORT int fmi3ExitInitializationMode(void *instance) {
    (void) instance;
    return 0;
}

EXPORT int fmi3Terminate(void *instance) {
    (void) instance;
    return 0;
}

EXPORT int fmi3DoStep(void *instance, double currentCommunicationPoint, double communicationStepSize,
        int noSetFMUStatePriorToCurrentPoint, char *eventHandlingNeeded, char *terminateSimulation,
        char *earlyReturn, double *lastSuccessfulTime) {
    (void) noSetFMUStatePriorToCurrentPoint;
    Instance *inst = (Instance *) instance;
    (void) currentCommunicationPoint; /* the internal clock is authoritative */
    const double target = inst->time + communicationStepSize;
    const int completed = advance(inst, target);
    /* v2: report the event as the standard says (event mode needed),
     * activate the output clock; v1: early return only (master reads vr 3
     * directly). */
    *eventHandlingNeeded = (char) (inst->eventModeUsed && completed);
    *terminateSimulation = 0;
    *earlyReturn = (char) completed;
    *lastSuccessfulTime = inst->time;
    if (inst->eventModeUsed && completed) {
        inst->completedClockActive = 1;
    }
    return 0;
}

/* ---- MLPS profile v2 (D35): event mode + clocks + binary ---- */

EXPORT int fmi3EnterEventMode(void *instance) {
    (void) instance;
    return 0;
}

EXPORT int fmi3EnterStepMode(void *instance) {
    (void) instance;
    return 0;
}

EXPORT int fmi3SetClock(void *instance, const uint32_t *valueReferences, size_t nValueReferences,
        const char *values) {
    Instance *inst = (Instance *) instance;
    for (size_t i = 0; i < nValueReferences; i++) {
        if (valueReferences[i] == 9) {
            inst->submitClockActive = values[i] != 0;
        } else {
            return 3;
        }
    }
    return 0;
}

EXPORT int fmi3GetClock(void *instance, const uint32_t *valueReferences, size_t nValueReferences,
        char *values) {
    Instance *inst = (Instance *) instance;
    for (size_t i = 0; i < nValueReferences; i++) {
        if (valueReferences[i] == 10) {
            /* output clocks are read-once (FMI 3.0) */
            values[i] = (char) inst->completedClockActive;
            inst->completedClockActive = 0;
        } else {
            return 3;
        }
    }
    return 0;
}

EXPORT int fmi3SetBinary(void *instance, const uint32_t *valueReferences, size_t nValueReferences,
        const size_t *valueSizes, const uint8_t *const *values, size_t nValues) {
    (void) nValues;
    Instance *inst = (Instance *) instance;
    for (size_t i = 0; i < nValueReferences; i++) {
        if (valueReferences[i] != 8 || valueSizes[i] != 2 * sizeof(double)) {
            return 3;
        }
        memcpy(&inst->binId, values[i], sizeof(double));
        memcpy(&inst->binDemand, values[i] + sizeof(double), sizeof(double));
        inst->hasPendingBinary = 1;
    }
    return 0;
}

EXPORT int fmi3UpdateDiscreteStates(void *instance, char *discreteStatesNeedUpdate,
        char *terminateSimulation, char *nominalsOfContinuousStatesChanged,
        char *valuesOfContinuousStatesChanged, char *nextEventTimeDefined, double *nextEventTime) {
    Instance *inst = (Instance *) instance;
    if (inst->submitClockActive && inst->hasPendingBinary) {
        if (inst->jobCount >= MAX_JOBS) {
            return 3;
        }
        inst->jobs[inst->jobCount].id = inst->binId;
        /* C7 (D50): effective demand (raw or EWMA aggregated) / rate.
         * Without aggregation identical to v1 / AbstractActiveResource. */
        inst->jobs[inst->jobCount].remaining =
                effective_demand(inst, inst->binDemand) / inst->processingRate;
        inst->jobs[inst->jobCount].arrival = inst->time;                       /* E26 */
        obs_enqueue(inst, inst->binDemand, inst->jobs[inst->jobCount].remaining);
        inst->jobCount++;
        inst->submitClockActive = 0;
        inst->hasPendingBinary = 0;
    }
    *discreteStatesNeedUpdate = 0;
    *terminateSimulation = 0;
    *nominalsOfContinuousStatesChanged = 0;
    *valuesOfContinuousStatesChanged = 0;
    const double next = next_completion_abs(inst);
    *nextEventTimeDefined = (char) isfinite(next);
    *nextEventTime = next;
    return 0;
}

/* ---- FMUState (D33): state = copy of the instance; serialization in the
 * simulator-NEUTRAL text format "MLPSRS1 <clock> <n> <id>:<remainingSec> ..."
 * (remaining service times in seconds, rate-independent -> cross-injectable). */

EXPORT int fmi3GetFMUState(void *instance, void **state) {
    Instance *copy = (Instance *) malloc(sizeof(Instance));
    if (copy == NULL) {
        return 3;
    }
    memcpy(copy, instance, sizeof(Instance));
    *state = copy;
    return 0;
}

EXPORT int fmi3SetFMUState(void *instance, void *state) {
    Instance *inst = (Instance *) instance;
    /* Keep the configuration of the RUNNING instance: rate and v2 protocol
     * mode are no simulation state. Without keeping eventModeUsed an
     * injection would silently downgrade the FMU to v1 signaling (D36
     * finding: "early return without an active completedClock" after a
     * policy switch back). Reset transient v2 fields. */
    const double rate = inst->processingRate;
    const int evm = inst->eventModeUsed;
    const Obs obs = inst->obs;   /* E26: the observation belongs to the instance */
    /* E27 (finding E5.1): the C7 aggregation (MLPS_COARSE_AGGREGATE, -_ALPHA) is
     * configuration of the running instance and stays; before, it was off after
     * every injection. The running mean stays if the state brings none
     * (text state MLPSRS1/MLPSSYS1, i.e. every level switch). */
    const int agg = inst->aggregateService;
    const double alpha = inst->ewmaAlpha;
    const double ewma = inst->ewmaDemand;
    const int ewmaInit = inst->ewmaInit;
    memcpy(inst, state, sizeof(Instance));
    inst->processingRate = rate;
    inst->eventModeUsed = evm;
    inst->obs = obs;
    inst->aggregateService = agg;
    inst->ewmaAlpha = alpha;
    if (!inst->ewmaInit) {
        inst->ewmaDemand = ewma;
        inst->ewmaInit = ewmaInit;
    }
    if (inst->obs.submitted == 0.0 && inst->obs.completed == 0.0) {
        inst->obs.start = inst->time;   /* E26: a fresh instance starts at the state */
    }
    inst->pendingId = -1.0;
    inst->submitClockActive = 0;
    inst->completedClockActive = 0;
    inst->hasPendingBinary = 0;
    /* MLPSSYS1 (D69): remaining work came in demand units -> convert it NOW
     * into service time with the rate of the running instance (initial state
     * built by the FMU itself; deliberately the individual remaining work, no
     * EWMA - the C7 aggregation mode only affects NEW submissions). */
    if (inst->stateUnitsPending) {
        for (int i = 0; i < inst->jobCount; i++) {
            inst->jobs[i].remaining = inst->jobs[i].remaining / inst->processingRate;
        }
        inst->stateUnitsPending = 0;
    }
    return 0;
}

EXPORT int fmi3FreeFMUState(void *instance, void **state) {
    (void) instance;
    free(*state);
    *state = NULL;
    return 0;
}

static int serialize_text(const Instance *s, char *out, size_t max) {
    int n = snprintf(out, max, "MLPSRS1 %.17g %d", s->time, s->jobCount);
    for (int i = 0; i < s->jobCount && n >= 0 && (size_t) n < max; i++) {
        n += snprintf(out + n, max - n, " %.17g:%.17g", s->jobs[i].id, s->jobs[i].remaining);
    }
    return n;
}

EXPORT int fmi3SerializedFMUStateSize(void *instance, void *state, size_t *size) {
    (void) instance;
    char buf[MAX_JOBS * 48 + 64];
    *size = (size_t) serialize_text((Instance *) state, buf, sizeof buf) + 1;
    return 0;
}

EXPORT int fmi3SerializeFMUState(void *instance, void *state, char *bytes, size_t size) {
    (void) instance;
    serialize_text((Instance *) state, bytes, size);
    return 0;
}

EXPORT int fmi3DeserializeFMUState(void *instance, const char *bytes, size_t size, void **state) {
    (void) instance; (void) size;
    Instance *s = (Instance *) calloc(1, sizeof(Instance));
    if (s == NULL) {
        return 3;
    }
    int consumed = 0;
    if (sscanf(bytes, "MLPSRS1 %lf %d%n", &s->time, &s->jobCount, &consumed) == 2
            && s->jobCount >= 0 && s->jobCount <= MAX_JOBS) {
        const char *p = bytes + consumed;
        for (int i = 0; i < s->jobCount; i++) {
            int c = 0;
            if (sscanf(p, " %lf:%lf%n", &s->jobs[i].id, &s->jobs[i].remaining, &c) != 2) {
                free(s);
                return 3;
            }
            s->jobs[i].arrival = NAN;   /* E26: arrival unknown */
            p += c;
            /* E27: skip a third field (D90, ":soll"); before, the next job failed
             * on it (finding E5.2), e.g. at the switch renode -> coarse. */
            if (*p == ':') {
                double soll = 0.0;
                if (sscanf(p, ":%lf%n", &soll, &c) != 1) {
                    free(s);
                    return 3;
                }
                p += c;
            }
        }
    } else if (sscanf(bytes, "MLPSSYS1 %lf %d%n", &s->time, &s->jobCount, &consumed) == 2
            && s->jobCount >= 0 && s->jobCount <= MAX_JOBS) {
        /* MLPSSYS1 (D69): <clock> <n> [KEY=VALUE ...] <id>:<total>:<done>.
         * Skip KEY=VALUE fields (ICOUNT/CKPT/SRC); store the remaining work
         * (total - done) in DEMAND UNITS and mark it via stateUnitsPending -
         * fmi3SetFMUState converts with the instance rate. */
        const char *p = bytes + consumed;
        char token[256];
        int c = 0;
        while (sscanf(p, " %255s%n", token, &c) == 1 && strchr(token, '=') != NULL) {
            p += c;
        }
        for (int i = 0; i < s->jobCount; i++) {
            double total = 0.0, done = 0.0;
            if (sscanf(p, " %lf:%lf:%lf%n", &s->jobs[i].id, &total, &done, &c) != 3
                    || done < 0.0 || total - done < 0.0) {
                free(s);
                return 3;
            }
            s->jobs[i].remaining = total - done; /* units; conversion see SetFMUState */
            s->jobs[i].arrival = NAN;   /* E26: arrival unknown */
            p += c;
        }
        s->stateUnitsPending = 1;
    } else {
        free(s);
        return 3;
    }
    s->pendingId = -1.0;
    s->completedId = -1.0;
    s->processingRate = 1.0;
    *state = s;
    return 0;
}

EXPORT int fmi3GetFloat64(void *instance, const uint32_t *valueReferences, size_t nValueReferences,
        double *values, size_t nValues) {
    (void) nValues;
    Instance *inst = (Instance *) instance;
    for (size_t i = 0; i < nValueReferences; i++) {
        switch (valueReferences[i]) {
        case 3: values[i] = inst->completedId; break;
        case 4: values[i] = (double) inst->jobCount; break;
        case 5: values[i] = next_completion_abs(inst); break;
        case 6: values[i] = inst->jobCount > 0 ? 1.0 : 0.0; break;
        /* E26: observables */
        case 11: values[i] = inst->obs.submitted; break;
        case 12: values[i] = inst->obs.completed; break;
        case 13: values[i] = inst->obs.busyTime; break;
        case 14: values[i] = inst->obs.queueArea; break;
        case 15: values[i] = inst->time - inst->obs.start; break;
        case 16: values[i] = obs_ratio(inst->obs.busyTime, inst->time - inst->obs.start); break;
        case 17: values[i] = obs_ratio(inst->obs.queueArea, inst->time - inst->obs.start); break;
        case 18: values[i] = obs_ratio(inst->obs.completed, inst->time - inst->obs.start); break;
        case 19: {
            double sum = 0.0;
            for (int j = 0; j < inst->jobCount; j++) {
                sum += inst->jobs[j].remaining;
            }
            values[i] = sum;
            break;
        }
        case 20: values[i] = inst->obs.submitted > 0.0 ? inst->obs.serviceLast : NAN; break;
        case 21: values[i] = obs_ratio(inst->obs.serviceTotal, inst->obs.submitted); break;
        case 22: values[i] = inst->obs.submitted > 0.0 ? inst->obs.serviceMax : NAN; break;
        case 23: values[i] = inst->obs.submitted > 0.0 ? inst->obs.demandLast : NAN; break;
        case 24: values[i] = inst->obs.demandTotal; break;
        case 25: values[i] = inst->obs.responseCount > 0.0 ? inst->obs.responseLast : NAN; break;
        case 26: values[i] = obs_ratio(inst->obs.responseTotal, inst->obs.responseCount); break;
        case 27: values[i] = inst->obs.responseCount > 0.0 ? inst->obs.responseMax : NAN; break;
        case 28: values[i] = (inst->aggregateService && inst->ewmaInit) ? inst->ewmaDemand : NAN; break;
        case 29: values[i] = inst->processingRate; break;
        default: values[i] = 0.0; break;
        }
    }
    return 0;
}

EXPORT int fmi3SetFloat64(void *instance, const uint32_t *valueReferences, size_t nValueReferences,
        const double *values, size_t nValues) {
    (void) nValues;
    Instance *inst = (Instance *) instance;
    for (size_t i = 0; i < nValueReferences; i++) {
        switch (valueReferences[i]) {
        case 1:
            inst->pendingId = values[i];
            break;
        case 2: /* enqueue (MLPS profile v0: setter semantics); raw demand */
            if (inst->jobCount < MAX_JOBS && inst->pendingId >= 0.0) {
                inst->jobs[inst->jobCount].id = inst->pendingId;
                /* C7 (D50): effective demand (raw or EWMA aggregated) / rate. */
                inst->jobs[inst->jobCount].remaining =
                        effective_demand(inst, values[i]) / inst->processingRate;
                inst->jobs[inst->jobCount].arrival = inst->time;                   /* E26 */
                obs_enqueue(inst, values[i], inst->jobs[inst->jobCount].remaining);
                inst->jobCount++;
                inst->pendingId = -1.0;
            } else {
                return 3; /* fmi3Error: capacity or protocol error */
            }
            break;
        case 7:
            inst->processingRate = values[i];
            break;
        default:
            return 3;
        }
    }
    return 0;
}
