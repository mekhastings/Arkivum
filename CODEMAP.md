# Code map: Arkivum
_Generated 2026-09-10 07:37, 126 files, ~5610 KB. Symbols with line numbers; read full files only to edit._

## Tree
- .gitignore
- AGENTS.md
- CODEMAP.md (6 KB)
- LICENSE (11 KB)
- README.md (11 KB)
- SETUP_memory-server.md
- ark-memory-test.db (92 KB)
- ark-memory.db
- ark-memory_0.db (104 KB)
- ark-memory_1.db (104 KB)
- ark-memory_10.db (104 KB)
- ark-memory_11.db (104 KB)
- ark-memory_12.db (104 KB)
- ark-memory_13.db (104 KB)
- ark-memory_14.db (104 KB)
- ark-memory_15.db (104 KB)
- ark-memory_16.db (104 KB)
- ark-memory_17.db (104 KB)
- ark-memory_18.db (104 KB)
- ark-memory_19.db (104 KB)
- ark-memory_2.db (104 KB)
- ark-memory_20.db (104 KB)
- ark-memory_21.db (104 KB)
- ark-memory_22.db (104 KB)
- ark-memory_23.db (104 KB)
- ark-memory_24.db (104 KB)
- ark-memory_25.db (104 KB)
- ark-memory_26.db (104 KB)
- ark-memory_27.db (104 KB)
- ark-memory_28.db (104 KB)
- ark-memory_29.db (104 KB)
- ark-memory_3.db (104 KB)
- ark-memory_30.db (104 KB)
- ark-memory_31.db (104 KB)
- ark-memory_32.db (104 KB)
- ark-memory_33.db (104 KB)
- ark-memory_34.db (104 KB)
- ark-memory_35.db (104 KB)
- ark-memory_36.db (104 KB)
- ark-memory_37.db (104 KB)
- ark-memory_38.db (104 KB)
- ark-memory_39.db (104 KB)
- ark-memory_4.db (104 KB)
- ark-memory_40.db (104 KB)
- ark-memory_41.db (104 KB)
- ark-memory_42.db (104 KB)
- ark-memory_43.db (104 KB)
- ark-memory_44.db (104 KB)
- ark-memory_45.db (104 KB)
- ark-memory_46.db (104 KB)
- ark-memory_47.db (104 KB)
- ark-memory_48.db (104 KB)
- ark-memory_49.db (104 KB)
- ark-memory_5.db (104 KB)
- ark-memory_6.db (104 KB)
- ark-memory_7.db (104 KB)
- ark-memory_8.db (104 KB)
- ark-memory_9.db (104 KB)
- ark_memory.db (84 KB)
- backend_map.md
- debug_db.py
- discovery_summary.md
- handoff_M3.md
- handoff_M4.md
- implementation_roadmap.md (4 KB)
- init_test_db.py
- inspect_db.py
- memory-widget-spec.md (10 KB)
- memory_tiering_spec.md
- migration_audit.log (10 KB)
- planning_retro.md
- pyproject.toml
- quality_baseline.md
- setup_test_data.py
- sprint1_retro.md
- status_tracker.md
- test_mem.db
- tier_transition_logic.md
- ui_map.md
- .agents/
  - skills/
    - ark-memory/
      - SKILL.md (6 KB)
- .github/
  - workflows/
    - ci.yml (5 KB)
- .pytest_cache/
  - .gitignore
  - CACHEDIR.TAG
  - README.md
  - v/
    - cache/
      - lastfailed
      - nodeids
- ark_memory/
  - __init__.py
  - admin_guide.md
  - app.py (15 KB)
  - core_seeds.json
  - db.py
  - heuristics_config.json
  - hook.py (10 KB)
  - logic.py
  - mcp.py (16 KB)
  - migration.py (6 KB)
  - models.py
  - schemas.py
  - seed_data.py
  - test_tiering.py
  - tiering.py
  - tests/
    - test_tiering.py
- assets/
  - logo.svg
- deploy/
  - Caddyfile.example
  - ark-memory.service
  - cron-nightly.sh
- scripts/
  - install-hook.sh
  - install-skill.ps1
  - install-skill.sh (6 KB)
  - install.py (7 KB)
- tests/
  - __init__.py
  - concurrency_stress_test.py
  - conftest.py
  - e2e_migration_test.py (4 KB)
  - shadow_mode_sim.py
  - test_contract.py
  - test_graph_unit.py (4 KB)
  - test_integration.py
  - test_recall_unit.py
  - test_reflect_queue.py
  - test_ui_contract.py
- ui/
  - index.html
  - package.json
  - vite.config.js
  - src/
    - ark-memory-browser.js (7 KB)
    - ark-memory-browser.test.js

## Symbols
### `debug_db.py`
|- def `main` :5

### `init_test_db.py`
|- def `simulate_interaction` :9
|- def `main` :45

### `inspect_db.py`
|- def `main` :4

