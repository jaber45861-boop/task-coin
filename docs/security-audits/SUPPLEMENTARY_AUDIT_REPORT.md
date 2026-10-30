# Supplementary Security Audit: Alternative Authorization Paths
Based on Previous Audit Finding: _task_owner_only() Prioritizes creator over advertiser

## 1. Alternative Authorization Paths Search

### Search Results Summary:

**`creator_user_id` search results:**
- Found in `task_routes.py:1470-1481` (`_get_task_creator_user_id`)
- Found in `task_routes.py:1546` (`_task_owner_only` uses creator first)
- Found in `kilo/worktrees/*/task_routes.py:1470,1546` (same patterns in worktrees)
- Found in `debug_task4.py, debug_task5.py` (test/debug files)
- Found in `test_owner_controls_diagnostic.py:107` (test fixture)
- Found in `manual_task.py:182, referral_task.py:198` (manual task data parsing)

**`advertiser_id` search results:**
- Found in `db.py:2448-2462` (`get_task_advertiser`)
- Found in `task_routes.py:1496-1502` (`_task_advertiser_id_from_conn`)
- Found in `task_routes.py:1649,1650` (`update_owned_task` uses advertiser fallback)
- Found in `task_routes.py:1776-1783` (`resume_owned_task` balance check)
- Found in `test_owner_controls_diagnostic.py:37` (ADVERTISER = 7101)

**`approver.telegram_user_id` search results:**
- Found in `task_routes.py:1451-1467` (`_task_creator_id_from_task_data`)
- Found in `task_routes.py:1053,1069` (claims authorization comments)
- Found in `manual_task.py:510-512` (manual proof authorization)
- Found in `referral_task.py:476-478` (referral authorization)
- Found in `test_manual_review.py:15-17` (test coverage)
- Found in `test_task_routes_orig.py:315-316,420-421` (test coverage)

**Other Patterns:**
- `get_task_creator`: `task_routes.py:1470-1481`
- No `is_task_owner` function found (confirmed)
- No `can_edit_task` or `can_manage_task` functions found
- `delete_task`: `db.py:2408,2808,2812` (3 definitions), `admin_control.py` callbacks
- `update_task`: `db.py` + `admin_control.py:2382,2432,2360,2497`
- `pause_task`/`resume_task`: `task_routes.py:1719-1809`, `admin_control.py` callbacks, `db.py:2808,2812,2819,2821`
## 2. Task Management Operations and Authorization Mechanisms

### API Routes (task_routes.py):

**1. `PATCH /api/tasks/<task_id>/owner` (update_owned_task)**
- Line 1592: `task, err = _task_owner_only(task_id, user_id)`
- Ownership check: creator FIRST, then advertiser FALLBACK
- Docstring says "only the task's advertiser may edit"
- **VIOLATION**: Creator can edit even when not advertiser
- Financial guards exist (balance check for reward changes) but use advertiser_id correctly
- Lines 1644-1651: After creator check passes, advertiser check runs only if creator_id is None

**2. `POST /api/tasks/<task_id>/pause` (pause_owned_task)**
- Line 1731: `task, err = _task_owner_only(task_id, user_id)`
- Comments say "Only the advertiser may pause"
- **VIOLATION**: Creator can pause
- Direct SQL UPDATE at line 1744: `UPDATE tasks SET paused = ? WHERE id = ?`
- No additional ownership check after _task_owner_only

**3. `POST /api/tasks/<task_id>/resume` (resume_owned_task)**
- Line 1767: `task, err = _task_owner_only(task_id, user_id)`
- Has balance guard using `_funding_cost_units` and `task_funding.advertiser_id`
- **VIOLATION**: Creator can resume (ownership check wrong)
- Line 1776-1783: Balance check correctly uses advertiser_id

**4. `POST /api/tasks/<task_id>/archive` (archive_owned_task)**
- Line 1827: `task, err = _task_owner_only(task_id, user_id)`
- Comments say "Only the advertiser may archive"
- **VIOLATION**: Creator can archive
- Direct SQL UPDATE at line 1849: `UPDATE tasks SET archived_at = CURRENT_TIMESTAMP WHERE id = ?`
- Confirmation required at line 1834: `body.get("confirm") is not True`

### Admin Panel (admin_control.py):

**5. Admin `pause` callback** (`tasks:pause:task_id`)
- No ownership verification beyond admin authorization
- Admin must be authenticated via `_authorize_actor` or `_authorize_command`
- Re-reads task state via `db.get_task(task_id)`
- Calls `db.pause_task(task_id)`
- **RISK**: Non-admin users cannot access this path (admin gate first), but admins can pause any task regardless of ownership

