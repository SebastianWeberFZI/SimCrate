package de.fzi.mlps.wrapper.gem5rs;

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
 * STDIO client for the MLPS oracle driver in the gem5 container (R7, D68).
 *
 * Starts the launcher (containers\gem5\gem5-container.cmd or whatever
 * {@code mlps.gem5.cmd} says) as a child process and speaks the oracle
 * protocol via stdin/stdout - the same pattern as the DRAMSys harness (R6);
 * the peer here is the persistent Python driver {@code mlps-driver.py}, which
 * starts the stock util/tlm example binary PER batch (SystemC allows only one
 * elaboration per process):
 *
 * <pre>
 *   at start:          MLPS-GEM5-HARNESS 1 READY &lt;template.ini&gt;
 *   PING            -&gt; PONG
 *   SIM &lt;n&gt; &lt;stride&gt; -&gt; TIME &lt;ps&gt;
 *   SIM &lt;n&gt; &lt;stride&gt; &lt;ws&gt; -&gt; TIME &lt;ps&gt;   (E55: working set in bytes)
 *   QUIT / EOF      -&gt; driver end
 * </pre>
 *
 * The reader thread filters strictly on the protocol prefixes
 * {@code MLPS-GEM5}, {@code PONG}, {@code TIME}, {@code ERR}; all other lines
 * (engine/banner noise) only go into the diagnosis ring buffer.
 *
 * As with the DRAMSys client: NO port, NO bridge, no self-healing - the
 * driver is deterministic and batch-like, a timeout is a hard error. gem5
 * batches are EXPENSIVE, though (fresh process, SE boot + near-cycle-accurate
 * simulation) - so the command timeout default at the caller (Gem5RsMain) is
 * 10 min instead of 2 min.
 */
public final class Gem5Harness {

	// 200 instead of 40 (R7 diagnosis): on batch errors the driver dumps the
	// last ~160 gem5.sc output lines via stderr into this ring.
	private static final int RECENT_MAX = 200;

	private final String launcherCmd;
	private final String configArg;
	private final long startTimeoutMs;
	private final long cmdTimeoutMs;

	private Process process;
	private PrintStream toHarness;
	private final BlockingQueue<String> protocolLines = new LinkedBlockingQueue<>();
	private final ArrayDeque<String> recentIo = new ArrayDeque<>();

	public Gem5Harness(final String launcherCmd, final String configArg,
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
		final Thread reader = new Thread(this::pumpStdout, "gem5-stdout");
		reader.setDaemon(true);
		reader.start();
		// stderr: only drain (otherwise the container blocks) + diagnosis.
		final Thread errReader = new Thread(this::pumpStderr, "gem5-stderr");
		errReader.setDaemon(true);
		errReader.start();

		// wait for the greeting (container boot + gem5 init take time; only the
		// READY line counts - like the monitor greeting of the R5 containers).
		final String greeting = await("MLPS-GEM5-HARNESS", this.startTimeoutMs);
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
				if (t.startsWith("MLPS-GEM5") || t.startsWith("PONG")
						|| t.startsWith("TIME") || t.startsWith("RESTORED") || t.startsWith("STATS")
						|| t.startsWith("ERR")) {
					this.protocolLines.add(t);
				} else if (!t.isEmpty()) {
					record("~~ " + t); // SystemC/gem5 banner: diagnosis only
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
			throw new IllegalStateException("Writing to the gem5 harness failed (process dead? exit="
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
	public long simulate(final long units, final long stride) throws Exception {
		return simulate(units, stride, 0L);
	}

	/**
	 * LR4 (E55): with a working set (bytes, &gt; 0) the driver runs worker-ws, whose
	 * accesses wrap at the working set; 0 sends the two-number line of before.
	 */
	public long simulate(final long units, final long stride, final long workset) throws Exception {
		send(workset > 0 ? "SIM " + units + " " + stride + " " + workset : "SIM " + units + " " + stride);
		final String reply = await("TIME", this.cmdTimeoutMs);
		return Long.parseLong(reply.substring("TIME".length()).trim());
	}

	/**
	 * QPoints checkpoint restore (D69): the driver validates the directory and
	 * runs the FS restore boot probe; answer {@code RESTORED ...} or
	 * {@code ERR ...} (generous timeout: FS boot).
	 */
	public void restore(final String checkpointDir) throws Exception {
		send("RESTORE " + checkpointDir);
		await("RESTORED", Math.max(this.cmdTimeoutMs, 900_000L));
	}

	/** Last I/O lines for crash diagnosis (D48 pattern). */
	/** E26: does the driver know STATS? null = not asked yet. */
	private Boolean statsSupported;

	/**
	 * E26: gem5 statistics of the last batch ({@code STATS name=value ...}).
	 * A driver without STATS (older base image) yields an empty table.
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
			// matches the driver output in sims/gem5/base (German, kept unchanged)
			if (this.process.isAlive() && String.valueOf(e.getMessage()).contains("unbekanntes Kommando")) {
				this.statsSupported = false;
				return out;
			}
			throw e;
		}
		this.statsSupported = true;
		for (final String token : reply.substring("STATS".length()).trim().split("\\s+")) {
			final int eq = token.lastIndexOf('=');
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
