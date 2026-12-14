package de.fzi.mlps.wrapper.renoders;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.io.PrintStream;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * Controls a headless Renode instance via its monitor socket (D40).
 *
 * ALL Renode-specific command spellings are deliberately centralized HERE and
 * kept to one line each — they are the only place that has to be readjusted
 * against the concrete Renode version at the first real Renode run (like the
 * iterative adjustments on the QEMU path, D38). The wrapper logic (protocol,
 * PS engine) does not depend on these strings and is tested independently of
 * Renode.
 *
 * Renode starts with `--disable-xwt -P &lt;port&gt;` (monitor on TCP); the
 * prompt lines `(machine-0)` are discarded, values are read by regex.
 */
public final class RenodeMonitor implements AutoCloseable {

	/** Values come in hex (0x...) — verified against Renode 1.16.1. */
	private static final Pattern HEX = Pattern.compile("0x([0-9a-fA-F]+)");
	/**
	 * Monitor prompt at the END of the output so far: `(monitor) ` before,
	 * `(mlps) ` after mach create. IMPORTANT: Renode does NOT terminate the
	 * prompt with a newline (D40 finding) — so read character by character up
	 * to the prompt, not line by line.
	 */
	private static final Pattern PROMPT_TAIL = Pattern.compile("\\([A-Za-z0-9_.-]+\\)\\s*$");

	/**
	 * Renode no longer responds (D58): command echo/prompt did not arrive
	 * before the deadline. Finding of the case study runs (15.07.): Renode
	 * rarely but permanently hangs IN THE MIDDLE of `emulation RunFor` (the
	 * echo comes, the prompt never) — a socket resync (D57) cannot save a
	 * hanging PROCESS. This exception distinguishes the hang from a protocol
	 * desync; {@link RenodeTimingModel} reacts with a restart + job
	 * repetition.
	 */
	public static final class Hung extends IllegalStateException {
		private static final long serialVersionUID = 1L;

		Hung(final String message) {
			super(message);
		}
	}

	/**
	 * Command deadline; adjustable via -Dmlps.renode.cmdTimeoutMs. Default 30 s
	 * (D59, before 120 s): the hang is PERMANENT (observed twice, 15.07. +
	 * 22.07.) — what does not answer after 30 s does not answer after 120 s
	 * either; legitimate commands (RunFor <= ~0.4 virtual s, reads) stay well
	 * below 30 s wall time. Shorter detection = cheaper self-healing.
	 */
	private static final long CMD_TIMEOUT_MS =
			Long.getLong("mlps.renode.cmdTimeoutMs", 30_000L);

	/**
	 * START is something different from COMMAND (finding of 08.08.2026, D87).
	 *
	 * In container mode podman's port proxy binds the host port AS SOON AS the
	 * container runs — Renode inside is not listening yet. The connect thus
	 * succeeds at once and proves nothing. Previously {@code drainGreeting()}
	 * then ran into the command deadline of 120 s, and since this can happen
	 * per recycling, every unlucky start cost two minutes. In the full run of
	 * 07.08. that was 206 disturbances in 344 recyclings — constant over the
	 * whole run, so a race and not wear.
	 *
	 * So the start gets its OWN short deadline and several attempts instead: a
	 * false start costs seconds instead of minutes, and only when several fail
	 * in a row is something really broken.
	 */
	private static final long START_GREETING_MS =
			Long.getLong("mlps.renode.startGreetingMs", 25_000L);

	/** Start attempts in container mode before giving up. */
	private static final int START_VERSUCHE =
			Integer.getInteger("mlps.renode.startVersuche", 4).intValue();

	/** How long to wait for the port to go quiet after {@code rm -f}. */
	private static final long PORT_RUHE_MS =
			Long.getLong("mlps.renode.portRuheMs", 20_000L);

	private final String renodeExe;
	private final int monitorPort;
	/** Port actually used (D59: searched anew from the base port at every start). */
	private int activePort;
	private Process renode;
	private Socket socket;
	private BufferedReader in;
	private PrintStream out;

