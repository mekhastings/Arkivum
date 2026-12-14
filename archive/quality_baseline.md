# Quality Baseline Audit - Arkivum

## Static Analysis Configuration
- **Mypy:** Enabled in `strict = true` mode. Target Python 3.11.
- **Ruff:** Configured with a line length of 100 and target version py311.
- **Dependencies:** Development suite includes `pytest`, `pytest-asyncio`, `hypothesis`, `pytest-cov`, `ruff`, and `mypy`.

## Test Suite Overview
The project uses `pytest` with `asyncio_mode = "auto"`. Tests are categorized into:
- **Unit:** Fast in-memory tests.
- **Integration:** Real SQLite WAL file tests.

### Identified Test Files:
- `tests/test_contract.py`: Contract testing for API/Memory interactions.
- `tests/test_graph_unit.py`: Unit tests for graph logic.
- `tests/test_integration.py`: Integration tests (WAL mode).
- `tests/test_recall_unit.py`: Unit tests for recall mechanisms.
- `tests/test_reflect_queue.py`: Tests for the reflection engine queue.
- `tests/test_ui_contract.py`: Contract tests for UI components.

## Coverage & Quality Gates
- **Coverage Target:** 80% floor (enforced via `pytest-cov`).
- **Linting:** Ruff and Mypy are integrated into the dev dependencies for CI/CD enforcement.
