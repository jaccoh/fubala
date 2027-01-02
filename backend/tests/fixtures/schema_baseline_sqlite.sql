-- Schema at step 1: the DDL of init_db plus _migrate on an empty sqlite database,
-- captured from commit 7404544ee43e. Frozen: later steps are not added here.

CREATE TABLE stories (
	id VARCHAR NOT NULL,
	title VARCHAR(200) NOT NULL,
	description VARCHAR NOT NULL,
	acceptance VARCHAR NOT NULL,
	status VARCHAR NOT NULL,
	landed_sha VARCHAR,
	live_at DATETIME,
	live_version VARCHAR,
	live_when VARCHAR(300),
	live_when_state VARCHAR,
	live_when_since DATETIME,
	live_when_by DATE,
	ask_dropped_at DATETIME,
	ask_dropped_reason VARCHAR(300),
	merged BOOLEAN,
	merged_sha VARCHAR,
	merged_branch VARCHAR,
	approved_sha VARCHAR,
	no_code_reason VARCHAR,
	discard_reason VARCHAR,
	project_id VARCHAR,
	epic_id VARCHAR,
	promote_of_epic VARCHAR,
	depends_on VARCHAR NOT NULL,
	refs VARCHAR,
	repo_pins VARCHAR,
	model VARCHAR,
	skill VARCHAR,
	queued_at DATETIME,
	startable_since DATETIME,
	resumed_turn DATETIME,
	priority VARCHAR DEFAULT 'normal' NOT NULL,
	change_type VARCHAR DEFAULT 'normal' NOT NULL,
	created_by VARCHAR NOT NULL,
	filed_by VARCHAR,
	schedule_id VARCHAR,
	tier INTEGER,
	tier_reason VARCHAR,
	tier_decided_by VARCHAR,
	proposal_grows VARCHAR,
	proposal_why VARCHAR,
	proposal_unlocks VARCHAR,
	execution VARCHAR,
	gate_spec VARCHAR,
	gate_code VARCHAR,
	human_rejected BOOLEAN DEFAULT '0' NOT NULL,
	kind VARCHAR NOT NULL,
	assignee VARCHAR(100),
	due DATE,
	parent_story_id VARCHAR,
	claimed_by VARCHAR(100),
	claimed_at DATETIME,
	spec VARCHAR,
	spec_version INTEGER NOT NULL,
	spec_rejects INTEGER DEFAULT '0' NOT NULL,
	spec_history VARCHAR,
	base_ref VARCHAR,
	post_merge_state VARCHAR,
	code_reject_head VARCHAR,
	verify_result VARCHAR,
	max_tool_calls INTEGER,
	proposed_max_tool_calls INTEGER,
	proposed_max_tool_calls_reason VARCHAR,
	evidence VARCHAR,
	ai_review VARCHAR,
	coder_note VARCHAR,
	ai_verdict VARCHAR,
	scope_verdict VARCHAR,
	scope_verdict_reason VARCHAR,
	scope_verdict_at DATETIME,
	approved_by VARCHAR,
	error VARCHAR,
	fail_kind VARCHAR,
	waiting_on VARCHAR,
	waiting_question VARCHAR,
	waiting_since DATETIME,
	wait_reason VARCHAR,
	wait_until DATETIME,
	wait_then VARCHAR,
	asked_by VARCHAR(100),
	asked_at DATE,
	asked_words VARCHAR(500),
	done_when VARCHAR(300),
	fulfilled_at DATETIME,
	fulfilled_note VARCHAR(300),
	deliberate_fail_count INTEGER,
	last_fail_tokens INTEGER,
	pr_url VARCHAR,
	pr_index INTEGER,
	pushed_sha VARCHAR,
	land_state VARCHAR,
	train_batch_id VARCHAR,
	land_base_sha VARCHAR,
	land_other_merges INTEGER,
	consumer_story_id VARCHAR,
	no_consumer_reason VARCHAR(300),
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL,
	PRIMARY KEY (id)
);

CREATE INDEX ix_stories_status ON stories (status);

CREATE INDEX ix_stories_epic_id ON stories (epic_id);

CREATE INDEX ix_stories_promote_of_epic ON stories (promote_of_epic);

