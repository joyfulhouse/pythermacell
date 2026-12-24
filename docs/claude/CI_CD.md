# CI/CD Pipeline Documentation

**Last Updated**: 2026-12-24

This document describes the Continuous Integration and Continuous Deployment (CI/CD) pipeline for the pythermacell project.

## Table of Contents

- [Overview](#overview)
- [Workflows](#workflows)
- [Environments](#environments)
- [Branch Protection](#branch-protection)
- [Publishing Process](#publishing-process)
- [Secrets Management](#secrets-management)

## Overview

The pythermacell project uses GitHub Actions for CI/CD with two separate workflows:

1. **CI Pipeline** (`ci.yml`) - Runs on every PR and push to main
2. **Publish Pipeline** (`publish.yml`) - Runs on GitHub releases

### Pipeline Philosophy

- **Fast feedback**: Linting and unit tests run on every commit
- **Safe merges**: Lint, unit tests and the package build are required before merging to main
- **Controlled releases**: Publishing requires manual GitHub release creation
- **Quality gates**: The version check, the package build and the unit tests must pass before anything is uploaded

## Workflows

### 1. CI Pipeline (`.github/workflows/ci.yml`)

**Triggers**:
- Pull requests to `main`
- Pushes to `main`
- Manual workflow dispatch

**Jobs**:

#### Lint Job
Runs code quality checks:
- Ruff linting (`ruff check`)
- Ruff formatting (`ruff format --check`)
- Mypy type checking (`mypy --strict`)

**Requirements**: Python 3.13

#### Test Job
Runs unit tests:
- Tests on Python 3.13 with protobuf 5, 6 and 7
- Coverage reporting to Codecov
- Minimum 90% coverage target

**Requirements**: Python 3.13

#### Build Package Job
- Checks that every file states the same version (`.github/scripts/check_release.py`)
- Builds the package, then installs and imports the wheel

**Requirements**: Python 3.13

#### Integration Test Job
Runs integration tests against the real Thermacell API and changes real hubs:
- Runs only when somebody starts the workflow by hand with `run_integration_tests` enabled
- Uses GitHub Secrets for credentials

**Requirements**:
- Python 3.13
- GitHub Secrets configured
- Environment: `integration-tests`

### 2. Publish Pipeline (`.github/workflows/publish.yml`)

**Triggers**:
- GitHub Release published
- Manual workflow dispatch (with environment selection)

**Jobs**:

#### Build Package
- Checks that `pyproject.toml`, `src/pythermacell/__init__.py` and `uv.lock`
  state the same version (`.github/scripts/check_release.py`)
- Refuses to publish to PyPI unless the workflow runs on the tag `v<version>`,
  also when it is started by hand
- Builds and checks the package, then runs the unit tests before anything is uploaded

CI runs the same version check and build on every PR.

Lint and type checks don't run here, and nothing checks that CI passed on the
tagged commit, so release only commits that are green on `main`.

#### Publish to TestPyPI
- Downloads the package from Build Package
- Publishes to https://test.pypi.org/
- Uses OIDC for authentication (no API tokens needed)

**Requirements**:
- Build Package successful
- Environment: `testpypi`

#### Publish to PyPI
- Downloads the package from Build Package
- Publishes to https://pypi.org/
- Uses OIDC for authentication

**Requirements**:
- Build Package successful (the TestPyPI upload runs at the same time and isn't a gate)
- Environment: `pypi` (it has no protection rules, so nobody is asked to approve)

## Environments

### integration-tests

**Protection Rules**: None. The job runs only when somebody starts the CI workflow
by hand with `run_integration_tests` enabled.

**Secrets**:
- `THERMACELL_USERNAME` - Thermacell account email
- `THERMACELL_PASSWORD` - Thermacell account password
- `THERMACELL_API_BASE_URL` - API base URL (https://api.iot.thermacell.com)

**Purpose**: Account access for the integration tests, which change real hubs.

### testpypi

**Protection Rules**: None

**Secrets**: None (uses OIDC)

**Purpose**: Test uploads. A release uploads here and to PyPI at the same time, so
this doesn't check the package before it reaches PyPI. To try an upload first, start
`publish.yml` by hand with `testpypi`.

**OIDC Configuration**:
1. Go to https://test.pypi.org/manage/account/publishing/
2. Add publisher: `joyfulhouse/pythermacell`
3. Workflow: `publish.yml`
4. Environment: `testpypi`

### pypi

**Protection Rules**: None, so publishing a GitHub release uploads to PyPI without
an approval. The tag check in `publish.yml` prevents mistakes, but a manual run
uses the workflow file of the chosen ref. To enforce the rule, limit deployments
to tags `v*` in the environment settings. Don't limit them to `main`: releases run
on the tag.

**Secrets**: None (uses OIDC)

**Purpose**: Production PyPI releases.

**OIDC Configuration**:
1. Go to https://pypi.org/manage/account/publishing/
2. Add publisher: `joyfulhouse/pythermacell`
3. Workflow: `publish.yml`
4. Environment: `pypi`

## Branch Protection

### Main Branch Protection Rules

Configure at: https://github.com/joyfulhouse/pythermacell/settings/branch_protection_rules

**Required Status Checks**:
- ✅ `CI Success` - all CI jobs, including Build Package
- ✅ `Lint & Type Check`
- ✅ `Unit Tests`

**Branch Rules**:
- ✅ Require status checks to pass before merging
- ✅ Require branches to be up to date before merging
- ✅ Rules also apply to administrators
- ❌ Allow force pushes: Disabled
- ❌ Allow deletions: Disabled

## Publishing Process

### 1. Prepare Release

```bash
# Update version
# Edit pyproject.toml and src/pythermacell/__init__.py, then run `uv lock`
__version__ = "0.2.0"

# Update CHANGELOG
# Edit CHANGELOG.md

# Commit changes
git add pyproject.toml src/pythermacell/__init__.py uv.lock CHANGELOG.md
git commit -m "chore: Bump version to 0.2.0"
```

Open a pull request and merge it when CI is green. Direct pushes to `main` are refused.

### 2. Create GitHub Release

1. Go to https://github.com/joyfulhouse/pythermacell/releases
2. Click "Draft a new release"
3. Click "Choose a tag"
4. Type new tag: `v0.2.0` (must start with `v`)
5. Click "Create new tag: v0.2.0 on publish"
6. Release title: `v0.2.0`
7. Description: Copy from CHANGELOG.md
8. Click "Publish release"

### 3. Automated Publishing

The publish workflow will automatically:

1. **Build Package**
   - Check that the tag matches the package version
   - Build the package and run the unit tests

2. **TestPyPI and PyPI** (at the same time)
   - Publish to https://test.pypi.org/project/pythermacell/
   - Publish to https://pypi.org/project/pythermacell/

### 4. Verify Release

```bash
# Test installation from TestPyPI
pip install --index-url https://test.pypi.org/simple/ pythermacell==0.2.0

# Test installation from PyPI
pip install pythermacell==0.2.0
```

## Secrets Management

The integration tests read their secrets from the `integration-tests` environment:
https://github.com/joyfulhouse/pythermacell/settings/environments

#### Current Secrets

| Secret | Environment | Description | Set Via |
|--------|-------------|-------------|---------|
| `THERMACELL_USERNAME` | integration-tests | Thermacell account email | GitHub CLI |
| `THERMACELL_PASSWORD` | integration-tests | Thermacell account password | GitHub CLI |
| `THERMACELL_API_BASE_URL` | integration-tests | API base URL | GitHub CLI |

#### Adding/Updating Secrets

Using GitHub CLI:

```bash
# Set secret
gh secret set THERMACELL_USERNAME \
  --body "your@email.com" \
  --env integration-tests \
  --repo joyfulhouse/pythermacell

# List secrets
gh secret list --env integration-tests --repo joyfulhouse/pythermacell

# Delete secret
gh secret delete THERMACELL_USERNAME --env integration-tests --repo joyfulhouse/pythermacell
```

Without `--env`, these commands use repository secrets, which every workflow job can read.

Using GitHub UI:
1. Go to Settings → Environments → `integration-tests`
2. Click "Add environment secret"
3. Name: `THERMACELL_USERNAME`
4. Value: `your@email.com`
5. Click "Add secret"

### Security Best Practices

1. **Never commit secrets** - Always use GitHub Secrets
2. **Rotate credentials** - Change passwords regularly
3. **Limit scope** - Use test account for integration tests
4. **Audit access** - Review secret access logs periodically
5. **Use OIDC** - PyPI publishing uses OIDC (no API tokens)

## Troubleshooting

### Integration Tests Failing

**Problem**: Integration tests fail with authentication error

**Solution**:
1. Verify secrets are set correctly
2. Check credentials work in browser
3. Ensure device is online and accessible
4. Check API rate limits

### PyPI Publishing Fails

**Problem**: OIDC authentication fails

**Solution**:
1. Verify OIDC publisher is configured on PyPI/TestPyPI
2. Ensure workflow name and environment name match exactly
3. Check environment protection rules allow deployment
4. Verify repository has OIDC write permissions

### Coverage Drops Below 90%

**Problem**: New code reduces coverage

**Solution**:
1. Add tests for new functionality
2. Use `pytest --cov-report=html` to identify gaps
3. Run `pytest --cov-report=term-missing` to see missing lines
4. Don't skip tests - improve coverage

### Branch Protection Prevents Merge

**Problem**: PR cannot merge despite passing tests

**Solution**:
1. Ensure all required checks are passing
2. Branch must be up-to-date with main
3. Check for merge conflicts

## Monitoring

### CI/CD Metrics

Monitor these metrics:
- ✅ **Success rate**: % of successful pipeline runs
- ⏱️ **Build time**: Time from commit to deploy
- 🐛 **Failure rate**: % of failed builds
- 📦 **Release frequency**: Releases per month

### Alerts

Set up alerts for:
- Integration test failures
- PyPI publishing failures
- Coverage drops
- Security vulnerabilities

## Future Improvements

Planned enhancements:
- [ ] Codecov integration for PR comments
- [ ] Automatic changelog generation
- [ ] Performance benchmarks in CI
- [ ] Security scanning (Dependabot, CodeQL)
- [ ] Docker image publishing
- [ ] Documentation deployment to GitHub Pages

## References

- [GitHub Actions Documentation](https://docs.github.com/en/actions)
- [PyPI Publishing with OIDC](https://docs.pypi.org/trusted-publishers/)
- [Branch Protection Rules](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches)
- [Codecov Documentation](https://docs.codecov.com/)

---

**Need help?** Open an issue or discussion at https://github.com/joyfulhouse/pythermacell
