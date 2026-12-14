package de.fzi.mlps.wrapper.slingshotrs;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.io.PrintStream;
import java.util.Comparator;
import java.util.Locale;
import java.util.PriorityQueue;

import org.palladiosimulator.analyzer.slingshot.behavior.resourcesimulation.ResourceSimulation;
import org.palladiosimulator.analyzer.slingshot.behavior.resourcesimulation.entities.jobs.ActiveJob;
import org.palladiosimulator.analyzer.slingshot.behavior.resourcesimulation.events.JobFinished;
import org.palladiosimulator.analyzer.slingshot.behavior.resourcesimulation.events.JobInitiated;
import org.palladiosimulator.analyzer.slingshot.behavior.resourcesimulation.events.JobProgressed;
import org.palladiosimulator.analyzer.slingshot.common.events.DESEvent;
import org.palladiosimulator.pcm.allocation.Allocation;
import org.palladiosimulator.pcm.allocation.AllocationPackage;

import de.uka.ipd.sdq.probfunction.math.impl.ProbabilityFunctionFactoryImpl;
import de.uka.ipd.sdq.simucomframework.variables.cache.StoExCache;

/**
 * Child process of SlingshotRs.fmu (MLPS profile v1, D31): hosts the REAL
 * Slingshot resource simulation ({@link ResourceSimulation} unchanged) in its
 * own JVM and speaks the line protocol of the MlpsLauncher shim. This
 * separates the extracted RS completely from Slingshot via FMI - the same
 * process boundary as for the C simulation.
 *
 * Model access: allocation file path from the environment variable
 * MLPS_ALLOCATION (set by the adapter before instantiation); PCM standard
 * models (pathmap://PCM_MODELS/) from the directory of the system property
 * mlps.pcmmodels.dir (set by the build script in launch.cmd). The StoEx cache
 * is initialized locally (only for the processingRate evaluation; the
 * stochastic demands are still evaluated on the Java side of the
 * orchestrator - seed parity).
 */
public final class SlingshotRsFmuMain {

	private record Scheduled(DESEvent event, double time, long seq) {
	}

	private static final Comparator<Scheduled> ORDER =
			Comparator.comparingDouble(Scheduled::time).thenComparingLong(Scheduled::seq);

	private final PriorityQueue<Scheduled> queue = new PriorityQueue<>(ORDER);
	private ResourceSimulation resourceSimulation;
	private Allocation allocation;
	private double clock = 0.0;
	private long seq = 0;
	private double pendingId = -1;
	private double completedId = -1;
	private long openJobs = 0;

	/**
	 * Shadow bookkeeping for FMUState (D33): remaining service times in seconds
	 * per open job, with the same PS update as the resource itself. Needed
	 * because the Slingshot resource tables do not export their state -
	 * exactly the gap the framework addresses.
	 */
	private final java.util.LinkedHashMap<Long, Double> shadowRemaining = new java.util.LinkedHashMap<>();
	/**
	 * Total service time per job as THIS level assigned it (D90). Travels as
	 * the third MLPSRS1 field, so that the progress page can check against
	 * the target value of the SOURCE instead of demand/rate — which is
	 * provably wrong for levels of higher fidelity. Same keys and same
	 * lifetime as {@link #shadowRemaining}: what goes in there goes in here,
	 * and what disappears there disappears here.
	 */
	private final java.util.LinkedHashMap<Long, Double> shadowSoll = new java.util.LinkedHashMap<>();
	private double shadowClock = 0.0;
	private double processingRate = 1.0;