	/** Ring buffer of the last monitor interactions (crash diagnosis, D48). */
	private final java.util.ArrayDeque<String> recentIo = new java.util.ArrayDeque<>();
	private static final int RECENT_MAX = 40;

	private void record(final String entry) {
		this.recentIo.addLast(entry);
		while (this.recentIo.size() > RECENT_MAX) {
			this.recentIo.removeFirst();
		}
	}

	/** Last sent commands + answers, oldest first. */
	public String recentIo() {
		return String.join("\n", this.recentIo);
	}

	public RenodeMonitor(final String renodeExe, final int monitorPort) throws Exception {
		this.renodeExe = renodeExe;
		this.monitorPort = monitorPort;
		// D59: leave no orphaned Renode process behind, also at a regular or
		// abrupt JVM end (the child process is ended by the FMU host).
		Runtime.getRuntime().addShutdownHook(new Thread(this::killTree, "renode-killer"));
		start();
	}

	/**
	 * Does Renode run in a container? Then the process this class knows is
	 * only the engine CLIENT - the container itself holds the port and
	 * survives {@link #killTree()}.
	 */
	private boolean istContainer() {
		return this.renodeExe != null
				&& this.renodeExe.toLowerCase(java.util.Locale.ROOT).endsWith("-container.cmd");
	}

	/** Determined once: with 100 jobs per recycling there would otherwise be
	 *  hundreds of superfluous `--version` calls. "" = none found. */
	private static volatile String engineCache;

	/** Engine as in the launcher: podman preferred, docker as a fallback. */
	private static String engine() {
		if (engineCache != null) {
			return engineCache.isEmpty() ? null : engineCache;
		}
		final String gefunden = sucheEngine();
		engineCache = gefunden == null ? "" : gefunden;
		return gefunden;
	}

	private static String sucheEngine() {
		for (final String e : new String[] { "podman", "docker" }) {
			try {
				final Process p = new ProcessBuilder(e, "--version")
						.redirectErrorStream(true).redirectOutput(ProcessBuilder.Redirect.DISCARD).start();
				if (p.waitFor(10, java.util.concurrent.TimeUnit.SECONDS) && p.exitValue() == 0) {
					return e;
				}
			} catch (final Exception ignored) {
				// try the next engine
			}
		}
		return null;
	}

	/**
	 * Remove the container for a port. Name as in the launcher:
	 * {@code mlps-renode-<port>} (renode-container.cmd, %3 is the port).
	 */
	private void entferneContainer(final int port) {
		final String eng = engine();
		if (eng == null) {
			return;
		}
		try {
			final Process p = new ProcessBuilder(eng, "rm", "-f", "mlps-renode-" + port)
					.redirectErrorStream(true).redirectOutput(ProcessBuilder.Redirect.DISCARD).start();
			p.waitFor(30, java.util.concurrent.TimeUnit.SECONDS);
		} catch (final Exception ignored) {
			// best effort - the port check in start() judges right after anyway
		}
	}

