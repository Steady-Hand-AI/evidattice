-- Canonical behavior profile (FRBH), version 7. Apply to a new database.
-- The caller controls journal mode and can initialize local WAL before applying.
PRAGMA foreign_keys = ON;
BEGIN;

CREATE TABLE runs (
  run_id TEXT PRIMARY KEY NOT NULL,
  project_id TEXT NOT NULL,
  suite_id TEXT NOT NULL,
  build_id TEXT NOT NULL,
  started_at TEXT NOT NULL,
  ended_at TEXT,
  close_state TEXT NOT NULL DEFAULT 'open' CHECK (close_state IN ('open','clean','incomplete')),
  environment_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(environment_json)),
  policy_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(policy_json)),
  UNIQUE (run_id, project_id, suite_id, build_id)
);

CREATE TABLE scenario_executions (
  run_id TEXT NOT NULL REFERENCES runs(run_id),
  execution_id TEXT NOT NULL,
  scenario_id TEXT NOT NULL,
  scenario_version TEXT NOT NULL,
  started_at TEXT NOT NULL,
  ended_at TEXT,
  native_outcome TEXT,
  conditions_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(conditions_json)),
  PRIMARY KEY (run_id, execution_id)
);

CREATE TABLE artifacts (
  run_id TEXT NOT NULL,
  execution_id TEXT NOT NULL,
  artifact_id TEXT NOT NULL,
  media_type TEXT NOT NULL,
  representation TEXT NOT NULL,
  policy_id TEXT NOT NULL,
  body_text TEXT,
  stored_sha256 TEXT,
  stored_bytes INTEGER NOT NULL DEFAULT 0
    CHECK (typeof(stored_bytes) = 'integer' AND stored_bytes >= 0),
  observed_bytes INTEGER
    CHECK (observed_bytes IS NULL OR (typeof(observed_bytes) = 'integer' AND observed_bytes >= 0)),
  redacted INTEGER NOT NULL DEFAULT 0 CHECK (redacted IN (0,1)),
  truncated INTEGER NOT NULL DEFAULT 0 CHECK (truncated IN (0,1)),
  omitted_reason TEXT,
  PRIMARY KEY (run_id, execution_id, artifact_id),
  FOREIGN KEY (run_id, execution_id) REFERENCES scenario_executions(run_id, execution_id),
  CHECK ((body_text IS NULL AND stored_sha256 IS NULL AND stored_bytes = 0 AND omitted_reason IS NOT NULL)
      OR (body_text IS NOT NULL AND stored_sha256 IS NOT NULL AND omitted_reason IS NULL))
);

CREATE TABLE events (
  run_id TEXT NOT NULL,
  execution_id TEXT NOT NULL,
  event_id TEXT NOT NULL,
  family TEXT NOT NULL CHECK (family IN ('lifecycle','check','measurement','http','db','messaging',
                                        'state','business','function')),
  kind TEXT NOT NULL,
  event_version INTEGER NOT NULL DEFAULT 1 CHECK (typeof(event_version) = 'integer' AND event_version > 0),
  source_id TEXT NOT NULL,
  source_event_id TEXT NOT NULL,
  component TEXT NOT NULL,
  provenance TEXT NOT NULL CHECK (provenance IN ('observed','declared','imported')),
  witness_class TEXT NOT NULL CHECK (witness_class IN
    ('boundary_adapter','test_reported','app_reported','external_import','declared')),
  observed_at TEXT NOT NULL,
  timestamp_source TEXT NOT NULL,
  timestamp_uncertainty_ns INTEGER CHECK (timestamp_uncertainty_ns IS NULL OR
    (typeof(timestamp_uncertainty_ns) = 'integer' AND timestamp_uncertainty_ns >= 0)),
  monotonic_ns INTEGER CHECK (monotonic_ns IS NULL OR typeof(monotonic_ns) = 'integer'),
  payload_ref TEXT,
  details_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(details_json)),
  PRIMARY KEY (run_id, execution_id, event_id),
  UNIQUE (run_id, execution_id, source_id, source_event_id),
  UNIQUE (run_id, execution_id, event_id, source_id),
  FOREIGN KEY (run_id, execution_id) REFERENCES scenario_executions(run_id, execution_id),
  FOREIGN KEY (run_id, execution_id, payload_ref) REFERENCES artifacts(run_id, execution_id, artifact_id)
);

