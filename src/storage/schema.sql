-- ConnectionDoctor schema, version 1.
--
-- Settled here (Phase 1) on purpose: every later phase writes into this shape, so a column added
-- later is a migration rather than a rewrite. Two rules encoded in the DDL:
--
--   * `admin_audit` has no UPDATE/DELETE path anywhere in the codebase, and the table is created
--     WITHOUT ROWID-free append semantics so a trigger can refuse mutation (see v_admin_audit_*).
--   * Modes that were never switched on leave no rows. Their absence is what renders as
--     `not measured`; a zero row would read as "measured clean".

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schema_version (
    version     INTEGER NOT NULL,
    applied_at  REAL    NOT NULL,
    note        TEXT
);

-- ---------------------------------------------------------------------------------------
-- Device registry (plan §4.10). Tokens are stored only as SHA-256; the plaintext exists once,
-- in one no-store response. `scope` is required: without it neither the two-authority rule nor
-- the last-admin guard can be implemented.
-- ---------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS clients (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    label          TEXT    NOT NULL UNIQUE,
    scope          TEXT    NOT NULL CHECK (scope IN ('request', 'admin')),
    token_sha256   TEXT    NOT NULL UNIQUE,
    status         TEXT    NOT NULL DEFAULT 'active'
                           CHECK (status IN ('active', 'revoked')),
    created_at     REAL    NOT NULL,
    created_by     TEXT    NOT NULL DEFAULT 'bootstrap',
    revoked_at     REAL,
    last_seen_at   REAL,
    last_seen_ip   TEXT,
    allowed_modes  TEXT,              -- JSON array; NULL = all modes the grants allow
    byte_budget    INTEGER,           -- per-session ceiling for this device
    notes          TEXT
);
CREATE INDEX IF NOT EXISTS idx_clients_status ON clients(status, scope);