	private void start() throws Exception {
		// PORT ASSIGNMENT (finding of 07.08.2026, D86).
		//
		// D59 introduced the search from the base port: a hanging old instance
		// should not prevent a restart. For NATIVE Renode this is right -
		// killTree() frees the port, the probing only catches leftovers.
		//
		// With the container migration (D65) this turned into a CONSUMPTION
		// COUNTER. killTree() ends the podman client; the container keeps
		// running and holds its port. Every recycling (every 100 jobs, D59)
		// thus burned a port and left an orphaned container behind. After 63
		// cycles - measured exactly so - [3579..3642] was exhausted, Renode
		// delivered nothing more, and the 63 orphans then also blocked
		// `static-switch`, `policy` and `ablation`.
		//
		// In container mode the container is therefore removed FIRST and then
		// ONLY the base port is used. If it is still taken after that,
		// something is wrong - that must be reported, not worked around. Exactly
		// the silent evasion hid the consumption for 63 cycles.
		if (!istContainer()) {
			this.activePort = findFreePort(this.monitorPort);
			starteInstanz(CMD_TIMEOUT_MS);
			return;
		}
		// CONTAINER MODE (D87). The container is removed first, then we wait
		// until nobody ACCEPTS on the port any more - via a connect probe, not
		// via bind.
		//
		// The difference is the whole point: the version of 07.08. checked here
		// with a ServerSocket whether 3579 is free, and thus started a race
		// against podman's `-p 127.0.0.1:3579:3579` - whoever tests a port by
		// taking it stands in the way of whoever needs it. A connect takes
		// nothing. If it is refused, the port really is quiet; if it succeeds,
		// someone still holds it, and exactly then we must not start.
		Exception letzter = null;
		for (int versuch = 1; versuch <= START_VERSUCHE; versuch++) {
			entferneContainer(this.monitorPort);
			if (!warteBisPortStill(this.monitorPort, PORT_RUHE_MS)) {
				System.err.println("[RenodeRs] Port " + this.monitorPort + " still accepts connections after "
						+ PORT_RUHE_MS + " ms - attempt " + versuch
						+ " starts anyway.");
			}
			this.activePort = this.monitorPort;
			try {
				starteInstanz(START_GREETING_MS);
				if (versuch > 1) {
					System.err.println("[RenodeRs] Renode container ready only at attempt "
							+ versuch + ".");
				}
				return;
			} catch (final Exception e) {
				letzter = e;
				System.err.println("[RenodeRs] Start attempt " + versuch + "/" + START_VERSUCHE
						+ " failed: " + e.getMessage());
				raeumeVersuchAb();
			}
		}
		throw new IllegalStateException("Renode container not ready after " + START_VERSUCHE
				+ " attempts (port " + this.monitorPort + ")", letzter);
	}

	/**
	 * Waits until nobody ACCEPTS a connection on the port any more.
	 *
	 * Deliberately via connect instead of bind: a bind would take the port and
	 * block the container's way (failed attempt of 07.08.). A refused
	 * connection is the proof that nobody listens - and it leaves nothing
	 * behind.
	 *
	 * @return true if the port is quiet; false on timeout.
	 */
	private static boolean warteBisPortStill(final int port, final long timeoutMs) {
		final long deadline = System.currentTimeMillis() + timeoutMs;
		while (System.currentTimeMillis() < deadline) {
			try (Socket probe = new Socket()) {
				probe.connect(new java.net.InetSocketAddress("127.0.0.1", port), 500);
			} catch (final Exception abgelehnt) {
				return true;
			}
			try {
				Thread.sleep(250);
			} catch (final InterruptedException e) {
				Thread.currentThread().interrupt();
				return false;
			}
		}
		return false;
	}

	/** Clean up a failed start attempt completely. */
	private void raeumeVersuchAb() {
		try {
			if (this.socket != null) {
				this.socket.close();
			}
		} catch (final Exception ignored) {
			// best effort
		}
		this.socket = null;
		this.in = null;
		this.out = null;
		if (this.renode != null) {
			this.renode.destroyForcibly();
			try {
				this.renode.waitFor(10, java.util.concurrent.TimeUnit.SECONDS);
			} catch (final InterruptedException e) {
				Thread.currentThread().interrupt();
			}
		}
		entferneContainer(this.activePort);
	}