CREATE TABLE coverage (
  run_id TEXT NOT NULL,
  execution_id TEXT NOT NULL,
  coverage_id TEXT NOT NULL,
  family TEXT NOT NULL,
  source_id TEXT NOT NULL,
  population_json TEXT NOT NULL CHECK (json_valid(population_json)),
  predicate_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(predicate_json)),
  window_start TEXT,
  window_end TEXT,
  terminal_barrier TEXT,
  expected_inputs_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(expected_inputs_json)),
  available_inputs_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(available_inputs_json)),
  completion_event_id TEXT,
  status TEXT NOT NULL DEFAULT 'unknown' CHECK (status IN ('unknown','complete','partial')),
  loss_count INTEGER NOT NULL DEFAULT 0 CHECK (typeof(loss_count) = 'integer' AND loss_count >= 0),
  sampling_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(sampling_json)),
  retention_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(retention_json)),
  reason TEXT,
  PRIMARY KEY (run_id, execution_id, coverage_id),
  FOREIGN KEY (run_id, execution_id) REFERENCES scenario_executions(run_id, execution_id),
  FOREIGN KEY (run_id, execution_id, completion_event_id) REFERENCES events(run_id, execution_id, event_id),
  CHECK (status <> 'complete' OR completion_event_id IS NOT NULL)
);

CREATE TABLE operations (
  run_id TEXT NOT NULL,
  execution_id TEXT NOT NULL,
  operation_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  start_event_id TEXT NOT NULL,
  end_event_id TEXT,
  started_at TEXT NOT NULL,
  ended_at TEXT,
  elapsed_ns INTEGER CHECK (elapsed_ns IS NULL OR (typeof(elapsed_ns) = 'integer' AND elapsed_ns >= 0)),
  status TEXT NOT NULL DEFAULT 'running'
    CHECK (status IN ('running','returned','exception','timeout','incomplete')),
  native_outcome TEXT,
  exception_type TEXT,
  PRIMARY KEY (run_id, execution_id, operation_id),
  FOREIGN KEY (run_id, execution_id, start_event_id) REFERENCES events(run_id, execution_id, event_id),
  FOREIGN KEY (run_id, execution_id, end_event_id) REFERENCES events(run_id, execution_id, event_id),
  CHECK ((status IN ('running','incomplete') AND end_event_id IS NULL AND ended_at IS NULL AND elapsed_ns IS NULL)
      OR (status NOT IN ('running','incomplete') AND end_event_id IS NOT NULL AND ended_at IS NOT NULL)),
  CHECK (end_event_id IS NULL OR end_event_id <> start_event_id)
);

CREATE TABLE metric_definitions (
  definition_id TEXT PRIMARY KEY NOT NULL,
  namespace TEXT NOT NULL,
  metric_key TEXT NOT NULL,
  metric_version INTEGER NOT NULL CHECK (typeof(metric_version) = 'integer' AND metric_version > 0),
  value_type TEXT NOT NULL CHECK (value_type IN ('int','bool','real','text','decimal','null')),
  scale TEXT NOT NULL CHECK (scale IN ('nominal','ordinal','interval','ratio','count')),
  unit TEXT NOT NULL,
  grain TEXT NOT NULL,
  cardinality TEXT NOT NULL,
  aggregation_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(aggregation_json)),
  population_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(population_json)),
  source_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(source_json)),
  witness_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(witness_json)),
  retention_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(retention_json)),
  definition_hash TEXT NOT NULL,
  is_duration INTEGER NOT NULL DEFAULT 0 CHECK (is_duration IN (0,1)),
  UNIQUE (namespace, metric_key, metric_version),
  UNIQUE (definition_id, value_type, grain, is_duration),
  CHECK (is_duration = 0 OR (scale IN ('interval','ratio') AND value_type IN ('int','real','decimal')))
);