	/** MLPS profile v2 (D35): clock/binary state of the event mode protocol. */
	// E26: observables (belong to the instance; bookkeeping only)
	private final Obs obs = new Obs();
	private final java.util.HashMap<Long, Double> arrivals = new java.util.HashMap<>();
	private boolean restoring = false;   // state transfer: jobs are not its own
	private double eventsDispatched;
	private double eventsInitiated;
	private double eventsProgressed;
	private double eventsFinished;
	private double eventsScheduled;
	private double eventsWithoutResult;
	/** E26: catalog: queue as in the C FMU plus Slingshot events. */
	private static final java.util.List<Obs.Spec> SPECS = Obs.concat(Obs.QUEUE, java.util.List.of(
			new Obs.Spec("events.pending", "1", "gauge", "scheduled Slingshot events of the resource"),
			new Obs.Spec("events.dispatched", "1", "counter", "events passed to the Slingshot ResourceSimulation"),
			new Obs.Spec("events.jobInitiated", "1", "counter", "JobInitiated events"),
			new Obs.Spec("events.jobProgressed", "1", "counter", "JobProgressed events (processor sharing)"),
			new Obs.Spec("events.jobFinished", "1", "counter", "JobFinished events"),
			new Obs.Spec("events.scheduled", "1", "counter", "scheduled follow-up events"),
			new Obs.Spec("events.withoutResult", "1", "counter",
					"events without a follow-up event (among others stale JobProgressed, finding E17)"),
			new Obs.Spec("events.nextTime", "s", "gauge", "time of the next Slingshot event")));

	private boolean submitClockActive = false;
	private boolean completedClockActive = false;
	private boolean hasPendingBinary = false;
	private double binId = -1;
	private double binDemand = 0;

	public static void main(final String[] args) throws Exception {
		new SlingshotRsFmuMain().serve();
	}

	private void serve() throws Exception {
		final BufferedReader in = new BufferedReader(new InputStreamReader(System.in));
		final PrintStream out = new PrintStream(System.out, true);
		out.println("READY");

		String line;
		while ((line = in.readLine()) != null) {
			final String[] p = line.trim().split("\\s+");
			switch (p[0]) {
			case "INITMODE" -> {
				this.clock = Double.parseDouble(p[1]);
				this.obs.start = this.clock;   // E26
				initModel();
				out.println("OK");
			}
			case "EXITINIT" -> out.println("OK");
			case "OBS" -> out.println(Obs.obsLine(observables()));   // E26
			case "OBSSPEC" -> out.println(Obs.specLine(SPECS));     // E26
			case "SET" -> {
				set(Integer.parseInt(p[1]), Double.parseDouble(p[2]));
				out.println("OK");
			}
			case "GET" -> out.println(String.format(Locale.ROOT, "VAL %.17g", get(Integer.parseInt(p[1]))));
			case "STEP" -> {
				final double target = this.clock + Double.parseDouble(p[2]);
				final boolean early = stepTo(target);
				out.println(String.format(Locale.ROOT, "STEP %d %.17g", early ? 1 : 0, this.clock));
			}
			case "GETSTATE" -> {
				final StringBuilder s = new StringBuilder(
						String.format(Locale.ROOT, "STATE MLPSRS1 %.17g %d", this.clock, this.shadowRemaining.size()));
				this.shadowRemaining.forEach((id, rem) ->
						s.append(String.format(Locale.ROOT, " %d:%.17g:%.17g", id, rem,
								this.shadowSoll.getOrDefault(id, rem))));
				out.println(s);
			}
			case "SETSTATE" -> {
				injectState(line.trim().substring("SETSTATE".length()).trim());
				out.println("OK");
			}
			// --- MLPS profile v2 (D35): event mode + clocks + binary ---
			case "EVMODE", "STEPMODE" -> out.println("OK");
			case "SETCLK" -> {
				if (Integer.parseInt(p[1]) != 9) {
					out.println("ERR");
				} else {
					this.submitClockActive = "1".equals(p[2]);
					out.println("OK");
				}
			}
			case "GETCLK" -> {
				if (Integer.parseInt(p[1]) != 10) {
					out.println("ERR");
				} else {
					// output clocks are read-once (FMI 3.0)
					out.println("VAL " + (this.completedClockActive ? 1 : 0));
					this.completedClockActive = false;
				}
			}
			case "SETBIN" -> {
				if (Integer.parseInt(p[1]) != 8 || p[2].length() != 32) {
					out.println("ERR");
				} else {
					final byte[] bytes = new byte[16];
					for (int i = 0; i < 16; i++) {
						bytes[i] = (byte) Integer.parseInt(p[2].substring(2 * i, 2 * i + 2), 16);
					}
					final var buf = java.nio.ByteBuffer.wrap(bytes).order(java.nio.ByteOrder.LITTLE_ENDIAN);
					this.binId = buf.getDouble();
					this.binDemand = buf.getDouble();
					this.hasPendingBinary = true;
					out.println("OK");
				}
			}
			case "UPDDS" -> {
				if (this.submitClockActive && this.hasPendingBinary) {
					this.pendingId = this.binId;
					enqueue(this.binDemand); // same enqueue as v1 (SET vr2)
					this.submitClockActive = false;
					this.hasPendingBinary = false;
				}
				final double next = this.queue.isEmpty() ? 0.0 : this.queue.peek().time();
				out.println(String.format(Locale.ROOT, "UPDDS 0 %d %.17g",
						this.queue.isEmpty() ? 0 : 1, next));
			}
			case "TERM" -> {
				out.println("OK");
				return;
			}
			default -> out.println("ERR");
			}
		}
	}

