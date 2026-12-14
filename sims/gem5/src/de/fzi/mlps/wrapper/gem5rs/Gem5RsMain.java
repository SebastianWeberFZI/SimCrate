package de.fzi.mlps.wrapper.gem5rs;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.io.PrintStream;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;

/**
 * Child process of Gem5Rs.fmu (R7, D68): near-cycle-accurate level (end point
 * of the fidelity scale coarse &lt; detailed &lt; renode &lt; gem5) behind the
 * MlpsLauncher shim, speaks the MLPS profile (v1 + v2) exactly like the C FMU,
 * SlingshotRs.fmu, RenodeRs.fmu and DramsysRs.fmu — so the
 * FmuQueueingResourceAdapter loads it WITHOUT changes (evidence of constant
 * integration cost per new level, W5/H3).
 *
 * Difference: the service time per job comes from a {@link TimingModel}.
 * With {@code -Dmlps.gem5.mode=gem5} a demand-scaled worker kernel runs per
 * job in gem5 SE mode INSIDE the stock util/tlm SystemC top (full TLM data
 * path, R6 path; driver mlps-driver.py in the container, NOT bit-identical);
 * with {@code analytic} the wrapper reproduces the queueing RS (for the
 * container-free unit smoke test and the equivalence cross-check).
 *
 * Processor sharing engine and protocol taken over 1:1 from RenodeRsMain
 * (ported there from the C FMU MlpsQueueingRs.c); the state format MLPSRS1
 * stays identical — the basis of the state transfer at a level switch.
 */
public final class Gem5RsMain {

	private static final int MAX_JOBS = 4096;

	private static final class Job {
		long id;
		double remaining; // service time in seconds
		/**
		 * Total service time that THIS level assigned to the job, in seconds
		 * (D90). Travels as the third field in MLPSRS1, so that the progress
		 * page can check against the target value of the SOURCE instead of
		 * demand/rate - which is wrong for levels of higher fidelity.
		 */
		double soll;
		/** E26: enqueue time; NaN for jobs taken over (state transfer). */
		double arrival = Double.NaN;
	}

	private final List<Job> jobs = new ArrayList<>();
	private double clock = 0.0;
	private long pendingId = -1;
	private long completedId = -1;
	private double processingRate = 1.0;
	private TimingModel timingModel;
	/** E26: observables; they belong to the instance, not to the simulation state. */
	private final Obs obs = new Obs();
	/** E26: catalog (independent of the mode; in analytic mode the timing model observables are NaN). */
	private static final List<Obs.Spec> SPECS = Obs.concat(Obs.QUEUE, Gem5TimingModel.SPECS);

	// MLPS profile v2
	private boolean submitClockActive = false;
	private boolean completedClockActive = false;
	private boolean hasPendingBinary = false;
	private double binId = -1;
	private double binDemand = 0;
	/** E39: memory demand of the pending job in bytes (NaN = none). */
	private double binMemory = Double.NaN;

	public static void main(final String[] args) throws Exception {
		new Gem5RsMain().serve();
	}