### `ark_memory\\app.py`
|- def `sanitize_fts_query` :29
|- def `get_db_path` :48
|- def `get_db` :54
|- def `lifespan` :86
|- def `require_api_key` :96
|- def `healthz` :134
|- def `get_hook` :138
|- def `get_install_sh` :146
|- def `get_install_ps1` :159
|- def `get_install_py` :168
|- def `get_skill` :177
|- def `retain` :188
|- def `recall` :219
|- def `search_alias` :270
|- def `graph_ego` :274
|- def `reflect` :340
|- def `reflect_status` :349
|- def `reflect_list` :357
|- def `export_snapshot` :369

### `ark_memory\\db.py`
|- def `init_db` :73
|- def `new_id` :83
|- def `now_ts` :86

### `ark_memory\\hook.py`
|- def `_base_url` :28
|- def `_headers` :32
|- def `recall` :40
|- def `boot` :60
|- def `_clean_content` :76
|- def `format_memories` :90
|- def `_keywords` :126
|- def `_slugify` :132
|- def `_detect_project` :140
|- def `inject_for_prompt` :186
|- def `main` :241

### `ark_memory\\logic.py`
|- def `identify_content_type` :9
|- def `get_tier_transition` :25
|- def `migrate_memories` :45
|- def `promote_episodic_to_learned` :59
|- def `get_tier_metadata` :72

### `ark_memory\\mcp.py`
|- def `_sanitize_fts_query` :27
|- def `sanitize_fts_query` :32
|- def `get_db_path` :34
|- def `_use_http_proxy` :56
|- def `_http_get` :67
|- def `_http_post` :77
|- def `_http_headers` :87
|- def `_db_execute` :95
|- def `create_mcp_server` :107
|- def `remember` :113
|- def `recall` :149
|- def `graph_ego` :191
|- def `reflect` :235
|- def `status` :252
|- def `boot` :268
|- def `get_mcp_server` :309

### `ark_memory\\migration.py`
|- def `log_migration_action` :20
|- def `migrate_working_to_episodic` :34
|- def `migrate_episodic_to_learned_heuristic_a` :54
|- def `migrate_learned_to_core` :77
|- def `run_batch_migrations` :101
|- **Architecture:** Manual FTS5 synchronization (triggers removed in `db.py`).

### `ark_memory\\schemas.py`
|- class `Tier` :5
|- class `RetainRequest` :12
|- class `RecallParams` :22
|- class `GraphEgoParams` :29
|- class `MemoryOut` :36

### `ark_memory\\seed_data.py`
|- def `seed_database` :72

### `ark_memory\\test_tiering.py`
|- def `test_identify_core_procedural` :5
|- def `test_tier_transition_working_to_episodic` :12
|- def `test_tier_transition_episodic_to_learned` :19
|- def `test_identify_content_type_logic` :25

### `ark_memory\\tiering.py`
|- def `migrate_memories` :14
|- def `promote_episodic_to_learned` :28
|- def `get_tier_transition` :51
|- def `identify_content_type` :67

### `ark_memory\\tests\\test_tiering.py`
|- class `TestMemoryTierTransitions` :8
|- def `asyncSetUp` :9
|- def `asyncTearDown` :13
|- def `test_migration_working_to_episodic` :18
|- def `test_promotion_heuristic` :36

### `scripts\\install.py`
|- def `load_jsonc` :49

### `tests\\concurrency_stress_test.py`
|- def `agent_task` :10
|- def `main` :37

### `tests\\conftest.py`
|- def `_cleanup_keepalive` :5

### `tests\\e2e_migration_test.py`
|- def `simulate_interaction` :9
|- def `run_e2e_migration` :28
|- def `test_run_e2e_migration` :95

### `tests\\shadow_mode_sim.py`
|- def `simulate_interaction` :15
|- def `main` :52

### `tests\\test_contract.py`
|- def `test_openapi_and_healthz` :8
|- def `test_api_key_gating` :22

### `tests\\test_graph_unit.py`
|- def `test_graph_ego_windowing_hops_and_limit` :13
|- def `test_graph_ego_returns_limited_hops_window` :23
|- def `test_graph_ego_respects_min_weight_and_namespace` :64
|- def `test_graph_ego_404_for_missing_center` :92

### `tests\\test_integration.py`
|- def `test_wal_roundtrip_and_concurrent_readers` :19
|- def `reader` :28
|- def `test_performance_thresholds` :43

### `tests\\test_recall_unit.py`
|- def `test_recall_returns_bm25_ranked_for_namespace` :12
|- def `test_recall_filters_tier_and_respects_ttl` :29
|- def `test_sanitize_fts_query_prevents_injection` :43
|- def `test_retain_validates_namespace_pattern` :55

### `tests\\test_reflect_queue.py`
|- def `test_reflect_queues_without_llm` :7

### `tests\\test_ui_contract.py`
|- def `test_ui_views_map_to_api` :8

### `ui\\src\\ark-memory-browser.js`
|- func `apiBase` :35
|- func `recall` :39
|- func `ego` :47
|- class `ArkMemoryBrowser` :55
|- method `constructor` :58
|- method `connectedCallback` :66
|- method `attributeChangedCallback` :89
|- method `setView` :91
|- method `doRecall` :100
|- method `initGraph` :113
|- method `doGraph` :128

## QA Structure: Hardened regression suite with e2e migration tests and shadow mode simulation.
