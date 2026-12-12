"""Permanent automated repository security, privacy, and skill-hygiene test suite.

Runs as part of `python -m unittest discover -s tests -v` locally and in CI.
Fails immediately if any publishable or git-tracked file contains private keys,
real JWT tokens, non-placeholder App/Key/Bundle IDs, hardcoded local OS paths,
forbidden secret/data files, invalid SKILL.md frontmatter, or a script defaulting
to `allow_mutations=True`.
"""

from __future__ import annotations

import ast
import re
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

IGNORED_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "data",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        "build",
        ".vscode",
        ".idea",
    }
)

FORBIDDEN_SECRET_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".p8",
        ".pem",
        ".key",
        ".p12",
        ".cer",
        ".mobileprovision",
    }
)

APPROVED_PLACEHOLDER_APP_IDS: frozenset[str] = frozenset(
    {
        "123",
        "1234567890",
        "0000000000",
        "9999999999",
    }
)

APPROVED_PLACEHOLDER_KEY_IDS: frozenset[str] = frozenset(
    {
        "XXXXXXXXXX",
        "TESTKEY123",
        "YOURKEYID1",
    }
)

APPROVED_PLACEHOLDER_ISSUER_IDS: frozenset[str] = frozenset(
    {
        "00000000-0000-0000-0000-000000000000",
        "11111111-2222-3333-4444-555555555555",
    }
)

APPROVED_PLACEHOLDER_VENDOR_NUMBERS: frozenset[str] = frozenset(
    {
        "00000000",
        "00001234",
        "12345678",
    }
)

EXPECTED_SKILLS: frozenset[str] = frozenset(
    {
        "asc-subscription-pricing",
        "asc-asset-library",
        "asc-aso-metadata",
        "asc-customer-reviews",
        "asc-analytics-reports",
        "asc-offers-and-retention",
    }
)

# Constructed dynamically so this test module never triggers its own scanners.
PEM_KEY_RE = re.compile(r"-----" + r"BEGIN (?:EC |RSA |OPENSSH )?PRIVATE KEY-----")
REAL_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")
AUTHKEY_FILENAME_RE = re.compile(r"\bAuthKey_([A-Za-z0-9]+)\.p8\b")
APP_URL_ID_RE = re.compile(r"/v1/apps/(\d+)")
BUNDLE_ID_RE = re.compile(r"\bcom\.[a-z0-9_-]+\.[a-z0-9_.-]+\b", re.IGNORECASE)
ENV_ASSIGN_RE = re.compile(
    r"\b(ASC_ISSUER_ID|ASC_KEY_ID|ASC_BUNDLE_ID|ASC_VENDOR_NUMBER)\s*=\s*([^\s'\"`#]+)"
)
LOCAL_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("windows_users_path", re.compile(r"C:" + r"[\\/]Users[\\/]", re.IGNORECASE)),
    ("macos_users_path", re.compile(r"(?<![A-Za-z0-9_])/" + r"Users/[A-Za-z0-9._-]+")),
    ("onedrive_docs_path", re.compile(r"OneDrive" + r"[\\/]Documents", re.IGNORECASE)),
)


def _is_forbidden_secret_file(rel: Path) -> bool:
    name = rel.name
    if name == ".env" or (name.startswith(".env.") and name != ".env.example"):
        return True
    if rel.suffix.lower() in FORBIDDEN_SECRET_EXTENSIONS:
        return True
    if rel.parts and rel.parts[0] == "data":
        return True
    return False