	/** Start Renode, connect and fetch the greeting. */
	private void starteInstanz(final long begruessungsFrist) throws Exception {
		// --plain: no ANSI/colors (clean parsing); -P: monitor on a socket
		// instead of a window. IMPORTANT: NOT --disable-xwt (sets HideMonitor
		// and suppresses the socket monitor -> the port would stay closed).
		// Verified against Renode 1.16.1 (D40).
		this.renode = new ProcessBuilder(this.renodeExe, "--plain", "-P", Integer.toString(this.activePort))
				.redirectError(ProcessBuilder.Redirect.INHERIT).start();
		Socket connected = null;
		Exception last = null;
		for (int attempt = 0; attempt < 120 && connected == null; attempt++) {
			Thread.sleep(250);
			try {
				connected = new Socket("127.0.0.1", this.activePort);
			} catch (final Exception e) {
				last = e;
				if (!this.renode.isAlive()) {
					throw new IllegalStateException("Renode ended immediately (exit "
							+ this.renode.exitValue() + ")");
				}
			}
		}
		if (connected == null) {
			throw new IllegalStateException("Renode monitor port not reachable", last);
		}
		this.socket = connected;
		this.in = new BufferedReader(new InputStreamReader(this.socket.getInputStream(), StandardCharsets.UTF_8));
		this.out = new PrintStream(this.socket.getOutputStream(), true, StandardCharsets.UTF_8);
		// This is where it is decided: in container mode a successful connect
		// says nothing - only the greeting proves that Renode itself answers.
		drainGreeting(begruessungsFrist);
	}

	/** Return the first free TCP port from basePort on (wildcard bind as Renode does). */
	private static int findFreePort(final int basePort) {
		for (int p = basePort; p < basePort + 64; p++) {
			try (java.net.ServerSocket probe = new java.net.ServerSocket(p)) {
				return p;
			} catch (final java.io.IOException busy) {
				// taken (e.g. a hanging old instance) -> check the next one
			}
		}
		throw new IllegalStateException(
				"No free Renode monitor port in [" + basePort + ".." + (basePort + 63) + "]");
	}

	/**
	 * Kill the Renode process including its descendants (D59).
	 * destroyForcibly() alone would leave any child processes behind; and with
	 * an exhausted restart limit nothing was killed AT ALL before — the hanging
	 * instance outlived the run and blocked port + memory ("Out of memory",
	 * AddressAlreadyInUse, 22.07.).
	 */
	private void killTree() {
		if (this.renode == null) {
			return;
		}
		try {
			this.renode.descendants().forEach(ph -> {
				try {
					ph.destroyForcibly();
				} catch (final Exception ignored) {
					// best effort
				}
			});
		} catch (final Exception ignored) {
			// best effort
		}
		this.renode.destroyForcibly();
		try {
			this.renode.waitFor(10, java.util.concurrent.TimeUnit.SECONDS);
		} catch (final InterruptedException e) {
			Thread.currentThread().interrupt();
		}
		// AND THE CONTAINER (finding of 07.08.2026, D86). Up to here only the
		// engine CLIENT has ended - `podman run` starts the container as an
		// independent object that survives the kill of the caller and keeps
		// holding its port. Whoever started the container must also tear it
		// down; `--rm` in the launcher only applies at a regular end.
		if (istContainer()) {
			entferneContainer(this.activePort);
		}
	}

	/**
	 * Replace a hanging Renode instance hard (D58): kill the old process,
	 * close the socket, start fresh (the same port — the listener is freed with
	 * the process; the connect loop in {@link #start()} waits up to 30 s). The
	 * caller must then run {@code setUpMachine} again (load platform/ELF,
	 * recalibrate the rate) — {@link RenodeTimingModel} does so in the restart
	 * path.
	 */
	public void restart() throws Exception {
		record("~ restart of the Renode instance (hang/recycling)");
		try {
			if (this.socket != null) {
				this.socket.close();
			}
		} catch (final Exception ignored) {
			// the socket is lost anyway
		}
		killTree();
		start();
	}

	/** Units per virtual second (measured once, for the estimate). */
	private double unitsPerVirtualSecond = 16000.0;