	private void initModel() {
		// EMF standalone: XMI factory + pathmap for the PCM standard models
		final var resourceSet = new org.eclipse.emf.ecore.resource.impl.ResourceSetImpl();
		resourceSet.getResourceFactoryRegistry().getExtensionToFactoryMap().put("*",
				new org.eclipse.emf.ecore.xmi.impl.XMIResourceFactoryImpl());
		final String pcmModels = System.getProperty("mlps.pcmmodels.dir");
		if (pcmModels != null) {
			resourceSet.getURIConverter().getURIMap().put(
					org.eclipse.emf.common.util.URI.createURI("pathmap://PCM_MODELS/"),
					org.eclipse.emf.common.util.URI.createFileURI(pcmModels + java.io.File.separator));
		}
		AllocationPackage.eINSTANCE.eClass();

		final String allocationPath = System.getenv("MLPS_ALLOCATION");
		if (allocationPath == null) {
			throw new IllegalStateException("Environment variable MLPS_ALLOCATION missing.");
		}
		final var resource = resourceSet.getResource(
				org.eclipse.emf.common.util.URI.createFileURI(allocationPath), true);
		org.eclipse.emf.ecore.util.EcoreUtil.resolveAll(resourceSet);
		this.allocation = (Allocation) resource.getContents().get(0);

		// StoEx cache only for processingRate.calculateRV() of the RS
		StoExCache.initialiseStoExCache(ProbabilityFunctionFactoryImpl.getInstance());
		this.resourceSimulation = new ResourceSimulation(this.allocation);

		final String rateSpec = this.allocation.getTargetResourceEnvironment_Allocation()
				.getResourceContainer_ResourceEnvironment().get(0)
				.getActiveResourceSpecifications_ResourceContainer().get(0)
				.getProcessingRate_ProcessingResourceSpecification().getSpecification();
		this.processingRate = de.uka.ipd.sdq.simucomframework.variables.StackContext
				.evaluateStatic(rateSpec, Double.class);
		this.shadowClock = this.clock;
	}