def _iter_publishable_files() -> list[Path]:
    """Iterate all non-ignored publishable files in the repository."""
    files: list[Path] = []
    for path in sorted(REPO_ROOT.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(REPO_ROOT)
        if any(part in IGNORED_DIR_NAMES for part in rel.parts):
            continue
        if _is_forbidden_secret_file(rel):
            continue
        files.append(path)
    return files


def _read_local_env_secrets_silent() -> list[tuple[str, str]]:
    """If a local `.env` exists (never in CI), read non-placeholder secrets in memory only."""
    env_file = REPO_ROOT / ".env"
    if not env_file.is_file():
        return []

    secrets: list[tuple[str, str]] = []
    for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, raw_val = stripped.split("=", 1)
        key = key.strip()
        val = raw_val.strip().strip('"').strip("'")
        if not val or len(val) < 6:
            continue
        if key == "ASC_ISSUER_ID" and val not in APPROVED_PLACEHOLDER_ISSUER_IDS:
            secrets.append((key, val))
        elif key == "ASC_KEY_ID" and val not in APPROVED_PLACEHOLDER_KEY_IDS:
            secrets.append((key, val))
        elif key == "ASC_BUNDLE_ID" and not val.lower().startswith("com.example."):
            secrets.append((key, val))
        elif key == "ASC_VENDOR_NUMBER" and val not in APPROVED_PLACEHOLDER_VENDOR_NUMBERS:
            secrets.append((key, val))
        elif key == "ASC_KEY_PATH":
            stem = Path(val).name
            m = AUTHKEY_FILENAME_RE.search(stem)
            if m and m.group(1) not in APPROVED_PLACEHOLDER_KEY_IDS:
                secrets.append((key, stem))
    return secrets


class TestRepositorySecurityAndPrivacy(unittest.TestCase):
    """Permanent automated security & privacy guardrails for open-source publication."""

    def test_gitignore_covers_all_required_secret_and_runtime_patterns(self) -> None:
        gitignore_path = REPO_ROOT / ".gitignore"
        self.assertTrue(gitignore_path.is_file(), ".gitignore must exist at repository root")
        lines = {
            line.strip()
            for line in gitignore_path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        }
        required_entries = {
            ".env",
            ".env.*",
            "!.env.example",
            "*.p8",
            "*.pem",
            "*.key",
            "*.p12",
            "*.cer",
            "*.mobileprovision",
            "AuthKey_*.p8",
            "data/",
            ".venv/",
            "__pycache__/",
        }
        missing = required_entries - lines
        self.assertEqual(missing, set(), f".gitignore missing required entries: {sorted(missing)}")

    def test_no_forbidden_tracked_files_in_git_index(self) -> None:
        if not (REPO_ROOT / ".git").exists():
            return
        proc = subprocess.run(
            ["git", "ls-files"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=True,
        )
        violations: list[str] = []
        for raw_rel in proc.stdout.splitlines():
            rel = Path(raw_rel.strip())
            if _is_forbidden_secret_file(rel):
                violations.append(raw_rel.strip())
        self.assertEqual(
            violations,
            [],
            f"Forbidden secret or data files are tracked in git index: {violations}",
        )

    def test_no_private_keys_jwts_or_real_p8_filenames(self) -> None:
        findings: list[str] = []
        for path in _iter_publishable_files():
            rel = str(path.relative_to(REPO_ROOT))
            text = path.read_text(encoding="utf-8", errors="ignore")
            if PEM_KEY_RE.search(text):
                findings.append(f"{rel}: contains PEM private key header")
            if REAL_JWT_RE.search(text):
                findings.append(f"{rel}: contains hardcoded 3-segment JWT token")
            for match in AUTHKEY_FILENAME_RE.finditer(text):
                key_id = match.group(1)
                if key_id not in APPROVED_PLACEHOLDER_KEY_IDS:
                    findings.append(f"{rel}: non-placeholder AuthKey filename detected")
        self.assertEqual(findings, [], f"Secret findings detected:\n" + "\n".join(findings))

    def test_no_local_paths_or_non_placeholder_identifiers(self) -> None:
        findings: list[str] = []
        local_env_secrets = _read_local_env_secrets_silent()

        for path in _iter_publishable_files():
            rel = str(path.relative_to(REPO_ROOT))
            text = path.read_text(encoding="utf-8", errors="ignore")

            for label, regex in LOCAL_PATH_PATTERNS:
                if regex.search(text):
                    findings.append(f"{rel}: contains hardcoded local path ({label})")

            for match in APP_URL_ID_RE.finditer(text):
                app_id = match.group(1)
                if app_id not in APPROVED_PLACEHOLDER_APP_IDS:
                    findings.append(f"{rel}: non-placeholder numeric App ID in URL")

            for match in BUNDLE_ID_RE.finditer(text):
                bundle_id = match.group(0).lower()
                if not bundle_id.startswith("com.example."):
                    findings.append(f"{rel}: non-placeholder bundle ID ({bundle_id})")

            for match in ENV_ASSIGN_RE.finditer(text):
                var_name, val = match.group(1), match.group(2)
                if val.startswith("<") and val.endswith(">"):
                    continue
                if var_name == "ASC_ISSUER_ID" and val not in APPROVED_PLACEHOLDER_ISSUER_IDS:
                    findings.append(f"{rel}: non-placeholder ASC_ISSUER_ID assignment")
                elif var_name == "ASC_KEY_ID" and val not in APPROVED_PLACEHOLDER_KEY_IDS:
                    findings.append(f"{rel}: non-placeholder ASC_KEY_ID assignment")
                elif var_name == "ASC_BUNDLE_ID" and not val.lower().startswith("com.example."):
                    findings.append(f"{rel}: non-placeholder ASC_BUNDLE_ID assignment")
                elif var_name == "ASC_VENDOR_NUMBER" and val not in APPROVED_PLACEHOLDER_VENDOR_NUMBERS:
                    findings.append(f"{rel}: non-placeholder ASC_VENDOR_NUMBER assignment")

            # Silent local-only safeguard: confirm no value from local `.env` leaked into any repo file.
            for secret_key, secret_val in local_env_secrets:
                if secret_val in text:
                    findings.append(f"{rel}: contains live value from local .env ({secret_key})")

        self.assertEqual(findings, [], "Privacy/identifier findings detected:\n" + "\n".join(findings))

    def test_all_skills_have_valid_skill_md_frontmatter_and_line_limits(self) -> None:
        skills_root = REPO_ROOT / ".agents" / "skills"
        self.assertTrue(skills_root.is_dir(), ".agents/skills directory must exist")

        skill_dirs = sorted([d for d in skills_root.iterdir() if d.is_dir()], key=lambda p: p.name)
        found_names = {d.name for d in skill_dirs}
        self.assertTrue(
            EXPECTED_SKILLS.issubset(found_names),
            f"Missing expected skills: {sorted(EXPECTED_SKILLS - found_names)}",
        )

        for skill_dir in skill_dirs:
            skill_md = skill_dir / "SKILL.md"
            self.assertTrue(skill_md.is_file(), f"Missing SKILL.md in {skill_dir.name}")
            content = skill_md.read_text(encoding="utf-8")
            lines = content.splitlines()
            self.assertLess(
                len(lines),
                500,
                f"{skill_dir.name}/SKILL.md exceeds 500-line limit ({len(lines)} lines)",
            )
            self.assertTrue(
                lines and lines[0].strip() == "---",
                f"{skill_dir.name}/SKILL.md must start with YAML frontmatter '---'",
            )
            try:
                end_idx = lines.index("---", 1)
            except ValueError as exc:
                raise AssertionError(
                    f"{skill_dir.name}/SKILL.md is missing closing YAML frontmatter '---'"
                ) from exc

            frontmatter_lines = lines[1:end_idx]
            fm_map: dict[str, str] = {}
            for line in frontmatter_lines:
                if ":" in line:
                    k, v = line.split(":", 1)
                    fm_map[k.strip()] = v.strip()

            self.assertEqual(
                fm_map.get("name"),
                skill_dir.name,
                f"{skill_dir.name}/SKILL.md frontmatter 'name' must match directory name",
            )
            self.assertTrue(
                bool(fm_map.get("description")),
                f"{skill_dir.name}/SKILL.md frontmatter must have a non-empty 'description'",
            )

    def test_no_script_defaults_to_allow_mutations_true(self) -> None:
        python_files: list[Path] = [REPO_ROOT / "core" / "asc_client.py"]
        python_files.extend(sorted((REPO_ROOT / ".agents" / "skills").glob("*/scripts/*.py")))
        self.assertGreaterEqual(len(python_files), 15)

        violations: list[str] = []
        asc_init_checked = False
        asc_from_env_checked = False

        for py_path in python_files:
            rel = str(py_path.relative_to(REPO_ROOT))
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=rel)

            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    # Check keyword-only defaults
                    for arg, default in zip(node.args.kwonlyargs, node.args.kw_defaults):
                        if arg.arg == "allow_mutations" and isinstance(default, ast.Constant):
                            if default.value is True:
                                violations.append(
                                    f"{rel}:{node.lineno}: {node.name}() defaults allow_mutations=True"
                                )
                            if py_path.name == "asc_client.py" and node.name == "__init__":
                                asc_init_checked = default.value is False
                            if py_path.name == "asc_client.py" and node.name == "from_env":
                                asc_from_env_checked = default.value is False

                    # Check positional/keyword defaults
                    pos_args = node.args.args
                    pos_defaults = node.args.defaults
                    offset = len(pos_args) - len(pos_defaults)
                    for idx, default in enumerate(pos_defaults):
                        arg = pos_args[offset + idx]
                        if arg.arg == "allow_mutations" and isinstance(default, ast.Constant):
                            if default.value is True:
                                violations.append(
                                    f"{rel}:{node.lineno}: {node.name}() defaults allow_mutations=True"
                                )

                # In skill scripts, never hardcode allow_mutations=True in ASCClient(...) / from_env(...)
                if py_path.name != "asc_client.py" and isinstance(node, ast.Call):
                    func_name = ""
                    if isinstance(node.func, ast.Name):
                        func_name = node.func.id
                    elif isinstance(node.func, ast.Attribute):
                        func_name = node.func.attr
                    if func_name in ("ASCClient", "from_env"):
                        for kw in node.keywords:
                            if (
                                kw.arg == "allow_mutations"
                                and isinstance(kw.value, ast.Constant)
                                and kw.value.value is True
                            ):
                                violations.append(
                                    f"{rel}:{node.lineno}: hardcoded allow_mutations=True in {func_name}()"
                                )

        self.assertTrue(asc_init_checked, "ASCClient.__init__ must default allow_mutations=False")
        self.assertTrue(asc_from_env_checked, "ASCClient.from_env must default allow_mutations=False")
        self.assertEqual(violations, [], "Read-only default violations:\n" + "\n".join(violations))


if __name__ == "__main__":
    unittest.main()