	/**
	 * Builds the machine, loads platform + guest ELF and measures the progress
	 * rate once (units per virtual second), so that the service time
	 * measurement gets by with ONE estimated RunFor instead of polling.
	 * platform/elf are absolute paths (or Renode @ paths).
	 */
	public void setUpMachine(final String platform, final String elf, final long markerAddr) {
		command("mach create \"mlps\"");
		command("machine LoadPlatformDescription @" + platform);
		command("sysbus LoadELF @" + elf.replace('\\', '/'));
		// WARMUP: the first RunFor contains startup/reset overhead (a few
		// units) -> discarded, so that the calibration measures a stable rate.
		// Without warmup the rate is occasionally underestimated massively,
		// which triggers a catastrophically large RunFor estimate (D40
		// finding: a single service time of 428 s instead of 1.85 s).
		command("emulation RunFor \"0.100000\"");
		final long before = readMarker(markerAddr, 0L, plausibleUnits(0.1));
		command("emulation RunFor \"0.100000\"");
		final long after = readMarker(markerAddr, before, plausibleUnits(0.1));
		final double measured = (after - before) / 0.1;
		// plausibility: below a lower bound do not use the estimate (the poll
		// loop takes over), so that a wrong measurement does not pour the
		// whole time budget into ONE RunFor.
		this.unitsPerVirtualSecond = measured >= 1000.0 ? measured : 16000.0;
	}

	/**
	 * Lets the (continuously running) guest compute on until the progress word
	 * at {@code markerAddr} reaches the value {@code targetMarker}, and returns
	 * the instructions executed meanwhile (delta, authoritative fidelity
	 * measure). NO reset — it would pause the CPU (D40 finding).
	 */
	public long runUntilMarker(final long markerAddr, final long targetMarker, final double maxSeconds,
			final double blockSeconds) {
		final long instructionsAtStart = executedInstructions();
		double elapsed = 0.0;
		int runFor = 0;   // E26
		long current = readMarker(markerAddr, this.knownMarker, GLITCH_RETRIES + 1L);
		final long glitchesAtStart = this.markerGlitches;
		// ADAPTIVE follow-up steps (D58): the old fixed blockSeconds poll loop
		// produced HUNDREDS of 10 ms RunFors per job when the rate was
		// misestimated (multi-kernel guest: slow kernels fall well below the
		// calibrated frame rate) — with millions of RunFor commands the
		// probability of the (rare) Renode RunFor hang rises (D58 finding) and
		// the wall time explodes. Now: each step covers the current deficit
		// with the rate LEARNED along the way (EWMA); the steps shrink to
		// blockSeconds towards the target — the final accuracy (overshoot <=
		// one blockSeconds step) stays as before, the number of commands falls
		// from O(deficit/rate/10ms) to a few steps per job.
		while (Long.compareUnsigned(current, targetMarker) < 0 && elapsed < maxSeconds) {
			final long deficit = targetMarker - current;
			final double step = Math.max(blockSeconds,
					Math.min(maxSeconds - elapsed, deficit / this.unitsPerVirtualSecond));
			command("emulation RunFor \"" + formatSeconds(step) + "\"");
			elapsed += step;
			runFor++;   // E26
			final long next = readMarker(markerAddr, current, plausibleUnits(step));
			if (next > current && step > 0) {
				final double observed = (next - current) / step;
				// EWMA 50/50: learns a kernel change in a few steps, smooths
				// measurement noise; lower bound as in setUpMachine.
				this.unitsPerVirtualSecond = Math.max(1000.0,
						0.5 * this.unitsPerVirtualSecond + 0.5 * observed);
			}
			current = next;
		}
		// E26: observation of the last run (bookkeeping only); E48: the extra microsecond of a
		// repeated read belongs to the job
		final long repeated = this.markerGlitches - glitchesAtStart;
		this.lastVirtualSeconds = elapsed + repeated * GLITCH_STEP_S;
		this.lastRunFor = runFor + (int) repeated;
		this.lastMarker = current;
		return executedInstructions() - instructionsAtStart;
	}

	// ---- E48: reading the progress word ----------------------------------------------------------