-- Value columns deliberately have no affinity. Their CHECKs constrain the
-- SQLite storage classes without first coercing a caller's storage class.
-- Python admission owns input-level typing, decimal bounds and canonicalization.
CREATE TABLE measurements (
  run_id TEXT NOT NULL,
  execution_id TEXT NOT NULL,
  measurement_id TEXT NOT NULL,
  definition_id TEXT NOT NULL,
  subject_id TEXT NOT NULL,
  grain TEXT NOT NULL,
  witness_event_id TEXT NOT NULL,
  source_id TEXT NOT NULL,
  origin TEXT NOT NULL CHECK (origin IN ('observed','declared','imported')),
  value_type TEXT NOT NULL CHECK (value_type IN ('int','bool','real','text','decimal','null')),
  status TEXT NOT NULL CHECK (status IN ('present','missing','redacted','truncated','invalid',
                                        'not_collected','not_applicable','censored')),
  value_int,
  value_real,
  value_text,
  is_duration INTEGER NOT NULL DEFAULT 0 CHECK (is_duration IN (0,1)),
  censor_lower_int,
  censor_lower_real,
  censor_lower_text,
  censor_inclusive CHECK (censor_inclusive IS NULL OR
    (typeof(censor_inclusive) = 'integer' AND censor_inclusive IN (0,1))),
  censor_event_id TEXT,
  censor_source_id TEXT,
  reason TEXT,
  PRIMARY KEY (run_id, execution_id, measurement_id),
  FOREIGN KEY (definition_id, value_type, grain, is_duration)
    REFERENCES metric_definitions(definition_id, value_type, grain, is_duration),
  FOREIGN KEY (run_id, execution_id, witness_event_id, source_id)
    REFERENCES events(run_id, execution_id, event_id, source_id),
  FOREIGN KEY (run_id, execution_id, censor_event_id, censor_source_id)
    REFERENCES events(run_id, execution_id, event_id, source_id),
  CHECK (
      (status <> 'present' AND value_int IS NULL AND value_real IS NULL AND value_text IS NULL)
      OR (status = 'present' AND (
        (value_type = 'null' AND value_int IS NULL AND value_real IS NULL AND value_text IS NULL)
        OR (value_type IN ('int','bool') AND typeof(value_int) = 'integer'
            AND (value_type = 'int' OR value_int IN (0,1)) AND value_real IS NULL AND value_text IS NULL)
        OR (value_type = 'real' AND typeof(value_real) = 'real'
            AND value_real BETWEEN -1.7976931348623157e308 AND 1.7976931348623157e308
            AND value_int IS NULL AND value_text IS NULL)
        OR (value_type IN ('text','decimal') AND typeof(value_text) = 'text'
            AND value_int IS NULL AND value_real IS NULL
            AND (value_type = 'text' OR CASE WHEN json_valid(value_text) THEN
                   json_type(value_text) IN ('integer','real')
                   AND substr(value_text,1,1) GLOB '[-0-9]' AND substr(value_text,-1,1) GLOB '[0-9]'
                 ELSE 0 END))
      ))
  ),
  CHECK (
      (status <> 'censored' AND censor_lower_int IS NULL AND censor_lower_real IS NULL
          AND censor_lower_text IS NULL AND censor_inclusive IS NULL
          AND censor_event_id IS NULL AND censor_source_id IS NULL)
      OR (status = 'censored' AND is_duration = 1
          AND censor_inclusive IS NOT NULL AND censor_event_id IS NOT NULL
          AND censor_source_id IS NOT NULL AND reason IS NOT NULL
          AND ((value_type = 'int' AND typeof(censor_lower_int) = 'integer' AND censor_lower_int >= 0
                  AND censor_lower_real IS NULL AND censor_lower_text IS NULL)
            OR (value_type = 'real' AND typeof(censor_lower_real) = 'real'
                  AND censor_lower_real BETWEEN 0 AND 1.7976931348623157e308
                  AND censor_lower_int IS NULL AND censor_lower_text IS NULL)
            OR (value_type = 'decimal' AND typeof(censor_lower_text) = 'text'
                  AND censor_lower_int IS NULL AND censor_lower_real IS NULL
                  AND CASE WHEN json_valid(censor_lower_text) THEN
                        json_type(censor_lower_text) IN ('integer','real')
                        AND substr(censor_lower_text,1,1) GLOB '[0-9]'
                        AND substr(censor_lower_text,-1,1) GLOB '[0-9]'
                      ELSE 0 END)))
  )
);

CREATE TABLE checks (
  run_id TEXT NOT NULL,
  execution_id TEXT NOT NULL,
  check_id TEXT NOT NULL,
  event_id TEXT NOT NULL,
  assertion_id TEXT NOT NULL,
  outcome TEXT NOT NULL CHECK (outcome IN ('pass','fail','unknown','not_applicable','skip')),
  actual_ref TEXT,
  expected_ref TEXT,
  reason TEXT,
  PRIMARY KEY (run_id, execution_id, check_id),
  FOREIGN KEY (run_id, execution_id, event_id) REFERENCES events(run_id, execution_id, event_id),
  FOREIGN KEY (run_id, execution_id, actual_ref) REFERENCES artifacts(run_id, execution_id, artifact_id),
  FOREIGN KEY (run_id, execution_id, expected_ref) REFERENCES artifacts(run_id, execution_id, artifact_id)
);

CREATE TABLE objects (
  run_id TEXT NOT NULL REFERENCES runs(run_id),
  object_id TEXT NOT NULL,
  object_type TEXT NOT NULL,
  PRIMARY KEY (run_id, object_id),
  UNIQUE (run_id, object_id, object_type)
);