	/**
	 * Take over a state: fresh RS + re-enqueue. Two formats (D69):
	 * MLPSRS1 (level switch): remaining times in seconds, converted back in a
	 * rate-neutral way. MLPSSYS1 (QEMU system state): remaining work directly
	 * in demand units - enqueue() already is the unit interface, the REAL
	 * Slingshot RS divides by the model rate itself (initial state built
	 * independently).
	 */
	private void injectState(final String text) {
		final String[] p = text.split("\\s+");
		final boolean sys = "MLPSSYS1".equals(p[0]);
		if (!sys && !"MLPSRS1".equals(p[0])) {
			throw new IllegalArgumentException("Unknown state format: " + p[0]);
		}
		this.resourceSimulation = new ResourceSimulation(this.allocation);
		this.queue.clear();
		this.shadowRemaining.clear();
		this.shadowSoll.clear();
		this.openJobs = 0;
		this.completedId = -1;
		// reset transient v2 protocol fields (no simulation state)
		this.submitClockActive = false;
		this.completedClockActive = false;
		this.hasPendingBinary = false;
		this.clock = Double.parseDouble(p[1]);
		this.shadowClock = this.clock;
		final int n = Integer.parseInt(p[2]);
		int idx = 3;
		this.restoring = true;   // E26: jobs taken over do not count as its own
		this.arrivals.clear();
		if (sys) {
			// skip KEY=VALUE fields (ICOUNT/CKPT/SRC) - not relevant for this
			// level (the format is extensible, D69).
			while (idx < p.length && p[idx].indexOf('=') > 0) {
				idx++;
			}
			if (p.length != idx + n) {
				throw new IllegalArgumentException("MLPSSYS1 reports " + n + " jobs but contains "
						+ (p.length - idx) + " job entries.");
			}
		}
		for (int i = 0; i < n; i++) {
			final String[] job = p[idx + i].split(":");
			this.pendingId = Long.parseLong(job[0]);
			if (sys) {
				// MLPSSYS1: id:totalUnits:doneUnits -> remainder in demand units,
				// enqueue directly (the RS computes units/rate itself).
				final double total = Double.parseDouble(job[1]);
				final double done = Double.parseDouble(job[2]);
				final double restUnits = total - done;
				if (restUnits < 0 || done < 0) {
					throw new IllegalArgumentException("MLPSSYS1 job " + job[0]
							+ ": done outside [0, total] (total=" + total + ", done=" + done + ").");
				}
				enqueue(restUnits);
			} else {
				// MLPSRS1: remainder in seconds -> raw demand, which the RS divides
				// by the rate again (rate-neutral transfer, also C FMU)
				final long jobId = Long.parseLong(job[0]);
				enqueue(Double.parseDouble(job[1]) * this.processingRate);
				// TAKE OVER THE TARGET VALUE OF THE SOURCE (D90). `enqueue` has just
				// set it to the REMAINDER because it treats the job as fresh -
				// which it is not. Without this line the state would lose, at the
				// first switch, exactly the information the field exists for.
				if (job.length > 2) {
					this.shadowSoll.put(jobId, Double.parseDouble(job[2]));
				}
			}
		}
		this.restoring = false;
		this.obs.restartIfIdle(this.clock);   // E26
	}

	/** E26: all observables, free of side effects. */
	private java.util.Map<String, Double> observables() {
		final java.util.Map<String, Double> out = Obs.map();
		double rest = 0.0;
		for (final double r : this.shadowRemaining.values()) {
			rest += r;
		}
		this.obs.put(out, this.clock, rest, this.processingRate);
		out.put("events.pending", (double) this.queue.size());
		out.put("events.dispatched", this.eventsDispatched);
		out.put("events.jobInitiated", this.eventsInitiated);
		out.put("events.jobProgressed", this.eventsProgressed);
		out.put("events.jobFinished", this.eventsFinished);
		out.put("events.scheduled", this.eventsScheduled);
		out.put("events.withoutResult", this.eventsWithoutResult);
		out.put("events.nextTime", this.queue.isEmpty() ? Double.POSITIVE_INFINITY : this.queue.peek().time());
		return out;
	}

	private void set(final int vr, final double value) {
		switch (vr) {
		case 1 -> this.pendingId = value;
		case 2 -> enqueue(value);
		case 7 -> { /* the rate comes from the model; ignore the protocol field */ }
		default -> throw new IllegalArgumentException("SET vr=" + vr);
		}
	}

	private double get(final int vr) {
		return switch (vr) {
		case 3 -> this.completedId;
		case 4 -> this.openJobs;
		case 5 -> this.queue.isEmpty() ? Double.POSITIVE_INFINITY : this.queue.peek().time();
		case 6 -> this.openJobs > 0 ? 1.0 : 0.0;
		default -> 0.0;
		};
	}

