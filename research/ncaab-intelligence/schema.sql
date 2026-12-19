PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schema_migrations (
  version INTEGER PRIMARY KEY,
  applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS source_artifacts (
  artifact_id TEXT PRIMARY KEY,
  source_id TEXT NOT NULL,
  publisher TEXT NOT NULL,
  source_uri TEXT NOT NULL,
  source_asset_id TEXT,
  source_asset_name TEXT,
  source_published_at TEXT,
  source_updated_at TEXT,
  collected_at TEXT NOT NULL,
  information_available_at TEXT,
  availability_basis TEXT NOT NULL,
  license_code TEXT NOT NULL,
  media_type TEXT NOT NULL,
  source_sha256 TEXT NOT NULL,
  bytes_raw INTEGER NOT NULL,
  bytes_stored INTEGER NOT NULL,
  local_path TEXT,
  raw_content BLOB,
  metadata_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS source_artifact_observations (
  observation_id TEXT PRIMARY KEY,
  artifact_id TEXT NOT NULL REFERENCES source_artifacts(artifact_id),
  collected_at TEXT NOT NULL,
  information_available_at TEXT NOT NULL,
  availability_basis TEXT NOT NULL,
  source_published_at TEXT,
  source_updated_at TEXT,
  http_etag TEXT,
  http_last_modified TEXT,
  http_status INTEGER,
  response_bytes INTEGER NOT NULL,
  metadata_json TEXT NOT NULL,
  UNIQUE(artifact_id, collected_at)
);

INSERT OR IGNORE INTO source_artifact_observations (
  observation_id, artifact_id, collected_at, information_available_at, availability_basis,
  source_published_at, source_updated_at, response_bytes, metadata_json
)
SELECT 'initial:' || artifact_id, artifact_id, collected_at, COALESCE(information_available_at, collected_at),
       availability_basis, source_published_at, source_updated_at, bytes_raw, metadata_json
FROM source_artifacts;

CREATE TABLE IF NOT EXISTS teams (
  team_id TEXT PRIMARY KEY,
  provider TEXT NOT NULL,
  provider_team_id TEXT NOT NULL,
  current_name TEXT,
  abbreviation TEXT,
  first_seen_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  source_artifact_id TEXT REFERENCES source_artifacts(artifact_id)
);

CREATE TABLE IF NOT EXISTS team_aliases (
  alias_id TEXT PRIMARY KEY,
  team_id TEXT NOT NULL REFERENCES teams(team_id),
  source_id TEXT NOT NULL,
  raw_alias TEXT NOT NULL,
  normalized_alias TEXT NOT NULL,
  valid_from TEXT,
  valid_to TEXT,
  mapping_method TEXT NOT NULL,
  mapping_version TEXT NOT NULL,
  source_artifact_id TEXT REFERENCES source_artifacts(artifact_id)
);

CREATE TABLE IF NOT EXISTS games (
  game_id TEXT PRIMARY KEY,
  source_id TEXT NOT NULL,
  source_event_id TEXT NOT NULL,
  season INTEGER,
  scheduled_start_at TEXT NOT NULL,
  status TEXT,
  away_team_id TEXT REFERENCES teams(team_id),
  home_team_id TEXT REFERENCES teams(team_id),
  away_name_raw TEXT NOT NULL,
  home_name_raw TEXT NOT NULL,
  venue TEXT,
  neutral_site INTEGER,
  source_artifact_id TEXT NOT NULL REFERENCES source_artifacts(artifact_id),
  observed_at TEXT NOT NULL,
  UNIQUE(source_id, source_event_id, observed_at)
);

CREATE TABLE IF NOT EXISTS game_source_ids (
  source_id TEXT NOT NULL,
  source_event_id TEXT NOT NULL,
  game_id TEXT NOT NULL REFERENCES games(game_id),
  observed_at TEXT NOT NULL,
  source_artifact_id TEXT NOT NULL REFERENCES source_artifacts(artifact_id),
  mapping_method TEXT NOT NULL,
  PRIMARY KEY(source_id, source_event_id, observed_at)
);

CREATE TABLE IF NOT EXISTS team_game_stats (
  team_game_row_id TEXT PRIMARY KEY,
  source_id TEXT NOT NULL,
  source_event_id TEXT NOT NULL,
  game_id TEXT NOT NULL,
  team_id TEXT NOT NULL REFERENCES teams(team_id),
  opponent_team_id TEXT,
  season INTEGER NOT NULL,
  season_type INTEGER,
  game_date TEXT NOT NULL,
  team_home_away TEXT,
  team_score INTEGER,
  opponent_score INTEGER,
  stats_json TEXT NOT NULL,
  observed_at TEXT NOT NULL,
  information_available_at TEXT NOT NULL,
  availability_basis TEXT NOT NULL,
  revision_sha256 TEXT NOT NULL,
  source_artifact_id TEXT NOT NULL REFERENCES source_artifacts(artifact_id),
  UNIQUE(source_id, source_event_id, team_id, revision_sha256)
);

CREATE TABLE IF NOT EXISTS player_game_stats (
  player_game_row_id TEXT PRIMARY KEY,
  source_id TEXT NOT NULL,
  source_event_id TEXT NOT NULL,
  game_id TEXT NOT NULL,
  team_id TEXT NOT NULL REFERENCES teams(team_id),
  player_id TEXT NOT NULL,
  season INTEGER NOT NULL,
  season_type INTEGER,
  game_date TEXT NOT NULL,
  minutes REAL,
  points REAL,
  rebounds REAL,
  assists REAL,
  stats_json TEXT NOT NULL,
  observed_at TEXT NOT NULL,
  information_available_at TEXT NOT NULL,
  availability_basis TEXT NOT NULL,
  revision_sha256 TEXT NOT NULL,
  source_artifact_id TEXT NOT NULL REFERENCES source_artifacts(artifact_id),
  UNIQUE(source_id, source_event_id, player_id, team_id, revision_sha256)
);

CREATE TABLE IF NOT EXISTS shot_attempts (
  shot_attempt_id TEXT PRIMARY KEY,
  source_id TEXT NOT NULL,
  source_event_id TEXT NOT NULL,
  game_id TEXT NOT NULL,
  team_id TEXT NOT NULL REFERENCES teams(team_id),
  player_id TEXT,
  season INTEGER NOT NULL,
  period_number INTEGER,
  score_value INTEGER,
  scoring_play INTEGER,
  coordinate_x REAL,
  coordinate_y REAL,
  shot_zone TEXT,
  raw_row_json TEXT NOT NULL,
  observed_at TEXT NOT NULL,
  information_available_at TEXT NOT NULL,
  availability_basis TEXT NOT NULL,
  source_artifact_id TEXT NOT NULL REFERENCES source_artifacts(artifact_id),
  UNIQUE(source_id, source_event_id, team_id, player_id, period_number, coordinate_x, coordinate_y, score_value)
);

CREATE TABLE IF NOT EXISTS team_stat_snapshots (
  snapshot_id TEXT PRIMARY KEY,
  source_id TEXT NOT NULL,
  team_id TEXT NOT NULL REFERENCES teams(team_id),
  season INTEGER NOT NULL,
  frame TEXT NOT NULL,
  games_in_sample INTEGER,
  values_json TEXT NOT NULL,
  captured_at TEXT NOT NULL,
  information_available_at TEXT NOT NULL,
  availability_basis TEXT NOT NULL,
  calculation_version TEXT NOT NULL,
  source_artifact_id TEXT NOT NULL REFERENCES source_artifacts(artifact_id),
  UNIQUE(source_id, team_id, season, frame, captured_at)
);

CREATE TABLE IF NOT EXISTS player_stat_snapshots (
  snapshot_id TEXT PRIMARY KEY,
  source_id TEXT NOT NULL,
  player_id TEXT NOT NULL,
  team_id TEXT,
  season INTEGER NOT NULL,
  values_json TEXT NOT NULL,
  captured_at TEXT NOT NULL,
  information_available_at TEXT NOT NULL,
  availability_basis TEXT NOT NULL,
  calculation_version TEXT NOT NULL,
  source_artifact_id TEXT NOT NULL REFERENCES source_artifacts(artifact_id),
  UNIQUE(source_id, player_id, season, captured_at)
);

CREATE TABLE IF NOT EXISTS game_market_quotes (
  quote_id TEXT PRIMARY KEY,
  source_id TEXT NOT NULL,
  source_event_id TEXT NOT NULL,
  game_id TEXT REFERENCES games(game_id),
  bookmaker_key TEXT NOT NULL,
  bookmaker_name TEXT,
  market_type TEXT NOT NULL CHECK (market_type IN ('moneyline','spread','total','player_prop','other')),
  period TEXT NOT NULL,
  selection TEXT NOT NULL,
  selection_name_raw TEXT,
  line REAL,
  american_odds INTEGER,
  decimal_odds REAL,
  bet_limit REAL,
  currency TEXT,
  is_main_line INTEGER,
  is_alternate_line INTEGER,
  source_updated_at TEXT,
  observed_at TEXT NOT NULL,
  information_available_at TEXT NOT NULL,
  availability_basis TEXT NOT NULL,
  settlement_rules TEXT,
  source_outcome_id TEXT,
  source_artifact_id TEXT NOT NULL REFERENCES source_artifacts(artifact_id),
  raw_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS line_movement (
  movement_id TEXT PRIMARY KEY,
  quote_id TEXT NOT NULL REFERENCES game_market_quotes(quote_id),
  game_id TEXT NOT NULL REFERENCES games(game_id),
  market_type TEXT NOT NULL,
  selection TEXT NOT NULL,
  line REAL,
  american_odds INTEGER,
  bookmaker_key TEXT NOT NULL,
  source_updated_at TEXT,
  observed_at TEXT NOT NULL,
  source_artifact_id TEXT NOT NULL REFERENCES source_artifacts(artifact_id)
);

CREATE TABLE IF NOT EXISTS data_quality_checks (
  quality_check_id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  source_id TEXT NOT NULL,
  check_name TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('pass','warn','fail')),
  observed_value TEXT,
  expected_value TEXT,
  details TEXT,
  checked_at TEXT NOT NULL,
  source_artifact_id TEXT REFERENCES source_artifacts(artifact_id)
);

CREATE TABLE IF NOT EXISTS strategy_runs (
  strategy_run_id TEXT PRIMARY KEY,
  experiment_id TEXT NOT NULL,
  strategy_id TEXT NOT NULL,
  methodology_version TEXT NOT NULL,
  started_at TEXT NOT NULL,
  completed_at TEXT NOT NULL,
  input_cutoff_at TEXT NOT NULL,
  status TEXT NOT NULL,
  source_artifact_ids_json TEXT NOT NULL,
  method_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS evaluated_markets (
  evaluation_id TEXT PRIMARY KEY,
  strategy_run_id TEXT NOT NULL REFERENCES strategy_runs(strategy_run_id),
  experiment_id TEXT NOT NULL,
  strategy_id TEXT NOT NULL,
  methodology_version TEXT NOT NULL,
  game_id TEXT NOT NULL REFERENCES games(game_id),
  scheduled_start_at TEXT NOT NULL,
  decision_at TEXT NOT NULL,
  market_type TEXT NOT NULL CHECK (market_type IN ('spread','total')),
  selection TEXT NOT NULL,
  line REAL NOT NULL,
  offered_american_odds INTEGER,
  offered_decimal_odds REAL,
  bookmaker_key TEXT,
  quote_id TEXT REFERENCES game_market_quotes(quote_id),
  decision TEXT NOT NULL CHECK (decision IN ('BET','NO_BET')),
  stake_units REAL NOT NULL DEFAULT 0,
  projected_margin REAL,
  projected_total REAL,
  estimated_probability REAL,
  break_even_probability REAL,
  estimated_ev_units REAL,
  confidence_label TEXT,
  supporting_evidence_json TEXT NOT NULL,
  opposing_evidence_json TEXT NOT NULL,
  hypotheses_json TEXT NOT NULL,
  assumptions_json TEXT NOT NULL,
  missing_information_json TEXT NOT NULL,
  invalidation_conditions_json TEXT NOT NULL,
  source_artifact_ids_json TEXT NOT NULL,
  concise_rationale TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS simulated_bets (
  simulated_bet_id TEXT PRIMARY KEY,
  evaluation_id TEXT NOT NULL REFERENCES evaluated_markets(evaluation_id),
  created_at TEXT NOT NULL,
  stake_units_risked REAL NOT NULL CHECK (stake_units_risked = 1.0),
  status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','graded'))
);

CREATE TABLE IF NOT EXISTS simulated_bet_corrections (
  correction_id TEXT PRIMARY KEY,
  simulated_bet_id TEXT NOT NULL REFERENCES simulated_bets(simulated_bet_id),
  corrected_at TEXT NOT NULL,
  action TEXT NOT NULL CHECK (action IN ('void','superseded')),
  reason_code TEXT NOT NULL,
  reason TEXT NOT NULL,
  superseding_evaluation_id TEXT REFERENCES evaluated_markets(evaluation_id),
  UNIQUE(simulated_bet_id, reason_code)
);

CREATE TABLE IF NOT EXISTS closing_lines (
  closing_line_id TEXT PRIMARY KEY,
  simulated_bet_id TEXT NOT NULL REFERENCES simulated_bets(simulated_bet_id),
  bookmaker_key TEXT NOT NULL,
  market_type TEXT NOT NULL,
  selection TEXT NOT NULL,
  line REAL NOT NULL,
  american_odds INTEGER NOT NULL,
  observed_at TEXT NOT NULL,
  source_artifact_id TEXT NOT NULL REFERENCES source_artifacts(artifact_id)
);

CREATE TABLE IF NOT EXISTS game_results (
  result_revision_id TEXT PRIMARY KEY,
  game_id TEXT NOT NULL REFERENCES games(game_id),
  away_score INTEGER,
  home_score INTEGER,
  outcome TEXT NOT NULL CHECK (outcome IN ('final','postponed','cancelled','void')),
  source_final_at TEXT,
  observed_at TEXT NOT NULL,
  source_artifact_id TEXT NOT NULL REFERENCES source_artifacts(artifact_id)
);

CREATE TABLE IF NOT EXISTS grades (
  grade_id TEXT PRIMARY KEY,
  simulated_bet_id TEXT NOT NULL REFERENCES simulated_bets(simulated_bet_id),
  grading_version TEXT NOT NULL,
  graded_at TEXT NOT NULL,
  settlement TEXT NOT NULL CHECK (settlement IN ('win','loss','push','void')),
  units_risked REAL NOT NULL,
  net_units REAL NOT NULL,
  roi REAL NOT NULL,
  closing_line_value REAL,
  projected_error REAL,
  grade_notes TEXT NOT NULL,
  result_revision_id TEXT NOT NULL REFERENCES game_results(result_revision_id),
  UNIQUE(simulated_bet_id, grading_version)
);

CREATE TABLE IF NOT EXISTS strategy_agreements (
  agreement_id TEXT PRIMARY KEY,
  experiment_id TEXT NOT NULL,
  portfolio_id TEXT NOT NULL CHECK (portfolio_id IN ('quantitative','comparative','market','quantitative+comparative','quantitative+market','comparative+market','unanimous')),
  game_id TEXT NOT NULL REFERENCES games(game_id),
  market_type TEXT NOT NULL,
  selection TEXT NOT NULL,
  line REAL NOT NULL,
  decision_at TEXT NOT NULL,
  evaluation_ids_json TEXT NOT NULL,
  agreement_status TEXT NOT NULL CHECK (agreement_status IN ('agree','disagree','no_consensus','no_bet'))
);

CREATE TABLE IF NOT EXISTS research_hypotheses (
  hypothesis_record_id TEXT PRIMARY KEY,
  hypothesis_id TEXT NOT NULL,
  version TEXT NOT NULL,
  created_at TEXT NOT NULL,
  experiment_id TEXT NOT NULL,
  game_id TEXT REFERENCES games(game_id),
  category TEXT NOT NULL,
  statement TEXT NOT NULL,
  mechanism TEXT NOT NULL,
  supporting_evidence_json TEXT NOT NULL,
  counterevidence_json TEXT NOT NULL,
  assumptions_json TEXT NOT NULL,
  test_plan TEXT NOT NULL,
  status TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS source_artifacts_no_update BEFORE UPDATE ON source_artifacts BEGIN SELECT RAISE(ABORT, 'source_artifacts are append-only'); END;
CREATE TRIGGER IF NOT EXISTS source_artifacts_no_delete BEFORE DELETE ON source_artifacts BEGIN SELECT RAISE(ABORT, 'source_artifacts are append-only'); END;
CREATE TRIGGER IF NOT EXISTS source_artifact_observations_no_update BEFORE UPDATE ON source_artifact_observations BEGIN SELECT RAISE(ABORT, 'source_artifact_observations are append-only'); END;
CREATE TRIGGER IF NOT EXISTS source_artifact_observations_no_delete BEFORE DELETE ON source_artifact_observations BEGIN SELECT RAISE(ABORT, 'source_artifact_observations are append-only'); END;
CREATE TRIGGER IF NOT EXISTS teams_no_update BEFORE UPDATE ON teams BEGIN SELECT RAISE(ABORT, 'teams are append-only; add a sourced identity revision'); END;
CREATE TRIGGER IF NOT EXISTS teams_no_delete BEFORE DELETE ON teams BEGIN SELECT RAISE(ABORT, 'teams are append-only'); END;
CREATE TRIGGER IF NOT EXISTS team_aliases_no_update BEFORE UPDATE ON team_aliases BEGIN SELECT RAISE(ABORT, 'team_aliases are append-only; add a new mapping version'); END;
CREATE TRIGGER IF NOT EXISTS team_aliases_no_delete BEFORE DELETE ON team_aliases BEGIN SELECT RAISE(ABORT, 'team_aliases are append-only'); END;
CREATE TRIGGER IF NOT EXISTS games_no_update BEFORE UPDATE ON games BEGIN SELECT RAISE(ABORT, 'games are append-only; add a new game revision'); END;
CREATE TRIGGER IF NOT EXISTS games_no_delete BEFORE DELETE ON games BEGIN SELECT RAISE(ABORT, 'games are append-only'); END;
CREATE TRIGGER IF NOT EXISTS game_source_ids_no_update BEFORE UPDATE ON game_source_ids BEGIN SELECT RAISE(ABORT, 'game_source_ids are append-only'); END;
CREATE TRIGGER IF NOT EXISTS game_source_ids_no_delete BEFORE DELETE ON game_source_ids BEGIN SELECT RAISE(ABORT, 'game_source_ids are append-only'); END;
CREATE TRIGGER IF NOT EXISTS team_game_stats_no_update BEFORE UPDATE ON team_game_stats BEGIN SELECT RAISE(ABORT, 'team_game_stats are append-only; add a revision row'); END;
CREATE TRIGGER IF NOT EXISTS team_game_stats_no_delete BEFORE DELETE ON team_game_stats BEGIN SELECT RAISE(ABORT, 'team_game_stats are append-only'); END;
CREATE TRIGGER IF NOT EXISTS player_game_stats_no_update BEFORE UPDATE ON player_game_stats BEGIN SELECT RAISE(ABORT, 'player_game_stats are append-only; add a revision row'); END;
CREATE TRIGGER IF NOT EXISTS player_game_stats_no_delete BEFORE DELETE ON player_game_stats BEGIN SELECT RAISE(ABORT, 'player_game_stats are append-only'); END;
CREATE TRIGGER IF NOT EXISTS shot_attempts_no_update BEFORE UPDATE ON shot_attempts BEGIN SELECT RAISE(ABORT, 'shot_attempts are append-only'); END;
CREATE TRIGGER IF NOT EXISTS shot_attempts_no_delete BEFORE DELETE ON shot_attempts BEGIN SELECT RAISE(ABORT, 'shot_attempts are append-only'); END;
CREATE TRIGGER IF NOT EXISTS team_stat_snapshots_no_update BEFORE UPDATE ON team_stat_snapshots BEGIN SELECT RAISE(ABORT, 'team_stat_snapshots are append-only'); END;
CREATE TRIGGER IF NOT EXISTS team_stat_snapshots_no_delete BEFORE DELETE ON team_stat_snapshots BEGIN SELECT RAISE(ABORT, 'team_stat_snapshots are append-only'); END;
CREATE TRIGGER IF NOT EXISTS player_stat_snapshots_no_update BEFORE UPDATE ON player_stat_snapshots BEGIN SELECT RAISE(ABORT, 'player_stat_snapshots are append-only'); END;
CREATE TRIGGER IF NOT EXISTS player_stat_snapshots_no_delete BEFORE DELETE ON player_stat_snapshots BEGIN SELECT RAISE(ABORT, 'player_stat_snapshots are append-only'); END;
CREATE TRIGGER IF NOT EXISTS game_market_quotes_no_update BEFORE UPDATE ON game_market_quotes BEGIN SELECT RAISE(ABORT, 'game_market_quotes are append-only'); END;
CREATE TRIGGER IF NOT EXISTS game_market_quotes_no_delete BEFORE DELETE ON game_market_quotes BEGIN SELECT RAISE(ABORT, 'game_market_quotes are append-only'); END;
CREATE TRIGGER IF NOT EXISTS line_movement_no_update BEFORE UPDATE ON line_movement BEGIN SELECT RAISE(ABORT, 'line_movement is append-only'); END;
CREATE TRIGGER IF NOT EXISTS line_movement_no_delete BEFORE DELETE ON line_movement BEGIN SELECT RAISE(ABORT, 'line_movement is append-only'); END;
CREATE TRIGGER IF NOT EXISTS data_quality_checks_no_update BEFORE UPDATE ON data_quality_checks BEGIN SELECT RAISE(ABORT, 'data_quality_checks are append-only'); END;
CREATE TRIGGER IF NOT EXISTS data_quality_checks_no_delete BEFORE DELETE ON data_quality_checks BEGIN SELECT RAISE(ABORT, 'data_quality_checks are append-only'); END;
CREATE TRIGGER IF NOT EXISTS strategy_runs_no_update BEFORE UPDATE ON strategy_runs BEGIN SELECT RAISE(ABORT, 'strategy_runs are append-only'); END;
CREATE TRIGGER IF NOT EXISTS strategy_runs_no_delete BEFORE DELETE ON strategy_runs BEGIN SELECT RAISE(ABORT, 'strategy_runs are append-only'); END;
CREATE TRIGGER IF NOT EXISTS evaluated_markets_no_update BEFORE UPDATE ON evaluated_markets BEGIN SELECT RAISE(ABORT, 'evaluated_markets are append-only'); END;
CREATE TRIGGER IF NOT EXISTS evaluated_markets_no_delete BEFORE DELETE ON evaluated_markets BEGIN SELECT RAISE(ABORT, 'evaluated_markets are append-only'); END;
CREATE TRIGGER IF NOT EXISTS simulated_bets_no_update BEFORE UPDATE ON simulated_bets BEGIN SELECT RAISE(ABORT, 'simulated_bets are append-only'); END;
CREATE TRIGGER IF NOT EXISTS simulated_bets_no_delete BEFORE DELETE ON simulated_bets BEGIN SELECT RAISE(ABORT, 'simulated_bets are append-only'); END;
CREATE TRIGGER IF NOT EXISTS simulated_bet_corrections_no_update BEFORE UPDATE ON simulated_bet_corrections BEGIN SELECT RAISE(ABORT, 'simulated_bet_corrections are append-only'); END;
CREATE TRIGGER IF NOT EXISTS simulated_bet_corrections_no_delete BEFORE DELETE ON simulated_bet_corrections BEGIN SELECT RAISE(ABORT, 'simulated_bet_corrections are append-only'); END;
CREATE TRIGGER IF NOT EXISTS game_results_no_update BEFORE UPDATE ON game_results BEGIN SELECT RAISE(ABORT, 'game_results are append-only; insert a correction revision'); END;
CREATE TRIGGER IF NOT EXISTS game_results_no_delete BEFORE DELETE ON game_results BEGIN SELECT RAISE(ABORT, 'game_results are append-only'); END;
CREATE TRIGGER IF NOT EXISTS grades_no_update BEFORE UPDATE ON grades BEGIN SELECT RAISE(ABORT, 'grades are append-only; use a new grading_version'); END;
CREATE TRIGGER IF NOT EXISTS grades_no_delete BEFORE DELETE ON grades BEGIN SELECT RAISE(ABORT, 'grades are append-only'); END;
CREATE TRIGGER IF NOT EXISTS closing_lines_no_update BEFORE UPDATE ON closing_lines BEGIN SELECT RAISE(ABORT, 'closing_lines are append-only'); END;
CREATE TRIGGER IF NOT EXISTS closing_lines_no_delete BEFORE DELETE ON closing_lines BEGIN SELECT RAISE(ABORT, 'closing_lines are append-only'); END;
CREATE TRIGGER IF NOT EXISTS strategy_agreements_no_update BEFORE UPDATE ON strategy_agreements BEGIN SELECT RAISE(ABORT, 'strategy_agreements are append-only'); END;
CREATE TRIGGER IF NOT EXISTS strategy_agreements_no_delete BEFORE DELETE ON strategy_agreements BEGIN SELECT RAISE(ABORT, 'strategy_agreements are append-only'); END;
CREATE TRIGGER IF NOT EXISTS research_hypotheses_no_update BEFORE UPDATE ON research_hypotheses BEGIN SELECT RAISE(ABORT, 'research_hypotheses are append-only; add a new version'); END;
CREATE TRIGGER IF NOT EXISTS research_hypotheses_no_delete BEFORE DELETE ON research_hypotheses BEGIN SELECT RAISE(ABORT, 'research_hypotheses are append-only'); END;

INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (1, datetime('now'));