	/**
	 * E48: in {@code renode-worker-multi.elf} the guest keeps its random state {@code rng} at the
	 * address of the progress word (0x20000000, {@code .data}). Every work unit first stores the
	 * random state there and one instruction later the unit counter. A RunFor that ends between
	 * the two stores reads the random state, a 32-bit value without relation to the progress
	 * (verified with Renode 1.16.1 by single-stepping: 0x62385F5B instead of 0x665 at
	 * PC 0x8000056). LR1 on the server: two to three jobs per 8000 started from such a value and
	 * ran into the budget (E46); a read inside the loop ended a job early, unnoticed.
	 *
	 * <p>The window is one instruction. One more microsecond of virtual time (100 instructions at
	 * the 100 MIPS of the platform, far fewer than one work unit of about 6500) always ends past
	 * it, so a read that cannot be the counter is repeated after {@code RunFor} of 1 us. Checked
	 * with Renode 1.16.1: in a scan in steps of 1 us the raw read after step 2151 returned
	 * 0xD9451F4E, the repeated read 3308 after 3307; 300 jobs without such a read give the same service times as before.
	 */
	static final double GLITCH_STEP_S = 1e-6;
	/** Repetitions of an implausible read before it counts as a hang. */
	static final int GLITCH_RETRIES = 4;
	/** Upper bound of the guest rate for the plausibility window [units per virtual second]. */
	private static final double MAX_UNITS_PER_SECOND =
			Double.parseDouble(System.getProperty("mlps.renode.maxUnitsPerSecond", "1000000"));

	/** E48: reads of the progress word that were repeated (observable {@code markerGlitches}). */
	long markerGlitches;
	/** E48: last accepted value of the progress word on this instance. */
	long knownMarker;

	/** Largest plausible progress within {@code seconds} of virtual time, plus slack. */
	static long plausibleUnits(final double seconds) {
		return (long) Math.ceil(seconds * MAX_UNITS_PER_SECOND) + GLITCH_RETRIES + 1L;
	}

	/** {@code value} lies in [from, from + span] (unsigned, the progress word only grows). */
	static boolean plausible(final long value, final long from, final long span) {
		return Long.compareUnsigned(value, from) >= 0 && Long.compareUnsigned(value - from, span) <= 0;
	}

	/**
	 * E48: reads the progress word and accepts it only in [from, from + span]; otherwise lets
	 * the guest run 1 us and reads again. After {@link #GLITCH_RETRIES} repetitions the
	 * instance counts as hung (restart, the job is measured again, D58).
	 */
	long readMarker(final long markerAddr, final long from, final long span) {
		long value = readWord(markerAddr);
		long upper = span;
		for (int i = 0; i < GLITCH_RETRIES && !plausible(value, from, upper); i++) {
			this.markerGlitches++;
			record("~ progress word " + value + " outside [" + from + ", " + from + " + " + upper
					+ "] - RunFor 1 us, read again (E48)");
			command("emulation RunFor \"" + formatSeconds(GLITCH_STEP_S) + "\"");
			upper += plausibleUnits(GLITCH_STEP_S);
			value = readWord(markerAddr);
		}
		if (!plausible(value, from, upper)) {
			throw new Hung("progress word " + value + " stays outside [" + from + ", " + from + " + " + upper
					+ "] after " + GLITCH_RETRIES + " repetitions");
		}
		this.knownMarker = value;
		return value;
	}

	/** Progress word as last read by {@link #runUntilMarker} or the calibration (E48). */
	long knownMarker() {
		return this.knownMarker;
	}

	/** E26: virtual Renode time of the last {@link #runUntilMarker} run [s]. */
	double lastVirtualSeconds = Double.NaN;
	/** E26: number of RunFor commands in the last run. */
	int lastRunFor;
	/** E26: progress word after the last run. */
	long lastMarker;

	/** E26: learned guest rate (units per virtual second). */
	double unitsPerVirtualSecond() {
		return this.unitsPerVirtualSecond;
	}

	/** Number of instructions executed by the CPU (fidelity measure). */
	public long executedInstructions() {
		return readNumber("sysbus.cpu ExecutedInstructions");
	}

	/** Read a word from the system bus (guest progress marker). */
	public long readWord(final long address) {
		return readNumber(String.format("sysbus ReadDoubleWord 0x%X", address));
	}

	/**
	 * Write a word to the system bus (C1/D50: kernel id into the guest's
	 * mailbox, so that the guest executes the type-specific kernel per job).
	 * Pure write command without a return value; the echo-anchored reader
	 * (D48) consumes the answer cleanly.
	 */
	public void writeWord(final long address, final long value) {
		command(String.format("sysbus WriteDoubleWord 0x%X 0x%X", address, value));
	}