**6. Admin `resume` callback** (`tasks:resume:task_id`)
- Same pattern as pause - admin authorization only
- Calls `db.resume_task(task_id)`
- **RISK**: Admins can resume any task

**7. Admin `archive` callback** (`tasks:archive:task_id` / `tasks:confirm:archive:task_id`)
- Two-step: press archive button → confirmation keyboard → confirm archive
- Re-reads task state to check staleness
- Calls `db.archive_task(task_id)`
- **RISK**: Admins can archive any task

**8. Admin `delete` callback** (`tasks:delete:task_id` / `tasks:confirm:delete:task_id`)
- Two-step confirmation model
- Calls `db.delete_task(task_id, force=True)`
- **CRITICAL**: `db.delete_task` "ALWAYS blocks deletion — force=True cannot bypass them."
- **RISK**: Even admins cannot force-delete tasks with dependencies

**9. Admin `edit` callback** (`tasks:edit:task_id`)
- Opens edit menu, not direct mutation
- Leads to field editing flow via `tasks:field:{field}:{task_id}`
- Does not perform direct SQL writes

**10. Admin field edit** (`tasks:field:{field}:{task_id}` then `tasks:confirm`)
- Collects new field value, then calls `db.update_task(task_id, **kwargs)`
- **RISK**: Admin can edit any task's title/description via this path

### Database Functions (db.py):

**11. `db.pause_task(task_id)`** (line 2808-2813)
- **NO ownership verification** - pure SQL UPDATE
- Assumes caller has already verified ownership
- Returns True if task existed and was updated

**12. `db.resume_task(task_id)`** (line 2819-2823)
- **NO ownership verification** - pure SQL UPDATE
- Same assumption as pause_task

**13. `db.archive_task(task_id)`** (line 2399-2401, 2741)
- Soft-archive: sets `archived_at = CURRENT_TIMESTAMP`
- **NO ownership verification** - pure SQL UPDATE

**14. `db.delete_task(task_id, force=False)`** (line 2408, 2808+)
- "ALWAYS block deletion — force=True cannot bypass them."
- Keeps claims, cycles, funding rows and financial ledger entries intact
- **NO ownership verification** - pure SQL UPDATE with dependency checks
- **SAFETY**: Even admins cannot force-delete tasks with dependencies
## 3. Pathways Bypassing _task_owner_only()

### Confirmed Bypass Paths:

**A. Admin Panel Pathways**
- All admin panel operations (pause, resume, archive, delete, edit) require admin authorization (`config.is_admin`)
- Admin can operate on **any** task, regardless of `task_funding.advertiser_id`
- This is **intentional** — admins have separate privileges
- **BUT**: If admin credentials are compromised, any task can be managed
- **Not a policy violation per se**, but a credential compromise risk

**B. Direct Database Access**
- `db.pause_task()`, `db.resume_task()`, `db.archive_task()`, `db.delete_task()`
- All are pure SQL UPDATE/DELETE operations
- No ownership verification in the functions themselves
- **RISK**: Any code path with database access can mutate tasks
- **Mitigation**: Database access should be restricted; all user-facing operations go through API routes

**C. Mini App API Without Proper Ownership**
- The four API routes (`update_owned_task`, `pause_owned_task`, `resume_owned_task`, `archive_owned_task`)
- All use `_task_owner_only()` which has wrong priority
- **This is the MAIN VIOLATION** identified in the previous audit

**D. Background/Scheduled Jobs** - Need examination
- The codebase has various service files; need to check if any mutate tasks without ownership verification
- `deposit_proof_admin.py`, `payment_method_admin.py`, `rate_admin.py` — likely financial/administrative, not task ownership

**E. Task Creation Service** (`task_creation.py`, `create_task_from_spec`)
- Creates new tasks with `funding_advertiser_id` parameter
- **CORRECT**: Establishes `task_funding.advertiser_id` at creation time
- **Policy-compliant**: New tasks correctly establish advertiser as owner

### Not Bypassing (Correctly Protected):

**F. Mini App Start/Submit Operations**
- `POST /api/tasks/<task_id>/start` — no ownership required (any authenticated user can start available tasks)
- `POST /api/tasks/<task_id>/submit` — goes through verifier pipeline, approval by `approver.telegram_user_id`
- These are **not** ownership operations; they're task lifecycle operations

**G. Claim/Decision Endpoints**
- `GET /api/tasks/<task_id>/claims` — requires `task_data.approver.telegram_user_id` match
- `POST /claims/{sid}/decision` — approve/reject by verified buyer identity
- These grant **review-only** permission, not ownership
## 5. Internal Services and Functions Analysis

### Services That DON'T Trust creator_user_id Alone:

**A. Manual Proof Review Services** (`manual_proof_inbox.py`, `manual_task.py`, `referral_task.py`)
- All explicitly state: "Authorization comes from the server-side task definition (`task_data.approver.telegram_user_id`) compared against the caller's verified identity — never from request bodies, never an admin fallback, never 'any authenticated user'."
- **ALIGNED with policy**: Approver can only review, not own

**B. Claim Decision Endpoints** (`task_routes.py:1049-1077` `list_claims`)
- Requires `user_id != approver_id → 403`
- **ALIGNED with policy**: Review-only

**C. Admin System** (`admin_control.py`)
- Uses `config.is_admin` choke-point + `_authorize_command` / `_authorize_actor`
- Admins have blanket authority over all tasks
- **Not aligned with task ownership policy**, but **intentional separate privilege model**

### Services That MAY Have Issues:

**D. Background/Scheduled Jobs** - Need to examine
- The codebase has various service files; need to check if any mutate tasks without ownership verification
- `deposit_proof_admin.py`, `payment_method_admin.py`, `rate_admin.py` — likely financial/administrative, not task ownership

**E. Task Creation Service** (`task_creation.py`, `create_task_from_spec`)
- Creates new tasks with `funding_advertiser_id` parameter
- **CORRECT**: Establishes `task_funding.advertiser_id` at creation time
- **Policy-compliant**: New tasks correctly establish advertiser as owner
## 7. Test Coverage Analysis

### Tests That Currently Pass (Reflect Current Behavior, Not Policy Compliance):

**A. `test_is_owner_true_for_task_creator`** (test_task_routes.py:298-333)
- Creates funded task with `approver_id=USER_A, funding_advertiser_id=USER_A`
- Verifies `is_owner` is TRUE when `user_id matches task_funding.advertiser_id`
- **Status**: ✅ Confirms advertiser_id is source of truth for `is_owner`
- **Policy alignment**: ✅ Correct

**B. `test_unfunded_task_has_no_ownership_row_at_all`** (test_owner_controls_diagnostic.py:184-186)
- Creates unfunded task, verifies no funding row exists
- **Status**: ✅ Confirms no funding = no advertiser row
- **Policy alignment**: ✅ Partially (depends on unfunded task policy)

**C. Manual review tests** (test_manual_review.py:15-17)
- Authorization comes ONLY from `task_data.approver.telegram_user_id` vs initData
- **Status**: ✅ Confirms review-only permission for approver
- **Policy alignment**: ✅ Correct

**D. `test_creator_can_pause_resume_archive_when_identity_valid`** (test_task_routes_orig.py:419-421)
- Creator can update when `task_data.approver.telegram_user_id` is valid
- **Status**: ⚠️ Tests current behavior, **not** policy compliance
- **Policy alignment**: ❌ Reflects current (policy-violating) behavior

### Tests Needed But Not Executed (Per Audit Constraints):

**E. Creator ≠ Advertiser cannot manage task**
- Should fail under correct policy (advertiser first)
- Not tested because current code allows it

**F. Unfunded task has no owner**
- Should return 403 for all management operations (per Option A recommendation)
- Not tested

**G. Admin operations independent of task ownership**
- Should confirm admin system not affected by task ownership policy
- Already confirmed in previous audit

**H. All API routes re-verify ownership**
- `start`, `submit`, `claims` endpoints should be checked
- Most already have correct authorization (review-only for approver)

### Missing Test Coverage:

**I. API routes that lack ownership verification**
- Admin panel routes (but these are admin-gated, not ownership-gated)
- Background jobs (need examination)