CREATE TABLE correlation_keys (
  run_id TEXT NOT NULL,
  execution_id TEXT NOT NULL,
  correlation_id TEXT NOT NULL,
  project_id TEXT NOT NULL,
  suite_id TEXT NOT NULL,
  build_id TEXT NOT NULL,
  scope_kind TEXT NOT NULL CHECK (scope_kind IN ('execution','suite_run','registered')),
  scope_id TEXT NOT NULL,
  object_type TEXT NOT NULL,
  namespace TEXT NOT NULL,
  correlation_key TEXT NOT NULL,
  mapping_version INTEGER NOT NULL CHECK (typeof(mapping_version) = 'integer' AND mapping_version > 0),
  object_id TEXT,
  witness_event_id TEXT NOT NULL,
  mapping_json TEXT NOT NULL CHECK (json_valid(mapping_json)),
  PRIMARY KEY (run_id, execution_id, correlation_id),
  FOREIGN KEY (run_id, project_id, suite_id, build_id) REFERENCES runs(run_id, project_id, suite_id, build_id),
  FOREIGN KEY (run_id, execution_id, witness_event_id) REFERENCES events(run_id, execution_id, event_id),
  FOREIGN KEY (run_id, object_id, object_type) REFERENCES objects(run_id, object_id, object_type),
  CHECK (scope_kind <> 'execution' OR scope_id = execution_id),
  CHECK (scope_kind <> 'suite_run' OR scope_id = run_id)
);

CREATE TABLE object_states (
  run_id TEXT NOT NULL,
  execution_id TEXT NOT NULL,
  state_id TEXT NOT NULL,
  object_id TEXT NOT NULL,
  event_id TEXT NOT NULL,
  phase TEXT NOT NULL CHECK (phase IN ('before','after')),
  projection TEXT NOT NULL,
  state_ref TEXT,
  PRIMARY KEY (run_id, execution_id, state_id),
  FOREIGN KEY (run_id, object_id) REFERENCES objects(run_id, object_id),
  FOREIGN KEY (run_id, execution_id, event_id) REFERENCES events(run_id, execution_id, event_id),
  FOREIGN KEY (run_id, execution_id, state_ref) REFERENCES artifacts(run_id, execution_id, artifact_id)
);

CREATE TABLE event_objects (
  run_id TEXT NOT NULL,
  execution_id TEXT NOT NULL,
  event_id TEXT NOT NULL,
  object_id TEXT NOT NULL,
  qualifier TEXT NOT NULL,
  PRIMARY KEY (run_id, execution_id, event_id, object_id, qualifier),
  FOREIGN KEY (run_id, execution_id, event_id) REFERENCES events(run_id, execution_id, event_id),
  FOREIGN KEY (run_id, object_id) REFERENCES objects(run_id, object_id)
);

CREATE TABLE object_relations (
  run_id TEXT NOT NULL,
  execution_id TEXT NOT NULL,
  relation_id TEXT NOT NULL,
  source_object_id TEXT NOT NULL,
  target_object_id TEXT NOT NULL,
  witness_event_id TEXT NOT NULL,
  relation TEXT NOT NULL,
  qualifier TEXT NOT NULL,
  PRIMARY KEY (run_id, execution_id, relation_id),
  FOREIGN KEY (run_id, source_object_id) REFERENCES objects(run_id, object_id),
  FOREIGN KEY (run_id, target_object_id) REFERENCES objects(run_id, object_id),
  FOREIGN KEY (run_id, execution_id, witness_event_id) REFERENCES events(run_id, execution_id, event_id)
);

-- Only explicit qualified edges with a witness are stored. Event times are not causal order.
CREATE TABLE event_edges (
  run_id TEXT NOT NULL,
  execution_id TEXT NOT NULL,
  edge_id TEXT NOT NULL,
  source_event_id TEXT NOT NULL,
  target_event_id TEXT NOT NULL,
  witness_event_id TEXT NOT NULL,
  relation TEXT NOT NULL CHECK (relation IN ('parent','retry','message','causal')),
  qualifier TEXT NOT NULL,
  PRIMARY KEY (run_id, execution_id, edge_id),
  FOREIGN KEY (run_id, execution_id, source_event_id) REFERENCES events(run_id, execution_id, event_id),
  FOREIGN KEY (run_id, execution_id, target_event_id) REFERENCES events(run_id, execution_id, event_id),
  FOREIGN KEY (run_id, execution_id, witness_event_id) REFERENCES events(run_id, execution_id, event_id),
  CHECK (source_event_id <> target_event_id)
);

PRAGMA application_id = 0x46524248;
PRAGMA user_version = 7;
COMMIT;