CREATE INDEX ix_stories_execution ON stories (execution);

CREATE INDEX ix_stories_project_id ON stories (project_id);

CREATE INDEX ix_stories_parent_story_id ON stories (parent_story_id);

CREATE INDEX ix_stories_schedule_id ON stories (schedule_id);

CREATE TABLE providers (
	id VARCHAR NOT NULL,
	display_name VARCHAR NOT NULL,
	kind VARCHAR NOT NULL,
	litellm_prefix VARCHAR,
	base_url VARCHAR,
	env_key VARCHAR,
	api_key VARCHAR,
	protected BOOLEAN NOT NULL,
	enabled BOOLEAN NOT NULL,
	limit_reset_tz VARCHAR,
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL,
	PRIMARY KEY (id)
);

CREATE TABLE epics (
	id VARCHAR NOT NULL,
	title VARCHAR(200) NOT NULL,
	description VARCHAR NOT NULL,
	status VARCHAR NOT NULL,
	goal VARCHAR NOT NULL,
	in_scope VARCHAR NOT NULL,
	out_of_scope VARCHAR NOT NULL,
	done_criterion VARCHAR NOT NULL,
	state VARCHAR,
	is_maintenance BOOLEAN NOT NULL,
	target_branch VARCHAR,
	verify_command VARCHAR,
	asked_by VARCHAR(100),
	asked_at DATE,
	asked_words VARCHAR(500),
	done_when VARCHAR(300),
	fulfilled_at DATETIME,
	fulfilled_note VARCHAR(300),
	ask_dropped_at DATETIME,
	ask_dropped_reason VARCHAR(300),
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL,
	PRIMARY KEY (id)
);

CREATE TABLE epic_projects (
	id INTEGER NOT NULL,
	epic_id VARCHAR NOT NULL,
	project_id VARCHAR NOT NULL,
	rank INTEGER,
	PRIMARY KEY (id),
	UNIQUE (epic_id, project_id)
);

CREATE INDEX ix_epic_projects_epic_id ON epic_projects (epic_id);

CREATE INDEX ix_epic_projects_project_id ON epic_projects (project_id);

CREATE TABLE epic_events (
	id INTEGER NOT NULL,
	epic_id VARCHAR NOT NULL,
	kind VARCHAR NOT NULL,
	data VARCHAR NOT NULL,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id)
);

CREATE INDEX ix_epic_events_epic_id ON epic_events (epic_id);

CREATE TABLE repos (
	id VARCHAR NOT NULL,
	name VARCHAR NOT NULL,
	clone_url VARCHAR NOT NULL,
	default_branch VARCHAR NOT NULL,
	write_allowed BOOLEAN NOT NULL,
	path_filter VARCHAR NOT NULL,
	cred_kind VARCHAR NOT NULL,
	cred_blob VARCHAR,
	status VARCHAR NOT NULL,
	local_path VARCHAR,
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL,
	PRIMARY KEY (id)
);

CREATE UNIQUE INDEX ix_repos_name ON repos (name);

CREATE TABLE schedules (
	id VARCHAR NOT NULL,
	name VARCHAR(100) NOT NULL,
	project_id VARCHAR NOT NULL,
	cron VARCHAR NOT NULL,
	timezone VARCHAR NOT NULL,
	title VARCHAR(200) NOT NULL,
	description VARCHAR NOT NULL,
	acceptance VARCHAR NOT NULL,
	kind VARCHAR NOT NULL,
	enabled BOOLEAN NOT NULL,
	anchor_at DATETIME NOT NULL,
	input_block VARCHAR,
	gate_spec VARCHAR NOT NULL,
	gate_code VARCHAR NOT NULL,
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL,
	PRIMARY KEY (id)
);

CREATE INDEX ix_schedules_project_id ON schedules (project_id);

CREATE TABLE schedule_firings (
	id VARCHAR NOT NULL,
	schedule_id VARCHAR NOT NULL,
	fired_at DATETIME NOT NULL,
	outcome VARCHAR NOT NULL,
	story_id VARCHAR,
	reason VARCHAR,
	PRIMARY KEY (id)
);

CREATE INDEX ix_schedule_firings_schedule_id ON schedule_firings (schedule_id);

