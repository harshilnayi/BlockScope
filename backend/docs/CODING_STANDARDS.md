# BlockScope Coding Standards

## Python Style

- PEP 8. CI runs flake8 and bandit with the options in
  `.github/workflows/ci.yml`. black and isort are configured in
  `pyproject.toml` and `.pre-commit-config.yaml` for local use; CI does not
  run them.
- Type hints on all functions
- Docstrings on all classes + public methods

## Naming

- Classes: PascalCase (Finding, VulnerabilityRule)
- Functions: snake_case (detect_reentrancy)
- Constants: UPPER_SNAKE_CASE (CRITICAL_SEVERITY)

## Testing

- Test files: test\_<module>.py
- Test functions: test\_<feature>
- Minimum 80% line coverage of `backend/app` and `backend/analysis`; the test
  run fails below that

## Commits

- Pull requests are squash-merged; the pull request title becomes the commit
  on `main`
- Title format: type: description, with an optional scope
- Example: feat(analysis): add reentrancy detector
- Types: feat, fix, docs, style, refactor, test, chore