	private void serve() throws Exception {
		final BufferedReader in = new BufferedReader(new InputStreamReader(System.in));
		final PrintStream out = new PrintStream(System.out, true);
		out.println("READY");
		String line;
		while ((line = in.readLine()) != null) {
			final String[] p = line.trim().split("\\s+");
			try {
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
						String.format(Locale.ROOT, "STATE MLPSRS1 %.17g %d", this.clock, this.jobs.size()));
				for (final Job j : this.jobs) {
					s.append(String.format(Locale.ROOT, " %d:%.17g:%.17g", j.id, j.remaining, j.soll));
				}
				out.println(s);
			}
			case "SETSTATE" -> {
				injectState(line.trim().substring("SETSTATE".length()).trim());
				out.println("OK");
			}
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
					out.println("VAL " + (this.completedClockActive ? 1 : 0));
					this.completedClockActive = false;
				}
			}
			case "SETBIN" -> {
				// E39: 16 bytes (id, raw demand) or 24 bytes (+ memory demand in bytes)
				if (Integer.parseInt(p[1]) != 8 || (p[2].length() != 32 && p[2].length() != 48)) {
					out.println("ERR");
				} else {
					final int n = p[2].length() / 2;
					final byte[] bytes = new byte[n];
					for (int i = 0; i < n; i++) {
						bytes[i] = (byte) Integer.parseInt(p[2].substring(2 * i, 2 * i + 2), 16);
					}
					final ByteBuffer buf = ByteBuffer.wrap(bytes).order(ByteOrder.LITTLE_ENDIAN);
					this.binId = buf.getDouble();
					this.binDemand = buf.getDouble();
					this.binMemory = n == 24 ? buf.getDouble() : Double.NaN;
					this.hasPendingBinary = true;
					out.println("OK");
				}
			}
			case "UPDDS" -> {
				if (this.submitClockActive && this.hasPendingBinary) {
					this.pendingId = (long) this.binId;
					enqueue(this.binDemand, this.binMemory);
					this.submitClockActive = false;
					this.hasPendingBinary = false;
				}
				out.println(String.format(Locale.ROOT, "UPDDS 0 %d %.17g",
						this.jobs.isEmpty() ? 0 : 1, this.jobs.isEmpty() ? 0.0 : nextCompletionAbs()));
			}
			case "TERM" -> {
				if (this.timingModel != null) {
					this.timingModel.close();
				}
				out.println("OK");
				return;
			}
			default -> out.println("ERR");
			}
			} catch (final Exception e) {
				logChildError(line, e);
				out.println("ERR");
			}
		}
		if (this.timingModel != null) {
			this.timingModel.close();
		}
	}

	/**
	 * Crash diagnosis (D48 pattern): full stack trace + cause chain + last
	 * harness I/O into a PERSISTENT file (not only stderr, which gets lost in
	 * the Eclipse run). Path via {@code -Dmlps.gem5.childlog}, default next to
	 * the run logs.
	 */
	private void logChildError(final String line, final Exception e) {
		final StringBuilder sb = new StringBuilder();
		sb.append("=== ").append(java.time.LocalDateTime.now()).append(" error at protocol line: ")
				.append(line).append(" ===\n");
		for (Throwable t = e; t != null; t = t.getCause()) {
			sb.append(t).append('\n');
			for (final StackTraceElement el : t.getStackTrace()) {
				sb.append("\tat ").append(el).append('\n');
			}
		}
		if (this.timingModel != null) {
			sb.append("--- timing model diagnosis ---\n").append(this.timingModel.diagnostics()).append('\n');
		}
		final String text = sb.toString();
		System.err.println("[Gem5Rs] " + text);
		final String path = System.getProperty("mlps.gem5.childlog",
				"C:/Projektideen/Prototyp/env/dev/logs/gem5-child.log");
		try {
			java.nio.file.Files.writeString(java.nio.file.Path.of(path), text + "\n",
					java.nio.charset.StandardCharsets.UTF_8,
					java.nio.file.StandardOpenOption.CREATE, java.nio.file.StandardOpenOption.APPEND);
		} catch (final Exception ignored) {
			// the stderr output remains as a fallback
		}
	}

	private void initModel() {
		final String rateSpec = System.getProperty("mlps.gem5.rate");
		if (rateSpec != null) {
			this.processingRate = Double.parseDouble(rateSpec);
		}
		final String mode = System.getProperty("mlps.gem5.mode", "analytic");
		if ("gem5".equalsIgnoreCase(mode)) {
			try {
				final String cmd = System.getProperty("mlps.gem5.cmd");
				if (cmd == null || cmd.isBlank()) {
					throw new IllegalStateException("mlps.gem5.cmd missing (path to gem5-container.cmd)");
				}
				final String config = System.getProperty("mlps.gem5.config", "");
				final double apd = Double.parseDouble(System.getProperty("mlps.gem5.unitsPerDemand", "1000"));
				final long stride = Long.parseLong(System.getProperty("mlps.gem5.stride", "64"));
				// E55: the calibration of the run's template (template-caches.ini has its own)
				final double timeScale = Double.parseDouble(timeScaleFor(System.getenv("MLPS_GEM5_TEMPLATE"),
						System.getenv("MLPS_GEM5_TIMESCALE")));
				final long startTimeoutMs = Long.parseLong(
						System.getProperty("mlps.gem5.startTimeoutMs", "120000"));
				// 10 min instead of 2 min: each batch is a fresh gem5 process
				// (SE boot + near-cycle-accurate simulation), see the Gem5Harness Javadoc.
				final long cmdTimeoutMs = Long.parseLong(
						System.getProperty("mlps.gem5.cmdTimeoutMs", "600000"));
				final Gem5Harness harness = new Gem5Harness(cmd, config, startTimeoutMs, cmdTimeoutMs);
				this.timingModel = new Gem5TimingModel(harness, apd, stride, timeScale);
			} catch (final Exception e) {
				throw new IllegalStateException("gem5 timing model init failed", e);
			}
		} else {
			this.timingModel = new TimingModel.Analytic(() -> this.processingRate);
		}
		System.err.println("[Gem5Rs] timing model active: " + this.timingModel.describe());
	}

	/**
	 * E55 (LR4): the calibration of the run: the option MLPS_GEM5_TIMESCALE, else for the default
	 * template {@code mlps.gem5.timeScale}, else {@code mlps.gem5.timeScale.<template file name>}
	 * (simhost.yaml). Another template without a calibration does not start: its service times
	 * would be off (as for the DRAMSys configurations, E50).
	 */
	static String timeScaleFor(final String template, final String option) {
		if (option != null && !option.isBlank()) {
			return option.trim();
		}
		if (template == null || template.isBlank()) {
			return System.getProperty("mlps.gem5.timeScale", "1.0");
		}
		final String file = java.nio.file.Path.of(template.trim()).getFileName().toString();
		if (file.equals("template.ini")) {
			return System.getProperty("mlps.gem5.timeScale", "1.0");
		}
		final String known = System.getProperty("mlps.gem5.timeScale." + file);
		if (known == null || known.isBlank()) {
			throw new IllegalStateException("No calibration for the gem5 template " + template
					+ ": set the run option MLPS_GEM5_TIMESCALE (or -Dmlps.gem5.timeScale." + file + ")");
		}
		return known.trim();
	}

	/** E26: all observables (queue + timing model), free of side effects. */
	private java.util.Map<String, Double> observables() {
		final java.util.Map<String, Double> out = Obs.map();
		double rest = 0.0;
		for (final Job j : this.jobs) {
			rest += j.remaining;
		}
		this.obs.put(out, this.clock, rest, this.processingRate);
		for (final Obs.Spec spec : Gem5TimingModel.SPECS) {
			out.put(spec.name(), Double.NaN);
		}
		if (this.timingModel != null) {
			this.timingModel.observables(out);
		}
		return out;
	}

	private void set(final int vr, final double value) {
		switch (vr) {
		case 1 -> this.pendingId = (long) value;
		case 2 -> enqueue(value);
		case 7 -> this.processingRate = value; // only relevant for the analytic model
		default -> throw new IllegalArgumentException("SET vr=" + vr);
		}
	}

	private double get(final int vr) {
		return switch (vr) {
		case 3 -> this.completedId;
		case 4 -> this.jobs.size();
		case 5 -> this.jobs.isEmpty() ? Double.POSITIVE_INFINITY : nextCompletionAbs();
		case 6 -> this.jobs.isEmpty() ? 0.0 : 1.0;
		default -> 0.0;
		};
	}

	/** Raw demand -> service time via the timing model (fidelity difference). */
	private void enqueue(final double rawDemand) {
		enqueue(rawDemand, Double.NaN);
	}

	/** E39: with a memory demand in bytes (NaN = none); only memory-aware timing models use it. */
	private void enqueue(final double rawDemand, final double memBytes) {
		if (this.jobs.size() >= MAX_JOBS) {
			throw new IllegalStateException("capacity exhausted");
		}
		final Job job = new Job();
		job.id = this.pendingId;
		job.remaining = this.timingModel.serviceSeconds(rawDemand, memBytes);
		job.arrival = this.clock;                     // E26
		this.obs.enqueue(rawDemand, job.remaining);   // E26
		job.soll = job.remaining;   // target value = what this level assigns to the job (D90)
		this.jobs.add(job);
		this.pendingId = -1;
	}

	/** Processor sharing: all jobs share the resource. */
	private double nextCompletionAbs() {
		double minRemaining = this.jobs.get(0).remaining;
		for (final Job j : this.jobs) {
			if (j.remaining < minRemaining) {
				minRemaining = j.remaining;
			}
		}
		return this.clock + minRemaining * this.jobs.size();
	}

	/** Advance time up to target; true if a job completed meanwhile. */
	private boolean stepTo(final double target) {
		while (this.clock < target) {
			if (this.jobs.isEmpty()) {
				this.clock = target;
				return false;
			}
			final double completion = nextCompletionAbs();
			final double dt = Math.min(completion, target) - this.clock;
			final double share = dt / this.jobs.size();
			for (final Job j : this.jobs) {
				j.remaining -= share;
			}
			this.clock += dt;
			this.obs.advance(dt, this.jobs.size());   // E26
			if (completion <= target) {
				int done = 0;
				for (int i = 1; i < this.jobs.size(); i++) {
					if (this.jobs.get(i).remaining < this.jobs.get(done).remaining) {
						done = i;
					}
				}
				this.obs.complete(this.clock, this.jobs.get(done).arrival);   // E26
				this.completedId = this.jobs.get(done).id;
				this.jobs.remove(done);
				this.completedClockActive = true;
				return true;
			}
		}
		return false;
	}

	/**
	 * Take over a state. Two formats (D69):
	 * MLPSRS1 (level switch): remaining times in seconds, verbatim.
	 * MLPSSYS1 (QEMU system state): remaining work in demand units - the FMU builds
	 * its initial state ITSELF: one REAL gem5 measurement per job
	 * (serviceSeconds), CKPT=... starts the QPoints checkpoint connection.
	 */
	private void injectState(final String text) {
		final String[] p = text.split("\\s+");
		if ("MLPSSYS1".equals(p[0])) {
			injectSystemState(p);
			return;
		}
		if (!"MLPSRS1".equals(p[0])) {
			throw new IllegalArgumentException("Unknown state format: " + p[0]);
		}
		this.jobs.clear();
		this.completedId = -1;
		this.submitClockActive = false;
		this.completedClockActive = false;
		this.hasPendingBinary = false;
		this.clock = Double.parseDouble(p[1]);
		final int n = Integer.parseInt(p[2]);
		for (int i = 0; i < n; i++) {
			final String[] jobParts = p[3 + i].split(":");
			final Job job = new Job();
			job.id = Long.parseLong(jobParts[0]);
			job.remaining = Double.parseDouble(jobParts[1]);
			// take over the target value of the source if present (D90). If it
			// is missing (old format `id:rest`), the remainder is the only
			// reliable lower bound - claiming more would be a guess.
			job.soll = jobParts.length > 2 ? Double.parseDouble(jobParts[2]) : job.remaining;
			this.jobs.add(job);
		}
		this.obs.restartIfIdle(this.clock);   // E26
	}

	/**
	 * MLPSSYS1 (D69): {@code MLPSSYS1 <clock> <n> [KEY=VALUE ...]
	 * <id>:<totalUnits>:<doneUnits> ...}. Remaining work = total - done in
	 * demand units; the service time per job comes from a REAL measurement of
	 * the level's own timing model (real values, user decision of 30.07.).
	 * {@code CKPT=<dir>} (QPoints) is handed to the container driver BEFORE the
	 * job measurements (RESTORE validation + FS boot probe).
	 */
	private void injectSystemState(final String[] p) {
		if (this.timingModel == null) {
			throw new IllegalStateException("MLPSSYS1 before INITMODE: timing model missing.");
		}
		final double newClock = Double.parseDouble(p[1]);
		final int n = Integer.parseInt(p[2]);
		int idx = 3;
		String ckpt = null;
		while (idx < p.length && p[idx].indexOf('=') > 0) {
			final String key = p[idx].substring(0, p[idx].indexOf('='));
			final String value = p[idx].substring(p[idx].indexOf('=') + 1);
			if ("CKPT".equals(key)) {
				ckpt = value;
			}
			// ICOUNT/SRC/unknown keys: not needed for the timing init -
			// deliberately ignored (the format is extensible).
			idx++;
		}
		if (p.length != idx + n) {
			throw new IllegalArgumentException("MLPSSYS1 reports " + n + " jobs but contains "
					+ (p.length - idx) + " job entries.");
		}
		if (ckpt != null && this.timingModel instanceof Gem5TimingModel gem5Model) {
			gem5Model.restoreCheckpoint(ckpt);
		}
		this.jobs.clear();
		this.completedId = -1;
		this.submitClockActive = false;
		this.completedClockActive = false;
		this.hasPendingBinary = false;
		this.clock = newClock;
		for (int i = 0; i < n; i++) {
			final String[] jobParts = p[idx + i].split(":");
			if (jobParts.length != 3) {
				throw new IllegalArgumentException("MLPSSYS1 job expects id:total:done, got: " + p[idx + i]);
			}
			final double total = Double.parseDouble(jobParts[1]);
			final double done = Double.parseDouble(jobParts[2]);
			final double restUnits = total - done;
			if (restUnits < 0 || done < 0) {
				throw new IllegalArgumentException("MLPSSYS1 job " + jobParts[0]
						+ ": done outside [0, total] (total=" + total + ", done=" + done + ").");
			}
			final Job job = new Job();
			job.id = Long.parseLong(jobParts[0]);
			job.remaining = this.timingModel.serviceSeconds(restUnits); // real gem5 measurement
			job.soll = job.remaining;   // the measurement IS the target value (D90)
			this.jobs.add(job);
		}
		this.obs.restartIfIdle(this.clock);   // E26
		System.err.println("[Gem5Rs] MLPSSYS1 init: " + n + " jobs measured by the level itself, clock=" + p[1]
				+ (ckpt != null ? ", checkpoint connected: " + ckpt : ""));
	}
}
