# pacific-emis-teacher-registration
A standalone but integrated module of the Pacific EMIS designed to support online registration of teachers across the region.

## Development Setup

This project uses [uv](https://docs.astral.sh/uv/). Python is pinned in
`.python-version`; dependencies are declared in `pyproject.toml` and locked in
`uv.lock`.

```bash
uv sync                                # create .venv and install deps
uv run pre-commit install              # install the git hook (see Deployment below)
uv run python manage.py migrate
uv run python manage.py runserver
```

Configuration is read from `.env` (see existing keys for the database, EMIS API,
email, and OAuth settings). See **System Dependencies** below for the native
libraries WeasyPrint and the PostgreSQL driver require.

`EMIS_CONTEXT` names the deployment, and its parenthetical names the environment:
`KEMIS` is production, `KEMIS (Test)` or `KEMIS (Dev)` is not. On a deployed
non-production system such as `KEMIS (Test)` every page carries a red strip at the top
and the environment under the seal, and the tab title is prefixed with it, so no user
mistakes a test system for the real one. A developer environment (`Dev`, `Development`
or `Local`) carries no warning: only developers see it, and it is where the user
documentation screenshots are taken.

## Testing

Tests use [pytest](https://docs.pytest.org/) with pytest-django and run against
PostgreSQL, the same engine as production. Django creates a throwaway
`test_<PG_NAME>` database for each run and drops it afterwards, so the role in
`.env` needs the `CREATEDB` privilege (one-time, as a superuser):

```sql
ALTER ROLE pacemis_teacher_registration CREATEDB;
```

```bash
uv run pytest                                  # whole suite
uv run pytest core/tests/test_smoke.py         # one file
uv run pytest --cov --cov-report=term-missing  # with coverage
```

Tests needing WeasyPrint's native libraries carry the `pdf` marker and skip when
those are missing; `uv run pytest -m "not pdf"` leaves them out entirely. Known
bugs are pinned with strict `xfail` markers and listed in the plan document; once
a bug is fixed its test starts passing and the marker must be removed. Coverage
has a floor (`fail_under` in `pyproject.toml`) that the run enforces.

Tests load `pacemis_teacher_registration/settings_test.py`, which reads `.env`
and then overrides email, uploads, the EMIS API and password hashing so no test
can reach the outside world. Tests live in each app's `tests/` package.

A pre-push hook (`.pre-commit-config.yaml`, installed by `uv run pre-commit
install`) runs the quality gate once before every `git push`: Django system
checks, a migration drift check, and the full suite with the coverage floor.
A failing gate aborts the push. Run the three commands by hand at any time:

```bash
uv run python manage.py check
uv run python manage.py makemigrations --check --dry-run
uv run pytest --cov
```

The plan and phases are in
[docs/plans/comprehensive-test-suite.md](docs/plans/comprehensive-test-suite.md).

## Deployment: `requirements.txt`

The production Ansible playbook installs dependencies with `pip install -r requirements.txt`, so a committed `requirements.txt` must stay in sync with `uv.lock`.

A pre-commit hook (`.pre-commit-config.yaml`) regenerates `requirements.txt` automatically whenever `pyproject.toml` or `uv.lock` is staged. Run `uv run pre-commit install` once after cloning to activate it. If the hook updates the file, the commit aborts — `git add requirements.txt` and recommit.

To regenerate manually:

```bash
uv export --format requirements-txt --no-hashes --no-emit-project --no-dev -o requirements.txt
```

Do not hand-edit `requirements.txt`; edit `pyproject.toml` and run `uv lock` (or `uv add` / `uv remove`) instead.

## Access Control Architecture

This application uses a two-layer access control system that combines profile-based roles with group-based permissions.

### User Profiles

Users must have one of the following profiles:

- **SchoolStaff**: School-level users (teachers, principals, school administrators)
- **SystemUser**: System-level users (MOE officials, consultants, data analysts)

### Permission Groups

Access is controlled through Django groups. Users must be assigned to at least one group:

#### School-Level Groups (for SchoolStaff)
- **Admins**: System-wide full access to all data and functionality
- **School Admins**: Can manage staff and students at their assigned school(s)
- **Teachers**: Can create and edit students at their assigned school(s)
- **School Staff**: Read-only access to data at their assigned school(s)

#### System-Level Groups (for SystemUser)
- **System Admins**: System-wide full access (for MOE officials)
- **System Staff**: System-wide read-only access (for consultants, analysts)

### How Access Control Works

**Layer 1: App-Level Access**
- User must be authenticated
- User must have a profile (SchoolStaff OR SystemUser)
- User must belong to at least one group
- Enforced by `@require_app_access` decorator on all views

**Layer 2: Row-Level Access**
- Data filtered based on user's school assignments
- SchoolStaff see only data from their assigned schools
- SystemUser and Admins see all data
- Enforced by permission functions in `teacher_registration.permissions`

**Self-service profile (`/core/profile/`)**
- Any signed-in user with a profile can edit their *own* first and last name;
  SystemUsers can also edit their organization and position title, and members
  of the **Registration Signatories** group can draw or upload the signature
  printed on registration certificates.
- The page is reached from the name/email link in the header. It only ever
  acts on the requesting user, needs no group, and never exposes groups,
  email, username or account flags; those stay with administrators.

### New User Workflow

1. User signs in with Google OAuth → Django User account created
2. User sees "no permissions" page
3. Administrator goes to Django admin → Users section
4. Administrator filters by "No role assigned"
5. Administrator creates SchoolStaff or SystemUser profile
6. Administrator assigns user to appropriate group(s)
7. User can now access the system with correct permissions

### Group Permissions Matrix

| Group | Profile | Scope | Create | Edit | Delete | View |
|-------|---------|-------|--------|------|--------|------|
| **Admins** | SchoolStaff | System-wide | ✓ | ✓ | ✓ | ✓ |
| **School Admins** | SchoolStaff | Their schools | ✓ | ✓ | ✗ | ✓ |
| **Teachers** | SchoolStaff | Their schools | ✓ | ✓ | ✗ | ✓ |
| **School Staff** | SchoolStaff | Their schools | ✗ | ✗ | ✗ | ✓ |
| **System Admins** | SystemUser | System-wide | ✓ | ✓ | ✓ | ✓ |
| **System Staff** | SystemUser | System-wide | ✗ | ✗ | ✗ | ✓ |

## KEMIS Data Feed

Central KEMIS (the pineapples repository) pulls summary figures, the registered-teacher
list, the workflow change log and record activity from this application through a
read-only JSON API under `/api/warehouse/`. The data comes from a `warehouse` schema of
PostgreSQL views created by a migration; `core/warehouse.py` reads them and the same figures
drive the Teacher Registration Summary report and the dashboard. The full contract and the
consumer-side plan are in `docs/plans/kemis-data-feed.md`.

Every request needs a bearer key:

```bash
curl -H "Authorization: Bearer <key>" https://<host>/api/warehouse/version
curl -H "Authorization: Bearer <key>" "https://<host>/api/warehouse/teacherregistration/current?format=csv"
```

| Endpoint | Returns |
|---|---|
| `version` | freshness probe: `last_change_at` and headline counts |
| `teacherregistration/summary` | the report and dashboard figures as one object |
| `teacherregistration/monthly` | one row per calendar month: submitted, approved, rejected, granted, expiring |
| `teacherregistration/current` | one row per registered teacher (approved or expired) |
| `teacherregistration/events?after_id=&limit=` | registration workflow change log, cursor on `id` |
| `teacherregistration/activity?since=&limit=` | who created or last updated each audited record |

List endpoints accept `?format=csv`. The feed carries no names, national IDs or birth dates
of teachers; acting users appear by display name only.

Keys are configured in `.env` as `WAREHOUSE_API_KEYS`, comma-separated so a key can be
rotated by adding the new one before removing the old. Leave it empty to switch the feed
off (every request then gets `401`). Generate a key with `openssl rand -hex 32` and give
it to the KEMIS administrator, who stores it in the pineapples `web.config`, never in
`sysParams` (that table is exported to browser clients).

```
WAREHOUSE_API_KEYS=<production-key>
```

## System Dependencies

Beyond Python packages (declared in `pyproject.toml`, locked in `uv.lock`, installed via `uv sync`), this application requires system-level libraries.

### Debian / Ubuntu

```bash
# WeasyPrint — PDF report generation (requires GTK/Pango rendering libraries)
sudo apt install libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz0b libfontconfig1

# PostgreSQL client library (needed by psycopg2)
sudo apt install libpq-dev
```

### Windows

- **GTK3 Runtime** — required by WeasyPrint. Download and install from the [WeasyPrint documentation](https://doc.courtbouillon.org/weasyprint/stable/first_steps.html#windows).
- **PostgreSQL** — `libpq` is bundled with the PostgreSQL installer or available via `psycopg2-binary`.

## Management Commands

### `seed_groups`

Creates or updates the six application permission groups (`Admins`, `School Admins`, `School Staff`, `System Admins`, `System Staff`, `Teachers`) and assigns their Django model permissions. Safe to re-run; use `--reset` to clear existing permissions before re-assigning.

**Usage**:

```bash
python manage.py seed_groups [--reset]
```

### `export_group_permissions`

Developer utility that reads current group/permission assignments from the database and prints them as Python code that can be pasted into `seed_groups.py`. Useful after modifying permissions in the admin to keep the seed command in sync.

**Usage**:

```bash
python manage.py export_group_permissions [--format dict|list]
```

- `dict` (default): generates a `groups_config` dict ready to drop into `seed_groups.py`
- `list`: prints a human-readable bullet-point list for review

### `emis_sync_lookups`

Calls the external EMIS API endpoint and upserts 17 categories of lookup data into local database tables: schools, class levels, job titles, warehouse years, subjects, teacher qualifications, marital statuses, islands, teacher statuses, teacher registration statuses, education levels, teacher link types, genders, PD focuses, PD formats, PD types, and nationalities. All upserts run inside a single database transaction.

**Usage**:

```bash
python manage.py emis_sync_lookups
```

### `check_expired_registrations`

Finds approved teachers whose `registration_valid_until` date has passed and transitions them to expired status. For each expired teacher it:

1. Sets `registration_application_status` to `"expired"`
2. Sets `registration_status` to the "Expired" `EmisTeacherRegistrationStatus` lookup
3. Creates a `RegistrationChangeLog` audit entry
4. Sends an email notification to the teacher

**Prerequisites**: An `EmisTeacherRegistrationStatus` record with "expired" in its label must exist (synced from EMIS via `emis_sync_lookups`).

**Usage**:

```bash
python manage.py check_expired_registrations
```

**Scheduling with cron (Linux/macOS)**:

Run daily at midnight:

```
0 0 * * * cd /path/to/project && uv run python manage.py check_expired_registrations >> /var/log/teacher-reg-expiry.log 2>&1
```

**Scheduling with Task Scheduler (Windows)**:

1. Open Task Scheduler and create a new task
2. Set the trigger to run daily at the desired time
3. Set the action to **Start a program**:
   - **Program**: `uv`
   - **Arguments**: `run python manage.py check_expired_registrations`
   - **Start in**: `C:\path\to\project`
