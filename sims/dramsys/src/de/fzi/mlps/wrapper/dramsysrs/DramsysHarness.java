package de.fzi.mlps.wrapper.dramsysrs;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.io.PrintStream;
import java.nio.charset.StandardCharsets;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.BlockingQueue;
import java.util.concurrent.LinkedBlockingQueue;
import java.util.concurrent.TimeUnit;

/**
 * STDIO client for the SystemC TLM harness in the DRAMSys container (R6, D65).
 *
 * Starts the launcher (containers\dramsys\dramsys-container.cmd or whatever
 * {@code mlps.dramsys.cmd} says) as a child process and speaks the oracle
 * protocol via stdin/stdout:
 *
 * <pre>
 *   at start:          MLPS-DRAMSYS-HARNESS 1 READY &lt;config&gt;
 *   PING            -&gt; PONG
 *   SIM &lt;n&gt; &lt;stride&gt; -&gt; TIME &lt;ps&gt;
 *   QUIT / EOF      -&gt; clean sc_stop
 * </pre>
 *
 * IMPORTANT (harness docs): stdout also contains SystemC/DRAMSys banners.
 * The reader thread therefore filters strictly on the protocol prefixes
 * {@code MLPS-DRAMSYS}, {@code PONG}, {@code TIME}, {@code ERR}; all other
 * lines are only recorded in the ring buffer for diagnosis.
 *
 * Unlike RenodeMonitor there is NO port and NO bridge (STDIO instead of
 * Telnet) and no self-healing: DRAMSys is a short-lived, deterministic batch
 * simulator without observed hangs; a timeout is a hard error here.
 */
public final class DramsysHarness {

	private static final int RECENT_MAX = 40;

	private final String launcherCmd;
	private final String configArg;
	private final long startTimeoutMs;
	private final long cmdTimeoutMs;

	private Process process;
	private PrintStream toHarness;
	private final BlockingQueue<String> protocolLines = new LinkedBlockingQueue<>();
	private final ArrayDeque<String> recentIo = new ArrayDeque<>();

	public DramsysHarness(final String launcherCmd, final String configArg,
			final long startTimeoutMs, final long cmdTimeoutMs) throws Exception {
		this.launcherCmd = launcherCmd;
		this.configArg = configArg;
		this.startTimeoutMs = startTimeoutMs;
		this.cmdTimeoutMs = cmdTimeoutMs;
		start();
	}

	private void start() throws Exception {
		final List<String> cmd = new ArrayList<>();
		cmd.add(this.launcherCmd);
		if (this.configArg != null && !this.configArg.isBlank()) {
			cmd.add(this.configArg);
		}
		this.process = new ProcessBuilder(cmd).start();
		this.toHarness = new PrintStream(this.process.getOutputStream(), true, StandardCharsets.US_ASCII);

		// stdout: protocol lines (filtered) into the queue, the rest only into the diagnosis log.
		final Thread reader = new Thread(this::pumpStdout, "dramsys-stdout");
		reader.setDaemon(true);
		reader.start();
		// stderr: only drain (otherwise the container blocks) + diagnosis.
		final Thread errReader = new Thread(this::pumpStderr, "dramsys-stderr");
		errReader.setDaemon(true);
		errReader.start();

		// wait for the greeting (container boot + DRAMSys init take time; only the
		// READY line counts - like the monitor greeting of the R5 containers).
		final String greeting = await("MLPS-DRAMSYS-HARNESS", this.startTimeoutMs);
		record("<< " + greeting);
		// secure the protocol handshake.
		send("PING");
		final String pong = await("PONG", this.cmdTimeoutMs);
		if (!"PONG".equals(pong)) {
			throw new IllegalStateException("Unexpected PING answer: " + pong);
		}
	}

	private void pumpStdout() {
		try (BufferedReader in = new BufferedReader(
				new InputStreamReader(this.process.getInputStream(), StandardCharsets.UTF_8))) {
			String line;
			while ((line = in.readLine()) != null) {
				final String t = line.trim();
				if (t.startsWith("MLPS-DRAMSYS") || t.startsWith("PONG")
						|| t.startsWith("TIME") || t.startsWith("STATS") || t.startsWith("ERR")) {
					this.protocolLines.add(t);
				} else if (!t.isEmpty()) {
					record("~~ " + t); // SystemC/DRAMSys banner: diagnosis only
				}
			}
		} catch (final Exception e) {
			record("!! stdout reader ended: " + e);
		}
	}