	private void enqueue(final double rawDemand) {
		final var context = this.allocation.getAllocationContexts_Allocation().get(0);
		final var resourceType = context.getResourceContainer_AllocationContext()
				.getActiveResourceSpecifications_ResourceContainer().get(0)
				.getActiveResourceType_ActiveResourceSpecification();
		final var job = ActiveJob.builder()
				.withDemand(rawDemand)
				.withId(Long.toString((long) this.pendingId))
				.withProcessingResourceType(resourceType)
				.withAllocationContext(context)
				.build();
		this.pendingId = -1;
		this.openJobs++;
		final double bedienzeit = rawDemand / this.processingRate;
		this.shadowRemaining.put(Long.parseLong(job.getId()), bedienzeit);
		this.shadowSoll.put(Long.parseLong(job.getId()), bedienzeit);   // target value (D90)
		if (!this.restoring) {   // E26
			this.obs.enqueue(rawDemand, bedienzeit);
			this.arrivals.put(Long.parseLong(job.getId()), this.clock);
		}
		dispatch(new JobInitiated(job, 0));
	}

	/** PS update of the shadow remainders (identical math as in the C FMU). */
	private void advanceShadow(final double newClock) {
		final double dt = newClock - this.shadowClock;
		if (dt > 0 && this.openJobs > 0) {
			this.obs.advance(dt, (int) this.openJobs);   // E26
		}
		if (dt > 0 && !this.shadowRemaining.isEmpty()) {
			final double share = dt / this.shadowRemaining.size();
			this.shadowRemaining.replaceAll((id, rem) -> rem - share);
		}
		this.shadowClock = newClock;
	}

	/** Same dispatch semantics as SlingshotRsRuntime (D2/D3). */
	private boolean stepTo(final double target) {
		while (!this.queue.isEmpty() && this.queue.peek().time() <= target) {
			final Scheduled next = this.queue.poll();
			this.clock = next.time();
			advanceShadow(this.clock);
			if (next.event() instanceof JobFinished finished) {
				this.completedId = Long.parseLong(finished.getEntity().getId());
				this.eventsFinished += 1.0;   // E26
				final Double arrival = this.arrivals.remove((long) this.completedId);
				this.obs.complete(this.clock, arrival == null ? Double.NaN : arrival);
				this.openJobs--;
				this.shadowRemaining.remove((long) this.completedId);
				this.shadowSoll.remove((long) this.completedId);
				this.completedClockActive = true; // v2 output clock (unread in v1)
				return true; /* early return; the remaining queue stays for the next STEP */
			}
			dispatch(next.event());
		}
		this.clock = target;
		advanceShadow(target);
		return false;
	}

	private void dispatch(final DESEvent event) {
		event.setTime(this.clock);
		// E26: count events (bookkeeping only)
		this.eventsDispatched += 1.0;
		if (event instanceof JobInitiated) {
			this.eventsInitiated += 1.0;
		} else {
			this.eventsProgressed += 1.0;
		}
		final var result = event instanceof JobInitiated initiated
				? this.resourceSimulation.onJobInitiated(initiated)
				: this.resourceSimulation.onJobProgressed((JobProgressed) event);
		if (result.getResultEvents().isEmpty()) {
			this.eventsWithoutResult += 1.0;
		}
		for (final Object item : result.getResultEvents()) {
			final DESEvent des = (DESEvent) item;
			if (des instanceof JobInitiated || des instanceof JobProgressed || des instanceof JobFinished) {
				final double base = des.time() > 0 ? des.time() : this.clock;
				this.queue.add(new Scheduled(des, base + des.delay(), this.seq++));
				this.eventsScheduled += 1.0;   // E26
			}
			// monitoring/finish translation events arise on the orchestrator
			// side in the adapter (D30); deliberately discarded here.
		}
	}
}
