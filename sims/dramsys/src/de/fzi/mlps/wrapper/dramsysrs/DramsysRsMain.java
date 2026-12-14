package de.fzi.mlps.wrapper.dramsysrs;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.io.PrintStream;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;

/**
 * Child process of DramsysRs.fmu (R6, D65): memory fidelity behind the
 * MlpsLauncher shim, speaks the MLPS profile (v1 + v2) exactly like the C FMU,
 * SlingshotRs.fmu and RenodeRs.fmu — so the FmuQueueingResourceAdapter loads
 * it WITHOUT changes (evidence of constant integration cost per new level,
 * W5/H3).
 *
 * Difference: the service time per job comes from a {@link TimingModel}.
 * With {@code -Dmlps.dramsys.mode=dramsys} the SystemC TLM harness in the
 * container (containers\dramsys) simulates one DRAM access batch per job
 * cycle-accurately (real higher memory fidelity, NOT bit-identical); with
 * {@code analytic} the wrapper reproduces the queueing RS (for the
 * container-free unit smoke test and the equivalence cross-check).
 *
 * Processor sharing engine and protocol taken over 1:1 from RenodeRsMain
 * (ported there from the C FMU MlpsQueueingRs.c); the state format MLPSRS1
 * stays identical — the basis of the state transfer at a level switch.
 */
public final class DramsysRsMain {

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
	private static final List<Obs.Spec> SPECS = Obs.concat(Obs.QUEUE, DramsysTimingModel.SPECS);

	// MLPS profile v2
	private boolean submitClockActive = false;
	private boolean completedClockActive = false;
	private boolean hasPendingBinary = false;
	private double binId = -1;
	private double binDemand = 0;
	/** E39: memory demand of the pending job in bytes (NaN = none). */
	private double binMemory = Double.NaN;