**J. Callback security after policy fix**
- If `_task_owner_only()` fixed, verify callbacks still work correctly
- Not tested (can't test without implementing fix)
## 8. Unified Fix Plan to Prevent Logic Repetition
**1. `update_owned_task()` — Replace `_task_owner_only` with Direct Advertiser Check**
**2. `pause_owned_task()` — Direct Advertiser Check**
**3. `resume_owned_task()` — Advertiser Check + Balance Guard**
**4. `archive_owned_task()` — Advertiser Check**
```python
# Current (line 1827):
task, err = _task_owner_only(task_id, user_id)

# Proposed:
advertiser_id = _task_advertiser_id_from_conn(conn, task_id)
if advertiser_id is None or advertiser_id != user_id:
    return _error("not_owner", _MSG_OWNER_NOT_FOUND, 403)
# Proceed with archive — confirmation already required
```
```python
# Current (line 1767):
task, err = _task_owner_only(task_id, user_id)

# Proposed:
# Keep balance guard (uses advertiser_id correctly)
# Fix ownership check:
advertiser_id = _task_advertiser_id_from_conn(conn, task_id)
if advertiser_id is None or advertiser_id != user_id:
    return _error("not_owner", _MSG_OWNER_NOT_FOUND, 403)
# Then proceed with balance check and resume
```
```python
# Current (line 1731):
task, err = _task_owner_only(task_id, user_id)

# Proposed:
# Admin panel has separate admin gate — Mini App API needs own check
# For Mini App: only advertiser may pause
advertiser_id = _task_advertiser_id_from_conn(conn, task_id)
if advertiser_id is None or advertiser_id != user_id:
    return _error("not_owner", _MSG_OWNER_NOT_FOUND, 403)
# Proceed with pause — direct SQL UPDATE
```
```python
# Current (line 1592):
task, err = _task_owner_only(task_id, user_id)

# Proposed:
advertiser_id = _task_advertiser_id_from_conn(db.get_connection(), task_id)
if advertiser_id is None or advertiser_id != user_id:
    return _error("not_owner", _MSG_OWNER_NOT_FOUND, 403)
# Proceed with edit — financial guards already use advertiser_id correctly
```

### Core Fix: _task_owner_only() Priority Reversal

**Current (BUGGY)**:
```python
def _task_owner_only(task_id: int, user_id: int):
    # WRONG: Check creator first
    creator_user_id = _get_task_creator_user_id(task_id, user_id)
    if creator_user_id is not None:
        if creator_user_id != user_id: return 403  # Creator match ALLOWED!
        return task, None

    # Only falls to advertiser if creator missing
    advertiser_id = db.get_task_advertiser(task_id)
    if advertiser_id is None or advertiser_id != user_id: return 403
    return task, None
```

**Fixed**:
```python
def _task_owner_only(task_id: int, user_id: int):
    # CORRECT: Advertiser is source of truth
    advertiser_id = db.get_task_advertiser(task_id)
    if advertiser_id is not None:
        if advertiser_id != user_id: return 403  # Only advertiser can manage
        return task, None
    
    # NO funding row — fall back to creator only for legacy tasks
    # where creator and funder were the same user
    creator_user_id = _get_task_creator_user_id(task_id, user_id)
    if creator_user_id is not None:
        if creator_user_id != user_id: return 403
        return task, None  # Creator can manage unfunded legacy task
    
    # No funding and no creator — task is ownerless
    return 403  # Owner not found
```

### Secondary Fixes Required:

**1. `update_owned_task()` — Replace `_task_owner_only` with Direct Advertiser Check**
### Fix Scope Summary:
## READ-ONLY Compliance Confirmation

This supplementary audit was performed entirely READ-ONLY:
- ✅ No files were modified (audit report only)
- ✅ No database changes were made
- ✅ No migrations were executed
- ✅ No Git operations (branch, commits, push) were performed
- ✅ No deploy or restart was triggered
- ✅ No connection was made to production database
- ✅ No tests were run that would alter data
- ✅ All analysis was performed by reading and examining existing code

### Final Verification:

All files and data in `/root/task-coin` remain exactly as they were before this audit. The findings confirm the critical policy violation identified in the previous audit: `_task_owner_only()` prioritizes `creator_user_id` over `task_funding.advertiser_id`, allowing task creators to manage tasks even when they are not the funding advertiser. The supplementary analysis reveals that alternative pathways (admin panel, direct DB access) also exist but operate under different authorization models (admin gating vs. ownership checking).

The proposed fix plan outlines the code changes needed to align the Mini App API with the project's ownership policy, but these changes have NOT been executed. All decisions require explicit approval from the project owner before any code modifications are made.

**Files to Modify (4 functions in task_routes.py)**:
- `_task_owner_only()` — lines 1521-1558 (core fix)
- `update_owned_task()` — line 1592 (replace _task_owner_only call)
- `pause_owned_task()` — line 1731 (replace _task_owner_only call)
- `resume_owned_task()` — line 1767 (replace _task_owner_only call)
- `archive_owned_task()` — line 1827 (replace _task_owner_only call)

**Files NOT to Modify (READ-ONLY audit constraint)**:
- No database changes
- No test modifications
- No file creation/deletion
- No Git operations

### Prevention of Repetition:

**Guard Pattern for Future Code**:
Any new function that checks task ownership should:
1. First check `task_funding.advertiser_id`
2. Only fall back to `task_data.approver.telegram_user_id` if no funding row exists
3. Document the priority clearly
4. Admin operations use separate admin authorization (config.is_admin), not task ownership

**Enforcement**:
- Code review required for any new task management endpoint
- Static analysis to detect `_task_owner_only()` usage patterns
- Documentation updated to state: "advertiser_id is the source of truth for task ownership"
- `archive_task`: `task_routes.py:1812-1858`, `admin_control.py:2446-2454`, `db.py:2399,2459,2741`