CREATE TABLE project_brief_versions (
	id INTEGER NOT NULL,
	project_id VARCHAR NOT NULL,
	version INTEGER NOT NULL,
	body VARCHAR NOT NULL,
	author VARCHAR NOT NULL,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (project_id, version)
);

CREATE INDEX ix_project_brief_versions_project_id ON project_brief_versions (project_id);

CREATE TABLE project_scope_versions (
	id INTEGER NOT NULL,
	project_id VARCHAR NOT NULL,
	version INTEGER NOT NULL,
	in_scope VARCHAR NOT NULL,
	out_of_scope VARCHAR NOT NULL,
	boundaries VARCHAR NOT NULL,
	author VARCHAR NOT NULL,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (project_id, version)
);

CREATE INDEX ix_project_scope_versions_project_id ON project_scope_versions (project_id);

CREATE TABLE app_settings (
	"key" VARCHAR NOT NULL,
	value VARCHAR NOT NULL,
	PRIMARY KEY ("key")
);

CREATE TABLE human_tokens (
	id INTEGER NOT NULL,
	label VARCHAR NOT NULL,
	token_hash VARCHAR NOT NULL,
	hint VARCHAR NOT NULL,
	created_at DATETIME NOT NULL,
	revoked_at DATETIME,
	PRIMARY KEY (id),
	UNIQUE (token_hash)
);

CREATE TABLE discard_records (
	id INTEGER NOT NULL,
	story_id VARCHAR NOT NULL,
	story_title VARCHAR NOT NULL,
	project_id VARCHAR,
	action VARCHAR NOT NULL,
	reason VARCHAR NOT NULL,
	"by" VARCHAR NOT NULL,
	actor_role VARCHAR NOT NULL,
	created_at DATETIME NOT NULL,
	branch VARCHAR NOT NULL,
	"commit" VARCHAR NOT NULL,
	commit_count INTEGER NOT NULL,
	file_count INTEGER NOT NULL,
	lines_added INTEGER NOT NULL,
	lines_removed INTEGER NOT NULL,
	replaced_by VARCHAR,
	tree_hash VARCHAR NOT NULL,
	diff BLOB NOT NULL,
	PRIMARY KEY (id)
);

CREATE INDEX ix_discard_records_story_id ON discard_records (story_id);

CREATE TABLE story_notes (
	id INTEGER NOT NULL,
	story_id VARCHAR NOT NULL,
	body VARCHAR NOT NULL,
	author VARCHAR(100) NOT NULL,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(story_id) REFERENCES stories (id)
);

CREATE INDEX ix_story_notes_story_id ON story_notes (story_id);

CREATE TABLE provider_models (
	id INTEGER NOT NULL,
	provider_id VARCHAR NOT NULL,
	model_id VARCHAR NOT NULL,
	skill VARCHAR NOT NULL,
	cost VARCHAR NOT NULL,
	enabled BOOLEAN NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(provider_id) REFERENCES providers (id)
);

CREATE INDEX ix_provider_models_provider_id ON provider_models (provider_id);

CREATE TABLE projects (
	id VARCHAR NOT NULL,
	name VARCHAR(120) NOT NULL,
	root VARCHAR NOT NULL,
	extra_paths VARCHAR NOT NULL,
	live_namespaces VARCHAR,
	live_grace_h INTEGER DEFAULT '24' NOT NULL,
	live_check VARCHAR,
	verify_command VARCHAR,
	test_command VARCHAR,
	post_merge_command VARCHAR,
	post_merge_on_red VARCHAR,
	landing_paused BOOLEAN,
	landing_pause_reason VARCHAR,
	landing_paused_at DATETIME,
	landing_pause_head VARCHAR,
	active_limit INTEGER,
	maintenance_rank INTEGER,
	enabled BOOLEAN NOT NULL,
	forge VARCHAR,
	land_lock_story_id VARCHAR,
	land_lock_at DATETIME,
	executor VARCHAR,
	delivery VARCHAR,
	pr_api_base VARCHAR,
	pr_web_base VARCHAR,
	pr_repo VARCHAR,
	pr_base_branch VARCHAR,
	pr_token_file VARCHAR,
	default_gate_spec VARCHAR,
	default_gate_code VARCHAR,
	protected_globs VARCHAR NOT NULL,
	frozen_globs VARCHAR NOT NULL,
	regenerate_on_conflict VARCHAR NOT NULL,
	auto_max_diff_lines INTEGER NOT NULL,
	merge_train BOOLEAN,
	land_job BOOLEAN,
	train_window_s INTEGER,
	train_max INTEGER,
	weight INTEGER,
	max_slots INTEGER,
	train_paused BOOLEAN,
	train_paused_by VARCHAR,
	train_pause_reason VARCHAR,
	train_paused_at DATETIME,
	brief_token_budget INTEGER,
	memory_in_prompts BOOLEAN,
	brief_in_spec_prompt BOOLEAN,
	code_graph_enabled BOOLEAN,
	coordinator VARCHAR,
	primary_repo_id VARCHAR,
	review_every INTEGER DEFAULT '15' NOT NULL,
	review_baseline_sha VARCHAR,
	review_methods VARCHAR,
	extra_repo_ids VARCHAR,
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(primary_repo_id) REFERENCES repos (id)
);