-- ---------------------------------------------------------------------------------------
-- Append-only audit. Write-ahead: the row is committed before the mutation response is sent,
-- so a crash cannot lose the record of an action that happened.
-- ---------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS admin_audit (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         REAL    NOT NULL,
    ts_iso     TEXT    NOT NULL,
    actor      TEXT    NOT NULL,      -- client label, or 'bootstrap'
    actor_kind TEXT    NOT NULL CHECK (actor_kind IN ('admin', 'device', 'bootstrap', 'system')),
    action     TEXT    NOT NULL,
    target     TEXT,
    detail     TEXT,                  -- JSON, already redacted
    src_ip     TEXT,
    user_agent TEXT,
    outcome    TEXT    NOT NULL DEFAULT 'ok' CHECK (outcome IN ('ok', 'denied', 'failed'))
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON admin_audit(ts DESC);
CREATE INDEX IF NOT EXISTS idx_audit_actor ON admin_audit(actor, ts DESC);

CREATE TRIGGER IF NOT EXISTS trg_audit_no_update
BEFORE UPDATE ON admin_audit
BEGIN
    SELECT RAISE(ABORT, 'admin_audit is append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_audit_no_delete
BEFORE DELETE ON admin_audit
BEGIN
    SELECT RAISE(ABORT, 'admin_audit is append-only');
END;

-- ---------------------------------------------------------------------------------------
-- Sessions and their streams.
-- `session_id` is a random 63-bit value: SQLite INTEGER is signed 64-bit, and a negative id in a
-- URL is a trap that costs nothing to avoid.
-- ---------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS sessions (
    session_id     INTEGER PRIMARY KEY,
    client_id      INTEGER REFERENCES clients(id) ON DELETE SET NULL,
    device_label   TEXT    NOT NULL,
    created_at     REAL    NOT NULL,
    created_at_iso TEXT    NOT NULL,
    closed_at      REAL,
    state          TEXT    NOT NULL DEFAULT 'active'
                           CHECK (state IN ('pending', 'active', 'stopped', 'expired', 'denied')),
    modes          TEXT    NOT NULL,   -- JSON array of mode names, as granted
    duration_s     INTEGER NOT NULL,
    byte_budget    INTEGER NOT NULL,
    bytes_estimate INTEGER,
    remote_addr    TEXT,               -- HTTPS source address (informational)
    client_version TEXT,
    grant_id       TEXT,
    notes          TEXT
);
CREATE INDEX IF NOT EXISTS idx_sessions_created ON sessions(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_sessions_device ON sessions(device_label, created_at DESC);

CREATE TABLE IF NOT EXISTS streams (
    session_id   INTEGER NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    stream_id    INTEGER NOT NULL,
    mode_name    TEXT    NOT NULL,
    rate_hz      REAL    NOT NULL,
    payload_len  INTEGER NOT NULL,
    echo_policy  TEXT    NOT NULL DEFAULT 'all'
                         CHECK (echo_policy IN ('all', 'none') OR echo_policy LIKE 'every:%'),
    families     TEXT    NOT NULL,     -- JSON array: ["v4","v6"]
    params       TEXT,                 -- JSON: mode-specific (bitrate, frame model, ladder)
    is_spare     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (session_id, stream_id)
);

-- Pinned source tuples (plan §4.2). A change here is `source_change`, refused for downlink.
CREATE TABLE IF NOT EXISTS registrations (
    session_id   INTEGER NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    stream_id    INTEGER NOT NULL,
    family       TEXT    NOT NULL CHECK (family IN ('v4', 'v6')),
    src_ip       TEXT    NOT NULL,
    src_port     INTEGER NOT NULL,
    pinned_at    REAL    NOT NULL,
    first_seq    INTEGER,
    source_change INTEGER NOT NULL DEFAULT 0,
    last_change_at REAL,
    PRIMARY KEY (session_id, stream_id, family)
);

CREATE TABLE IF NOT EXISTS session_keys (
    session_id  INTEGER PRIMARY KEY REFERENCES sessions(session_id) ON DELETE CASCADE,
    salt        BLOB    NOT NULL,
    hkdf_info   TEXT    NOT NULL,
    created_at  REAL    NOT NULL
);

-- ---------------------------------------------------------------------------------------
-- 1 Hz aggregates (plan §4.4). One row per stream x direction x family x second.
-- Absolute one-way delay is deliberately absent: `owd_rel_ms` is a change versus baseline.
-- ---------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS buckets_1s (
    session_id       INTEGER NOT NULL,
    stream_id        INTEGER NOT NULL,
    direction        TEXT    NOT NULL CHECK (direction IN ('up', 'down')),
    family           TEXT    NOT NULL CHECK (family IN ('v4', 'v6')),
    bucket_ts        INTEGER NOT NULL,
    rx               INTEGER NOT NULL DEFAULT 0,
    expected         INTEGER NOT NULL DEFAULT 0,
    lost             INTEGER NOT NULL DEFAULT 0,
    lost_verified    INTEGER NOT NULL DEFAULT 0,
    lost_unattributable INTEGER NOT NULL DEFAULT 0,
    duplicates       INTEGER NOT NULL DEFAULT 0,
    reordered        INTEGER NOT NULL DEFAULT 0,
    rxq_dropped      INTEGER NOT NULL DEFAULT 0,
    ring_dropped     INTEGER NOT NULL DEFAULT 0,
    loss_pct         REAL,
    max_gap_ms       REAL,
    gap_count        INTEGER NOT NULL DEFAULT 0,
    jitter_ms        REAL,
    jitter_p50_ms    REAL,
    jitter_p95_ms    REAL,
    jitter_p99_ms    REAL,
    owd_rel_ms       REAL,
    ts_bound_ns      INTEGER,
    clock_unstable   INTEGER NOT NULL DEFAULT 0,
    ts_uncertain     INTEGER NOT NULL DEFAULT 0,
    source_change    INTEGER NOT NULL DEFAULT 0,
    client_send_gap_max_ms REAL,
    ledger_coverage_pct    REAL,
    direction_basis  TEXT    NOT NULL DEFAULT 'per_packet',
    echo_throttled   INTEGER NOT NULL DEFAULT 0,
    echo_sent        INTEGER NOT NULL DEFAULT 0,
    echo_suppressed  INTEGER NOT NULL DEFAULT 0,
    echo_tx_dropped  INTEGER NOT NULL DEFAULT 0,
    echo_rtt_p50_ms  REAL,
    echo_rtt_p95_ms  REAL,
    echo_rtt_max_ms  REAL,
    server_hold_p50_us INTEGER,
    server_hold_p95_us INTEGER,
    server_hold_max_us INTEGER,
    server_hold_high INTEGER NOT NULL DEFAULT 0,
    lost_uplink      INTEGER,
    lost_downlink    INTEGER,
    lost_both        INTEGER,
    echo_coverage_pct REAL,
    frame_damage_pct REAL,
    late_loss_pct    REAL,
    reorder_density  REAL,
    reorder_unobserved INTEGER NOT NULL DEFAULT 0,
    mode_measured    INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (session_id, stream_id, direction, family, bucket_ts)
);
CREATE INDEX IF NOT EXISTS idx_buckets_ts ON buckets_1s(bucket_ts);

-- Socket-level instrument state, one row per family per second. Kept out of `buckets_1s` on
-- purpose: SO_RXQ_OVFL is a property of the socket, and attributing one delta to every stream of a
-- session would invent drops that never happened. `rxq_available = 0` means "unknown", not "zero".
CREATE TABLE IF NOT EXISTS instrument_samples (
    family          TEXT    NOT NULL CHECK (family IN ('v4', 'v6')),
    bucket_ts       INTEGER NOT NULL,
    rxq_dropped     INTEGER NOT NULL DEFAULT 0,
    ring_dropped    INTEGER NOT NULL DEFAULT 0,
    observations    INTEGER NOT NULL DEFAULT 0,
    rx_clock_source TEXT    NOT NULL DEFAULT 'unknown',
    rxq_available   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (family, bucket_ts)
);

-- ---------------------------------------------------------------------------------------
-- Gap events and their attribution (plan §3). The three axes are stored separately because a
-- single first-match chain cannot describe a total stall.
-- ---------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS gap_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id    INTEGER NOT NULL,
    stream_id     INTEGER NOT NULL,
    direction     TEXT    NOT NULL CHECK (direction IN ('up', 'down', 'both')),
    family        TEXT    NOT NULL CHECK (family IN ('v4', 'v6', 'both')),
    mode_name     TEXT    NOT NULL,
    start_ts      REAL    NOT NULL,
    end_ts        REAL,
    duration_ms   REAL,
    axis_a        TEXT    NOT NULL,
    axis_b        TEXT,
    path_mode     TEXT,
    scope         TEXT,
    confidence    TEXT    NOT NULL DEFAULT 'provisional'
                          CHECK (confidence IN ('provisional', 'reconciled',
                                                'insufficient', 'instrument-uncertain')),
    closed_by_late_packet INTEGER NOT NULL DEFAULT 0,
    resume_ms     REAL,
    evidence      TEXT,               -- JSON: the lines that produced the verdict
    created_at    REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_gaps_session ON gap_events(session_id, start_ts DESC);

-- ---------------------------------------------------------------------------------------
-- Client-uploaded ground truth. Coverage/closure records, not tick-by-tick truth: the ledger
-- proves *the client attempted to send*, which is what separates path loss from a send stall.
-- ---------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS send_ledger (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id     INTEGER NOT NULL,
    stream_id      INTEGER NOT NULL,
    family         TEXT    NOT NULL,
    segment_start_ts REAL  NOT NULL,
    segment_end_ts REAL,
    first_seq      INTEGER,
    last_seq       INTEGER,
    packets        INTEGER,
    closed         INTEGER NOT NULL DEFAULT 0,
    coverage_pct   REAL,
    machine_sleep  INTEGER NOT NULL DEFAULT 0,
    sender_heartbeat_gap_ms REAL,
    uploaded_at    REAL    NOT NULL,
    payload        TEXT                -- JSON entries (seq, perf_counter_ns), optional
);
CREATE INDEX IF NOT EXISTS idx_ledger_session ON send_ledger(session_id, stream_id, segment_end_ts DESC);

-- ---------------------------------------------------------------------------------------
-- Control-plane samples (T5) and Wi-Fi telemetry. Wi-Fi is client-side and joined at render
-- time; it never becomes a server-side UDP bucket field.
-- ---------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS control_samples (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL,
    ts         REAL    NOT NULL,
    kind       TEXT    NOT NULL,       -- https | gateway_tcp | icmp | dns | ws
    target     TEXT,
    family     TEXT,
    ok         INTEGER NOT NULL,
    rtt_ms     REAL,
    detail     TEXT
);
CREATE INDEX IF NOT EXISTS idx_control_session ON control_samples(session_id, ts);

CREATE TABLE IF NOT EXISTS wifi_samples (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL,
    ts         REAL    NOT NULL,
    bssid      TEXT,
    ssid       TEXT,
    rssi_dbm   INTEGER,
    channel    INTEGER,
    roam       INTEGER NOT NULL DEFAULT 0,
    source     TEXT                    -- platform capability that produced the sample
);
CREATE INDEX IF NOT EXISTS idx_wifi_session ON wifi_samples(session_id, ts);

CREATE TABLE IF NOT EXISTS notes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL,
    ts         REAL    NOT NULL,
    author     TEXT,
    text       TEXT    NOT NULL,
    kind       TEXT    NOT NULL DEFAULT 'marker'   -- marker | call_start | call_end | symptom
);
CREATE INDEX IF NOT EXISTS idx_notes_session ON notes(session_id, ts);

-- ---------------------------------------------------------------------------------------
-- Retention bookkeeping: raw capture files and what the pruner may delete.
-- ---------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS raw_files (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER,
    path       TEXT    NOT NULL,
    bytes      INTEGER NOT NULL,
    created_at REAL    NOT NULL,
    deleted_at REAL
);