	public static void main(final String[] args) throws Exception {
		new DramsysRsMain().serve();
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
	 * the Eclipse run). Path via {@code -Dmlps.dramsys.childlog}, default next
	 * to the run logs.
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
		System.err.println("[DramsysRs] " + text);
		final String path = System.getProperty("mlps.dramsys.childlog",
				"C:/Projektideen/Prototyp/env/dev/logs/dramsys-child.log");
		try {
			java.nio.file.Files.writeString(java.nio.file.Path.of(path), text + "\n",
					java.nio.charset.StandardCharsets.UTF_8,
					java.nio.file.StandardOpenOption.CREATE, java.nio.file.StandardOpenOption.APPEND);
		} catch (final Exception ignored) {
			// the stderr output remains as a fallback
		}
	}

	private void initModel() {
		final String rateSpec = System.getProperty("mlps.dramsys.rate");
		if (rateSpec != null) {
			this.processingRate = Double.parseDouble(rateSpec);
		}
		final String mode = System.getProperty("mlps.dramsys.mode", "analytic");
		if ("dramsys".equalsIgnoreCase(mode)) {
			try {
				final String cmd = System.getProperty("mlps.dramsys.cmd");
				if (cmd == null || cmd.isBlank()) {
					throw new IllegalStateException("mlps.dramsys.cmd missing (path to dramsys-container.cmd)");
				}
				// E50: the run options MLPS_DRAMSYS_CONFIG and MLPS_DRAMSYS_TIMESCALE (environment of the
				// session) select another DRAMSys configuration and its calibration; without them nothing changes
				final String defaultConfig = System.getProperty("mlps.dramsys.config", "");
				final String config = configFor(System.getenv("MLPS_DRAMSYS_CONFIG"), defaultConfig);
				final String scaleOption = System.getenv("MLPS_DRAMSYS_TIMESCALE");
				final double apd = Double.parseDouble(System.getProperty("mlps.dramsys.accessesPerDemand", "1000"));
				final long stride = Long.parseLong(System.getProperty("mlps.dramsys.stride", "64"));
				final double timeScale = Double.parseDouble(timeScaleFor(config, defaultConfig, scaleOption));
				if (!config.equals(defaultConfig) || scaleOption != null) {
					System.err.println("[DramsysRs] run options: DRAMSys configuration " + config
							+ ", timeScale " + timeScale + " (E50)");
				}
				final long startTimeoutMs = Long.parseLong(
						System.getProperty("mlps.dramsys.startTimeoutMs", "120000"));
				final long cmdTimeoutMs = Long.parseLong(
						System.getProperty("mlps.dramsys.cmdTimeoutMs", "120000"));
				final DramsysHarness harness = new DramsysHarness(cmd, config, startTimeoutMs, cmdTimeoutMs);
				this.timingModel = new DramsysTimingModel(harness, apd, stride, timeScale);
			} catch (final Exception e) {
				throw new IllegalStateException("DRAMSys timing model init failed", e);
			}
		} else {
			this.timingModel = new TimingModel.Analytic(() -> this.processingRate);
		}
		System.err.println("[DramsysRs] timing model active: " + this.timingModel.describe());
	}

	/**
	 * E50: the DRAMSys configuration of the run. The option is a path, or a bare file name that is
	 * looked up in the folder of the default configuration ({@code /opt/dramsys/configs} in the
	 * container); without the option the default stays.
	 */
	static String configFor(final String option, final String defaultConfig) {
		if (option == null || option.isBlank()) {
			return defaultConfig;
		}
		final String name = option.trim();
		if (name.indexOf('/') >= 0 || defaultConfig.isBlank()) {
			return name;
		}
		final java.nio.file.Path parent = java.nio.file.Path.of(defaultConfig).getParent();
		return parent == null ? name : parent.resolve(name).toString();
	}

	/**
	 * E50: the calibration of the configuration: the run option, else for the default configuration
	 * {@code mlps.dramsys.timeScale}, else {@code mlps.dramsys.timeScale.<file name>} (simhost.yaml).
	 * Another configuration without a calibration does not start: its service times would be off.
	 */
	static String timeScaleFor(final String config, final String defaultConfig, final String option) {
		if (option != null && !option.isBlank()) {
			return option.trim();
		}
		if (config.equals(defaultConfig)) {
			return System.getProperty("mlps.dramsys.timeScale", "1.0");
		}
		final String file = java.nio.file.Path.of(config).getFileName().toString();
		final String known = System.getProperty("mlps.dramsys.timeScale." + file);
		if (known == null || known.isBlank()) {
			throw new IllegalStateException("No calibration for the DRAMSys configuration " + config
					+ ": set the run option MLPS_DRAMSYS_TIMESCALE (or -Dmlps.dramsys.timeScale." + file + ")");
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
		for (final Obs.Spec spec : DramsysTimingModel.SPECS) {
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
	 * its initial state ITSELF: one REAL DRAMSys access batch per job.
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
	 * the level's own timing model (real values, user decision of 30.07.); KEY=VALUE
	 * fields (ICOUNT/CKPT/SRC) are not relevant for this level and are
	 * skipped (the format is extensible).
	 */
	private void injectSystemState(final String[] p) {
		if (this.timingModel == null) {
			throw new IllegalStateException("MLPSSYS1 before INITMODE: timing model missing.");
		}
		final double newClock = Double.parseDouble(p[1]);
		final int n = Integer.parseInt(p[2]);
		int idx = 3;
		while (idx < p.length && p[idx].indexOf('=') > 0) {
			idx++;
		}
		if (p.length != idx + n) {
			throw new IllegalArgumentException("MLPSSYS1 reports " + n + " jobs but contains "
					+ (p.length - idx) + " job entries.");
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
			job.remaining = this.timingModel.serviceSeconds(restUnits); // real DRAMSys batch
			job.soll = job.remaining;   // the measurement IS the target value (D90)
			this.jobs.add(job);
		}
		this.obs.restartIfIdle(this.clock);   // E26
		System.err.println("[DramsysRs] MLPSSYS1 init: " + n + " jobs measured by the level itself, clock=" + p[1]);
	}
}