CREATE TABLE story_events (
	id INTEGER NOT NULL,
	story_id VARCHAR NOT NULL,
	kind VARCHAR NOT NULL,
	data VARCHAR NOT NULL,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(story_id) REFERENCES stories (id)
);

CREATE INDEX ix_story_events_story_id ON story_events (story_id);

CREATE TABLE post_merge_runs (
	id VARCHAR NOT NULL,
	project_id VARCHAR NOT NULL,
	head_sha VARCHAR NOT NULL,
	status VARCHAR NOT NULL,
	exit_code INTEGER,
	started_at DATETIME NOT NULL,
	finished_at DATETIME,
	output_tail VARCHAR,
	PRIMARY KEY (id),
	FOREIGN KEY(project_id) REFERENCES projects (id)
);

CREATE INDEX ix_post_merge_runs_project_id ON post_merge_runs (project_id);

CREATE TABLE train_batches (
	id VARCHAR NOT NULL,
	project_id VARCHAR NOT NULL,
	state VARCHAR NOT NULL,
	story_ids VARCHAR NOT NULL,
	target_branch VARCHAR,
	pr_index INTEGER,
	pr_url VARCHAR,
	head_sha VARCHAR,
	base_sha VARCHAR,
	ci_status VARCHAR,
	parent_batch_id VARCHAR,
	red_runs INTEGER NOT NULL,
	not_before DATETIME,
	infra_retries INTEGER NOT NULL,
	error VARCHAR,
	failed_tests VARCHAR,
	created_at DATETIME NOT NULL,
	state_changed_at DATETIME,
	PRIMARY KEY (id),
	FOREIGN KEY(project_id) REFERENCES projects (id)
);

CREATE INDEX ix_train_batches_project_id ON train_batches (project_id);

CREATE TABLE builds (
	id INTEGER NOT NULL,
	project_id VARCHAR NOT NULL,
	repo VARCHAR NOT NULL,
	commit_sha VARCHAR NOT NULL,
	image VARCHAR NOT NULL,
	tag VARCHAR NOT NULL,
	built_at DATETIME NOT NULL,
	received_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (repo, tag),
	FOREIGN KEY(project_id) REFERENCES projects (id)
);

CREATE INDEX ix_builds_repo ON builds (repo);

CREATE TABLE review_cycles (
	id VARCHAR NOT NULL,
	project_id VARCHAR NOT NULL,
	from_sha VARCHAR NOT NULL,
	to_sha VARCHAR NOT NULL,
	review_story_id VARCHAR,
	status VARCHAR NOT NULL,
	postponed_at DATETIME,
	postponed_by VARCHAR,
	postpone_reason VARCHAR,
	opened_at DATETIME NOT NULL,
	completed_at DATETIME,
	PRIMARY KEY (id),
	FOREIGN KEY(project_id) REFERENCES projects (id)
);

CREATE UNIQUE INDEX uq_review_cycles_one_open ON review_cycles (project_id) WHERE status = 'open';

CREATE INDEX ix_review_cycles_project_id ON review_cycles (project_id);

CREATE UNIQUE INDEX IF NOT EXISTS uq_review_cycles_one_open ON review_cycles (project_id) WHERE status = 'open';