	// ---- internal monitor communication ------------------------------------

	private void drainGreeting(final long frist) throws Exception {
		// the banner "Renode, version ..." ends with the `(monitor) ` prompt; no
		// echo to expect, so read without an echo anchor.
		readUntilPrompt(null, frist);
	}

	/**
	 * Reads the answer to a command — anchored at the ECHO of the command (D48
	 * fix). Renode sends `<echo> <result> (mlps) ` per command, the prompt
	 * sometimes TWICE and in several socket chunks. The earlier version
	 * stopped at the FIRST prompt and pulled the second one non-blocking — with
	 * an unlucky chunk boundary sometimes a prompt fragment, sometimes a whole
	 * second prompt stayed in the buffer and was read at the NEXT command as
	 * its answer (value missing -> "no number"). The desync drifted over many
	 * commands and tipped over reproducibly at the second job.
	 *
	 * Fix: accept a prompt as terminal only AFTER the echo of the sent command
	 * has appeared in the stream. This discards stale prompt (fragments) at the
	 * beginning without fixed waiting times (speed is kept).
	 * {@code expectEcho == null} = no anchor (greeting).
	 */
	private String readUntilPrompt(final String expectEcho) {
		return readUntilPrompt(expectEcho, CMD_TIMEOUT_MS);
	}

	private String readUntilPrompt(final String expectEcho, final long frist) {
		final StringBuilder sb = new StringBuilder();
		final long deadline = System.currentTimeMillis() + frist;
		boolean echoSeen = expectEcho == null;
		boolean complete = false;
		try {
			while (System.currentTimeMillis() < deadline) {
				this.socket.setSoTimeout(2000);
				final int ch;
				try {
					ch = this.in.read();
				} catch (final java.net.SocketTimeoutException e) {
					if (echoSeen && endsWithPrompt(sb)) {
						complete = true;
						break;
					}
					continue;
				}
				if (ch == -1) {
					// EOF: the Renode process/socket is gone — treat as a hang.
					break;
				}
				sb.append((char) ch);
				if (!echoSeen) {
					final int idx = sb.indexOf(expectEcho);
					if (idx >= 0) {
						echoSeen = true;
						// discard everything BEFORE the echo — this removes a
						// (partial) prompt left over from the previous command
						// that would otherwise stick to the echo line and defeat
						// the cleanup (D48 desync fix, verified by simulation).
						if (idx > 0) {
							sb.delete(0, idx);
						}
					}
				}
				// count a prompt as the end only after the echo.
				if (echoSeen && (ch == ')' || ch == ' ' || ch == '\n') && endsWithPrompt(sb)) {
					complete = true;
					break;
				}
			}
		} catch (final Hung h) {
			throw h;
		} catch (final Exception e) {
			throw new IllegalStateException("Renode read error", e);
		}
		if (!complete) {
			// BEFORE (up to D57): silently return the partial content — this let
			// a hanging RunFor drift unnoticed into "no number" and 4 useless
			// resyncs (120 s each -> the observed ~10 min blocks). NOW: report
			// the hang explicitly, so that the restart path
			// (RenodeTimingModel) takes effect at once.
			throw new Hung("Renode does not respond within " + frist + " ms"
					+ (expectEcho == null ? "" : " to \"" + expectEcho + "\"")
					+ (echoSeen ? " (echo came, prompt missing — hang in command execution)"
							: " (no echo — monitor/socket dead)")
					+ "; content so far: \"" + sb.toString().replace('\n', ' ').trim() + "\"");
		}
		return sb.toString();
	}

	private static boolean endsWithPrompt(final CharSequence sb) {
		final int from = Math.max(0, sb.length() - 40);
		return PROMPT_TAIL.matcher(sb.subSequence(from, sb.length())).find();
	}