	private void pumpStderr() {
		try (BufferedReader in = new BufferedReader(
				new InputStreamReader(this.process.getErrorStream(), StandardCharsets.UTF_8))) {
			String line;
			while ((line = in.readLine()) != null) {
				record("e~ " + line);
			}
		} catch (final Exception e) {
			record("!! stderr reader ended: " + e);
		}
	}

	private void send(final String line) {
		record(">> " + line);
		this.toHarness.println(line);
		if (this.toHarness.checkError()) {
			throw new IllegalStateException("Writing to the DRAMSys harness failed (process dead? exit="
					+ (this.process.isAlive() ? "running" : this.process.exitValue()) + ")");
		}
	}

	/** Next protocol line with the expected prefix; ERR becomes an error. */
	private String await(final String expectedPrefix, final long timeoutMs) throws Exception {
		final long deadline = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(timeoutMs);
		while (true) {
			final long left = TimeUnit.NANOSECONDS.toMillis(deadline - System.nanoTime());
			if (left <= 0) {
				throw new IllegalStateException("Timeout (" + timeoutMs + " ms) while waiting for '"
						+ expectedPrefix + "'; process " + (this.process.isAlive() ? "running" : "dead"));
			}
			final String line = this.protocolLines.poll(left, TimeUnit.MILLISECONDS);
			if (line == null) {
				continue; // deadline check above
			}
			if (line.startsWith("ERR")) {
				record("<< " + line);
				throw new IllegalStateException("Harness reports an error: " + line);
			}
			if (line.startsWith(expectedPrefix)) {
				record("<< " + line);
				return line;
			}
			record("?? unexpected: " + line); // e.g. a late line - skip
		}
	}

	/** Simulates n accesses with the stride; returns the simulated time in ps. */
	public long simulate(final long accesses, final long stride) throws Exception {
		send("SIM " + accesses + " " + stride);
		final String reply = await("TIME", this.cmdTimeoutMs);
		return Long.parseLong(reply.substring("TIME".length()).trim());
	}

	/** Last I/O lines for crash diagnosis (D48 pattern). */
	/** E26: does the harness know STATS? null = not asked yet. */
	private Boolean statsSupported;

	/**
	 * E26: observables of the harness ({@code STATS name=value ...}): last
	 * batch, sums, DRAMSys statistics, with DRAMPower the energy. A harness
	 * without STATS (older base image) yields an empty table.
	 */
	public java.util.Map<String, Double> stats() throws Exception {
		final java.util.Map<String, Double> out = new java.util.LinkedHashMap<>();
		if (Boolean.FALSE.equals(this.statsSupported)) {
			return out;
		}
		send("STATS");
		final String reply;
		try {
			reply = await("STATS", this.cmdTimeoutMs);
		} catch (final IllegalStateException e) {
			// matches the harness output in sims/dramsys/base (German, kept unchanged)
			if (this.process.isAlive() && String.valueOf(e.getMessage()).contains("unbekanntes Kommando")) {
				this.statsSupported = false;
				return out;
			}
			throw e;
		}
		this.statsSupported = true;
		for (final String token : reply.substring("STATS".length()).trim().split("\\s+")) {
			final int eq = token.indexOf('=');
			if (eq > 0) {
				out.put(token.substring(0, eq), parse(token.substring(eq + 1)));
			}
		}
		return out;
	}

	private static double parse(final String v) {
		return switch (v) {
		case "NaN", "nan" -> Double.NaN;
		case "Infinity", "inf" -> Double.POSITIVE_INFINITY;
		case "-Infinity", "-inf" -> Double.NEGATIVE_INFINITY;
		default -> Double.parseDouble(v);
		};
	}

	public synchronized String recentIo() {
		return String.join("\n", this.recentIo);
	}

	private synchronized void record(final String entry) {
		this.recentIo.addLast(entry);
		while (this.recentIo.size() > RECENT_MAX) {
			this.recentIo.removeFirst();
		}
	}

	public void close() {
		try {
			if (this.process != null && this.process.isAlive()) {
				send("QUIT");
				if (!this.process.waitFor(10, TimeUnit.SECONDS)) {
					this.process.destroyForcibly();
				}
			}
		} catch (final Exception e) {
			if (this.process != null) {
				this.process.destroyForcibly();
			}
		}
	}
}
