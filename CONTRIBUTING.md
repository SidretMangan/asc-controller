# Contributing to `asc-controller`

Thank you for helping grow `asc-controller` into a safe, modular, open-source App Store Connect automation suite for both human developers and AI coding agents.

---

## 1. Repository Conventions

- **Language**: Strictly **English** for all code, comments, CLI output, Markdown docs, `SKILL.md` files, references, tests, and pull request descriptions.
- **Privacy**: **Zero private identifiers** may appear in any tracked file. Never commit real App IDs, Bundle IDs, app names, Vendor Numbers, Issuer IDs, Key IDs, `.p8` files, `.env`, `data/`, or local OS user paths. Use placeholders (`1234567890`, `com.example.myapp`, `00000000`, `AuthKey_XXXXXXXXXX.p8`).
- **Shared Core Client**: Every skill must reuse `core.asc_client.ASCClient` rather than implementing custom JWT signing or HTTP retry loops.

---

## 2. How to Add a New Agent Skill

Create a self-contained directory under `.agents/skills/<skill-name>/`:

```text
.agents/skills/<skill-name>/
├── SKILL.md                  # Concise agent workflow spec (valid YAML frontmatter, < 500 lines; aim < 200)
├── references/
│   └── <topic>_rules.md      # Official Apple endpoints, schemas, limits, and edge cases
└── scripts/
    ├── <audit_or_export>.py  # Strictly read-only discovery/backup script (allow_mutations=False)
    └── <manage_or_apply>.py  # Optional mutating script (default --dry-run, explicit --apply)
```

### Mandatory Skill Engineering Rules

1. **Valid `SKILL.md` Frontmatter**:
   - `name`: must exactly match the directory name (e.g., `asc-in-app-events`).
   - `description`: clear third-person description including both **positive triggers** (when to use the skill) and **explicit negative triggers** (other skills it must not overlap with).
   - Keep `SKILL.md` concise (strictly under 500 lines; target under 200 lines) and move detailed schemas into `references/`.
2. **CWD-Independent Script Imports**:
   - Resolve repository root dynamically via `_resolve_repo_root()` so scripts work identically whether run from the workspace root or from their own `scripts/` directory.
3. **Fail-Closed Read-Only Default**:
   - Every read-only script must instantiate `ASCClient.from_env(allow_mutations=False)` and explicitly raise `RuntimeError` if called with a mutating client.
   - Every mutating script must default to read-only `--dry-run` (`allow_mutations=False`) and require an explicit `--apply` flag to send `POST`, `PATCH`, `PUT`, or `DELETE`.
   - Never default any function parameter or `ASCClient(...)` call to `allow_mutations=True`.
4. **Staged Safety Workflow**:
   - Design mutating skills around: **Stage 1 Read-Only Audit/Backup → Stage 2 Offline Validation & Dry-Run → Stage 3 Small `--only` Pilot + Manual UI Check → Stage 4 Full Idempotent `--apply` + Read-Only Post-Audit**.
   - Flush and `os.fsync()` append-only CSV logs after every mutated item for crash-safe idempotent resume.
5. **Isolated Runtime Storage**:
   - Default all inputs, backups, caches, reports, and logs to `data/<skill_name>/` (gitignored).

---

## 3. Testing & Security Gate

1. Add a 100% **offline** unit test suite under `tests/test_<skill_name>.py` using mocked HTTP responses and synthetic fixtures (zero live App Store Connect API calls).
2. Cover at minimum:
   - Read-only default locks (`allow_mutations=False`).
   - Offline validation / boundary enforcement.
   - Exact Apple API request payloads and safety guards.
   - Idempotent resume behavior.
3. Run the full test suite (which automatically executes `tests/test_repo_security.py`):

```powershell
# Windows (PowerShell)
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

```bash
# macOS / Linux
./.venv/bin/python -m unittest discover -s tests -v
```

---

## 4. Pull Request Checklist

- [ ] All code, docs, CLI output, and tests are strictly in English.
- [ ] All scripts reuse `core.asc_client.ASCClient` with `allow_mutations=False` by default.
- [ ] `--help` exits `0` for every new/modified script from both repository root and its `scripts/` directory.
- [ ] `SKILL.md` has valid YAML frontmatter (`name` matches folder) and is under 500 lines.
- [ ] Full offline test suite (`unittest discover -s tests -v`), including `tests/test_repo_security.py`, passes with 0 failures.
- [ ] `README.md` and `AGENTS.md` are updated if adding or modifying a skill.