	/**
	 * Sends a command and returns the answer WITHOUT the echo line and
	 * WITHOUT the closing prompt.
	 */
	private String command(final String cmd) {
		this.out.println(cmd);
		// read anchored at the echo of the command (D48): discards stale
		// prompt fragments from the previous command before the prompt of this
		// command counts as the end.
		final String raw = readUntilPrompt(cmd.trim());
		// replace \r too (D59): bare CRs made the recentIo diagnosis overwrite
		// lines/look unreadable when printed (log of 22.07.).
		record("> " + cmd + "\n< " + raw.replace('\n', ' ').replace('\r', ' ').trim());
		if (raw.contains("There was an error executing command")) {
			throw new IllegalStateException("Renode error at '" + cmd + "': " + raw.replace('\n', ' ').trim());
		}
		// remove echo, empty lines and (double) prompt lines — only the actual
		// answer remains. Split on any CR/LF sequences.
		final StringBuilder cleaned = new StringBuilder();
		for (final String lineRaw : raw.split("[\\r\\n]+")) {
			final String trimmed = lineRaw.trim();
			if (trimmed.isEmpty() || trimmed.equals(cmd.trim())
					|| PROMPT_TAIL.matcher(trimmed).matches()) {
				continue;
			}
			cleaned.append(trimmed).append('\n');
		}
		return cleaned.toString();
	}

	/** Retries for readNumber (with a resync between the attempts, D57). */
	private static final int READ_ATTEMPTS = 4;

	private long readNumber(final String cmd) {
		// The echo anchor (readUntilPrompt) prevents the prompt desync in the
		// normal case. In very long runs (millions of monitor commands) an
		// asynchronous Renode line or a socket timeout can still rarely shift
		// the stream; then the answer yields no value. Previously (D48) it was
		// repeated only ONCE — but into the same, still polluted stream, so it
		// failed "even after retry" (fs-renode-only, 3x fmi3Status=3 deep in the
		// run). Fix (D57): up to READ_ATTEMPTS attempts and BEFORE every new
		// attempt empty the receive buffer (resync), so that the echo-anchored
		// read starts on a clean stream. The commands (ReadDoubleWord,
		// ExecutedInstructions) are idempotent — sending them again is harmless
		// and saves the million-job run from a residual glitch.
		String response = "";
		for (int attempt = 0; attempt < READ_ATTEMPTS; attempt++) {
			if (attempt > 0) {
				record("~ resync (attempt " + (attempt + 1) + "/" + READ_ATTEMPTS + ") before: " + cmd);
				resync();
			}
			response = command(cmd);
			final Matcher matcher = HEX.matcher(response);
			if (matcher.find()) {
				return Long.parseUnsignedLong(matcher.group(1), 16);
			}
			final Matcher dec = Pattern.compile("-?\\d+").matcher(response);
			if (dec.find()) {
				return Long.parseLong(dec.group());
			}
		}
		throw new IllegalStateException("No number in the Renode answer to \"" + cmd
				+ "\" (even after " + READ_ATTEMPTS + " attempts with resync): " + response);
	}

	/**
	 * Restores a clean receive state after a desync (D57): discards all monitor
	 * bytes already present (stuck or asynchronous) without blocking
	 * ({@link BufferedReader#ready()}). The following echo-anchored
	 * {@link #command} thus starts on an empty buffer and finds its echo
	 * reliably again. Only the socket reception is touched — the emulation
	 * stays untouched, the following idempotent reads return the correct
	 * current value.
	 */
	private void resync() {
		try {
			int guard = 0;
			while (this.in.ready() && guard++ < 1_000_000) {
				if (this.in.read() == -1) {
					break;
				}
			}
		} catch (final Exception ignore) {
			// best effort — if the actual read fails afterwards, the abort takes effect
		}
	}

	private static String formatSeconds(final double seconds) {
		return String.format(java.util.Locale.ROOT, "%.6f", seconds);
	}

	@Override
	public void close() {
		try {
			this.out.println("quit");
		} catch (final Exception ignored) {
			// the process is killed hard
		}
		killTree();
	}
}
