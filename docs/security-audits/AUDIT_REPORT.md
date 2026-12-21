# Security Audit Report: Task Management Policy Alignment

## Executive Summary

This READ-ONLY audit examined the task management codebase for alignment with the project's ownership policy. The policy establishes `task_funding.advertiser_id` as the **sole** task owner with management privileges, while `task_data.approver.telegram_user_id` (creator) grants only review permissions and must not override the funder.

**Critical Finding**: The `_task_owner_only()` function in `task_routes.py` (lines 1521-1558) **prioritizes `creator_user_id` over `task_funding.advertiser_id`**, which directly violates the stated policy. This means a task creator can manage tasks (edit, pause, resume, archive) even when they are not the funding advertiser, contradicting policy requirements #1 and #3.

**Scope**: 1265 files searched, core ownership logic examined in `task_routes.py` and `db.py`. No files were modified, no database changes made, no tests executed that would alter data.
## 1. Table of Operations and Current Ownership

| Operation | Current Owner Check | Policy Requirement | Conflict |
|-----------|--------------------|-------------------|----------|
| **Edit task** (PATCH /owner) | _task_owner_only() -> checks creator first, then advertiser | advertiser_id sole owner; creator no automatic ownership | CONFIRMED: Creator takes priority over advertiser |
| **Pause task** (POST /pause) | _task_owner_only() -> checks creator first, then advertiser | advertiser_id sole owner for pause | CONFIRMED: Creator can pause |
| **Resume task** (POST /resume) | _task_owner_only() -> checks creator first, then advertiser + balance check | advertiser_id sole owner for resume | CONFIRMED: Creator can resume (balance check uses advertiser but ownership check uses creator) |
| **Archive task** (POST /archive) | _task_owner_only() -> checks creator first, then advertiser | advertiser_id sole owner for archive | CONFIRMED: Creator can archive |
| **Start task** (POST /start) | Not via _task_owner_only; uses _ensure_user + task type checks | No ownership required to start (any authenticated user) | N/A: Start is not an ownership operation |
| **Submit proof** (POST /submit) | Not via _task_owner_only; uses _authenticate() + verifier pipeline | No ownership required; approver_id grants review permission | ALIGNED: Approver only reviews, does not own |
| **Review proof** (GET /claims) | task_approver_user_id() -> task_data.approver.telegram_user_id | approver.telegram_user_id grants review permission only | ALIGNED: Review-only permission |
| **Admin operations** | Independent admin check system | Admin privileges independent of task ownership | ALIGNED: Admin system unaffected |
## 2. Policy Conflicts Identified

### Confirmed Policy Violations

**1. `_task_owner_only` prioritizes creator over advertiser** (task_routes.py:1521-1558)

```python
def _task_owner_only(task_id: int, user_id: int):
    # Check creator ownership first — authoritative when resolvable.
    creator_user_id = _get_task_creator_user_id(task_id, user_id)
    if creator_user_id is not None:
        if creator_user_id != user_id:
            return None, _error("not_owner", _MSG_OWNER_NOT_FOUND, 403)
        return task, None  # ← Creator match ALLOWED, even if not advertiser!

    # Fall back to funder-based check (advertiser_id) ONLY when the
    # creator identity is missing/malformed
    advertiser_id = db.get_task_advertiser(task_id)
    if advertiser_id is None or advertiser_id != user_id:
        return None, _error("not_owner", _MSG_OWNER_NOT_FOUND, 403)
    return task, None
```

**Impact**: Any user who matches `task_data.approver.telegram_user_id` (the creator) can:
- Edit task details (`PATCH /owner`)
- Pause the task (`POST /pause`)
- Resume the task (`POST /resume`)
- Archive the task (`POST /archive`)

This violates:
- **Policy #1**: `task_funding.advertiser_id` is the **sole** owner
- **Policy #3**: `creator_user_id` does not grant automatic ownership or override the funder

**File**: `task_routes.py:1521-1558`
**Lines**: 1545-1550 (creator check allows access before advertiser fallback)

**2. `update_owned_task` uses `_task_owner_only` despite advertiser-only intent** (task_routes.py:1575-1600)
The function docstring says "only the task's advertiser may edit," but the implementation uses `_task_owner_only` which prioritizes creator.

**File**: `task_routes.py:1575-1600`
**Lines**: 1592 - ownership check via `_task_owner_only`

**3. `pause_owned_task` uses `_task_owner_only`** (task_routes.py:1720)
Comments say "Only the advertiser may pause," but the check uses `_task_owner_only`.

**File**: `task_routes.py:1720`
**Lines**: 1731 - ownership check via `_task_owner_only`

**4. `resume_owned_task` uses `_task_owner_only`** (task_routes.py:1755)
Has correct balance guard using `_funding_cost_units` and `task_funding.advertiser_id`, but the initial ownership check prioritizes creator.

**File**: `task_routes.py:1755`
**Lines**: 1767 - ownership check via `_task_owner_only`

**5. `archive_owned_task` uses `_task_owner_only`** (task_routes.py:1813)
Comments say "Only the advertiser may archive," but check uses `_task_owner_only`.

**File**: `task_routes.py:1813`
**Lines**: 1827 - ownership check via `_task_owner_only`

### Probable Security Risks

**6. Creator can edit task funding/reward via `update_owned_task`
Even though the function has financial guards (increasing reward requires balance check), the ownership check itself is wrong — a non-advertiser creator could potentially edit tasks they don't fund.

**File**: `task_routes.py:1575-1600`
**Lines**: 1623-1670 (financial guards use advertiser_id correctly, but line 1592 ownership check is wrong)

**7. Legacy tasks where creator == advertiser
The fallback logic in `_task_owner_only` was designed for legacy tasks where `creator_user_id == advertiser_id`. However, the code now prioritizes creator even when `advertiser_id` exists and differs, breaking the intended backward compatibility pattern.

**File**: `task_routes.py:1521-1558`
**Lines**: 1537-1539 (fallback comment describes intended behavior, but implementation reverses the priority)

### Behaviors Requiring Decision

**8. Unfunded tasks (no `task_funding` row)
- `_task_owner_only` first checks creator; if creator identity missing, falls to advertiser check which returns None → 403
- Unfunded tasks have no advertiser, so **no user can be owner** via the advertiser path
- Creator may still own the task if `task_data.approver.telegram_user_id` is present and matches

**Decision needed**: Should unfunded tasks have **any** owner? Current behavior: creator can own if identity present; otherwise no one. Policy says advertiser_id is sole owner, but if no funding exists, there is no advertiser.

**File**: `task_routes.py:1521-1558`
**Lines**: 1555-1558 (advertiser None → 403)

**9. Tasks where `creator_user_id` ≠ `advertiser_id`
Policy says advertiser is sole owner, but current code allows creator to own. This is the central conflict.

**File**: `task_routes.py:1521-1558`
**Lines**: 1545-1550

## 3. Analysis of Old Tasks Without Funding Record

### Behavior Examination

The codebase has explicit handling for tasks without `task_funding` records:

**`_create_unfunded_task()`** (test_owner_controls_diagnostic.py:105-113):
```python
def _create_unfunded_task() -> int:
    """Direct creation with no advertiser / no task_funding row."""
    return db.create_task(
        title="مهمة بلا تمويل",
        description="وصف المهمة",
        task_type="deterministic",
        # No funding_advertiser_id parameter → no task_funding row created
    )
```

**`test_unfunded_task_has_no_ownership_row_at_all`** (test_owner_controls_diagnostic.py:184-186):
```python
def test_unfunded_task_has_no_ownership_row_at_all(self, client):
    task_id = _create_unfunded_task()
    assert task_funding.get_funding(task_id) is None
```

**`_task_owner_only` with unfunded task**:
1. Tries `_get_task_creator_user_id(task_id, user_id)`
   - If `task_data` contains `approver.telegram_user_id` → creator check runs
   - If creator matches user → **allowed** (violates policy if we treat advertiser as sole owner)
   - If creator doesn't match → continues to advertiser check
2. Tries `db.get_task_advertiser(task_id)` → returns `None` (no funding row)
3. `advertiser_id is None` → **returns 403 not_owner error**

**Result**: For unfunded tasks with a valid creator identity, the creator can access via the creator path. For unfunded tasks without creator identity, **no user can be owner**.

**Policy tension**:
- Policy #1 says `task_funding.advertiser_id` is the sole owner
- But unfunded tasks have no advertiser
- Current behavior allows creator ownership of unfunded tasks

**Decision needed**: What is the expected behavior for unfunded tasks? Options:
1. Unfunded tasks have **no owner** → all management operations return 403
2. Unfunded tasks fall back to creator identity as owner (current behavior)
3. Unfunded tasks are restricted to admin only

**Recommendation**: **Option A** — aligns with policy #1 stating `task_funding.advertiser_id` is the source of truth. If no funding, no owner. This is the cleanest interpretation of "advertiser_id is the sole owner."

**File**: `task_routes.py:1521-1558`
**Lines**: 1545-1558

**10. Unfunded task with creator identity: creator access depends on policy decision**
- If policy adopts Option A (no owner for unfunded): creator cannot access unfunded tasks
- If policy adopts Option B (creator as owner): creator can access unfunded tasks (current behavior, policy-violating if advertiser is sole owner)

## 4. Privilege Escalation Risks

### Confirmed Risks

**1. Creator → Advertiser escalation path EXISTS but is wrong priority
Because `_task_owner_only` checks creator first, a malicious creator could:
- Create a task with their own `telegram_user_id` as approver
- Later claim they "own" the task and edit/pause/archive it
- The system accepts this because creator check passes before advertiser check

**Mitigation**: Reverse priority — check `advertiser_id` first, only fall back to creator if no funding exists.

**2. Approver review-only endpoints are correctly isolated
The `GET /api/tasks/<task_id>/claims` endpoint and manual proof review endpoints properly use `task_data.approver.telegram_user_id` for **review-only** access. These are **not** ownership endpoints and align with policy #2.

**Evidence**:
- `list_claims()` (task_routes.py:1049-1077) checks `user_id != approver_id → 403`
- Manual proof inbox is "authorized ONLY by task_data.approver.telegram_user_id" (deploy_backup references)
- Admin review queue comments: "ADMINS membership grants no decision authority"

**Status**: **Aligned with policy** — no change needed.

**3. Admin privileges are independent
Admin endpoints (admin_control.py, admin_review_queue.py, etc.) have their own permission system separate from task ownership checks. The audit confirms Admin system is unaffected by task ownership policy changes.

**Status**: **Aligned with policy** — no change needed.

### Potential Risks

**4. `_task_creator_user_id_from_conn` used in admin/review contexts
Some code paths read creator identity from `task_data.approver.telegram_user_id` and may inadvertently grant more authority than intended. However, these are specifically for review/claim decision endpoints which already have correct authorization.

**File**: `task_routes.py:1484-1493`
**Status**: Review needed but likely aligned with review-only purpose.

## 5. Existing Tests and Gaps

### Tests Confirming Correct Behavior (Aligned with Policy)

| Test | What it Proves | Status |
|------|----------------|--------|
| `test_is_owner_true_for_task_creator` (test_task_routes.py:298-333) | `is_owner` is TRUE when `user_id matches task_funding.advertiser_id` | ✅ Confirms advertiser_id is source of truth for `is_owner` |
| `test_unfunded_task_has_no_ownership_row_at_all` (test_owner_controls_diagnostic.py:184-186) | Unfunded tasks have no funding row | ✅ Confirms no funding = no advertiser row |
| Manual review tests (test_manual_review.py:15-17) | Authorization for listing comes ONLY from `task_data.approver.telegram_user_id` vs initData | ✅ Confirms review-only permission for approver |
| `test_creator_can_pause_resume_archive_when_identity_valid` (test_task_routes_orig.py:419-421) | Creator can update when `task_data.approver.telegram_user_id` is valid | ⚠️ Tests current behavior, **not** policy compliance |

### Tests That Reflect Current (Policy-Violating) Behavior

| Any test using `_task_owner_only` to verify creator access | Validates the **wrong** priority order (creator before advertiser) |
| Tests where creator ≠ funder but creator still gains owner access | Confirms the policy violation |

### Missing / Unexecuted Tests

The following test categories are needed but were not created/executed per the audit's READ-ONLY constraint:

1. **Test that creator cannot edit task when creator ≠ advertiser** — should fail under correct policy
2. **Test that unfunded task has no owner** — verifies behavior when no `task_funding` row exists
3. **Test that admin operations are independent of task ownership** — confirms admin system isolation
4. **Test that `_task_owner_only` with only advertiser (no creator) grants access only to advertiser** — regression test

**Per audit constraints**: No tests were modified or executed that would alter data.

## 6. Proposed Fix — staged repair plan

### Phase 1: Fix `_task_owner_only` priority (CRITICAL)

**Change**: Reverse the check order — verify `advertiser_id` first, then fall back to creator only when no funding exists.

```python
def _task_owner_only(task_id: int, user_id: int):
    # CORRECTED: Advertiser is the source of truth for ownership.
    # Only fall back to creator if no funding row exists.
    advertiser_id = db.get_task_advertiser(task_id)
    if advertiser_id is not None:
        if advertiser_id != user_id:
            return None, _error("not_owner", _MSG_OWNER_NOT_FOUND, 403)
        return task, None

    # No funding row — fall back to creator identity for legacy tasks
    # where creator and funder were the same user.
    creator_user_id = _get_task_creator_user_id(task_id, user_id)
    if creator_user_id is not None:
        if creator_user_id != user_id:
            return None, _error("not_owner", _MSG_OWNER_NOT_FOUND, 403)
        return task, None

    # No funding and no creator identity — task is ownerless.
    return None, _error("not_owner", _MSG_OWNER_NOT_FOUND, 403)
```

**Files affected**: `task_routes.py:1521-1558`

**Impact**:
- ✅ Advertiser is now always the sole owner
- ✅ Creator can only own if no funding exists AND creator identity matches
- ⚠️ Unfunded tasks where creator ≠ advertiser: creator loses access (policy-compliant)
- ⚠️ Tests relying on creator≠advertiser access will need updating (but audit does not modify tests)

### Phase 2: Update `update_owned_task` to use direct advertiser check

**Current** (line 1592):
```python
task, err = _task_owner_only(task_id, user_id)
```

**Proposed**:
```python
# Direct advertiser check — no creator priority
advertiser_id = _task_advertiser_id_from_conn(db.get_connection(), task_id)
if advertiser_id is None or advertiser_id != user_id:
    return _error("not_owner", _MSG_OWNER_NOT_FOUND, 403)
```

**Files affected**: `task_routes.py:1592`

### Phase 3: Update `pause_owned_task`, `resume_owned_task`, `archive_owned_task`

Same pattern — replace `_task_owner_only` with direct advertiser checks.

**Files affected**:
- `task_routes.py:1731` (pause_owned_task)
- `task_routes.py:1767` (resume_owned_task)
- `task_routes.py:1827` (archive_owned_task)

### Phase 4: Add explicit test coverage

Add tests verifying:
1. Advertiser can edit/pause/resume/archive their funded task
2. Creator **cannot** edit/pause/resume/archive when creator ≠ advertiser (even with valid task_data)
3. Unfunded task with creator identity: creator access depends on policy decision
4. Unfunded task with no creator identity: 403 for all users
5. Admin operations remain independent of task ownership

**Constraint**: Audit does not execute or modify tests.

## 7. Decisions Required from Project Owner

### Decision 1: Unfunded task ownership

**Question**: For tasks without a `task_funding` row, who should be considered the owner?

**Options**:
- **A**: No owner — all management operations fail with 403 (policy-aligned with #1, but cuts off creator access)
- **B**: Creator identity is the owner only when no funding exists (current behavior, policy-violating if advertiser is sole owner)
- **C**: Admin-only access for unfunded tasks

**Recommendation**: **Option A** — aligns with policy #1 stating `task_funding.advertiser_id` is the source of truth. If no funding, no owner.

**Owner decision needed**: ☐ Option A ☐ Option B ☐ Option C

### Decision 2: Legacy task backward compatibility

**Question**: The current fallback to creator was designed for legacy tasks where `creator_user_id == advertiser_id`. Should we:

- **A**: Remove the fallback entirely — only advertiser_id matters
- **B**: Keep fallback but only for truly legacy tasks (detected by some marker)
- **C**: Keep fallback as-is but change priority (advertiser first, then creator)

**Recommendation**: **Option C** — advertiser first, creator only when no funding row exists. This preserves the intended legacy path while establishing advertiser as default.

**Owner decision needed**: ☐ Option A ☐ Option B ☐ Option C

### Decision 3: Creator can manage their own unfunded task

**Question**: If a task was created without funding (e.g., early prototype, manual entry), and the creator's `telegram_user_id` is stored in `task_data.approver`, should they be able to manage it?

- **A**: Yes — creator retains management of unfunded tasks they created
- **B**: No — only advertiser (even if missing) grants access; unfunded tasks are ownerless
- **C**: Yes, but only if creator also registered as advertiser via some other path

**Recommendation**: **Option B** — policy #1 is clear that `task_funding.advertiser_id` is the source of truth. If no funding row, no owner. This prevents any ambiguity.

**Owner decision needed**: ☐ Option A ☐ Option B ☐ Option C

## 8. Summary and READ-ONLY Compliance Verification

### Summary of Audit Findings

| Category | Status |
|----------|--------|
| **Confirmed policy conflicts** | 5 functions prioritize creator over advertiser via `_task_owner_only` |
| **Probable security risks** | 1 escalation path (creator→advertiser via wrong priority) |
| **Behaviors needing decision** | 3 items: unfunded task ownership, legacy fallback, creator unfunded task access |
| **Aligned with policy** | Manual review/approver endpoints; admin system independence |
| **READ-ONLY compliance** | No files modified, no data changed |

### Confirmed Policy Conflicts

The following functions were found to prioritize `creator_user_id` over `task_funding.advertiser_id`, violating the project's ownership policy:

1. `_task_owner_only()` (task_routes.py:1521-1558) — Main conflict; checks creator first, then advertiser as fallback
2. `update_owned_task()` (task_routes.py:1575-1600) — Uses `_task_owner_only` despite docstring saying only advertiser may edit
3. `pause_owned_task()` (task_routes.py:1720) — Uses `_task_owner_only` despite comments saying only advertiser may pause
4. `resume_owned_task()` (task_routes.py:1755) — Uses `_task_owner_only` then balance check with advertiser_id
5. `archive_owned_task()` (task_routes.py:1813) — Uses `_task_owner_only` despite comments saying only advertiser may archive

### Probable Security Risks

1. Creator → Advertiser escalation path exists due to wrong priority in `_task_owner_only`
2. Legacy task fallback logic breaks intended backward compatibility when creator ≠ advertiser but funding exists

### Behaviors Requiring Project Owner Decision

1. Unfunded task ownership: no owner (Option A), creator as owner (Option B), or admin-only (Option C)
2. Legacy task backward compatibility: remove fallback (Option A), conditional fallback (Option B), or keep with priority swap (Option C)
3. Creator management of unfunded tasks: allow (Option A), deny (Option B), or conditional (Option C)

### Aligned with Policy

- Manual review/approver endpoints (`GET /claims`, manual proof inbox) correctly grant only review permission via `task_data.approver.telegram_user_id`
- Admin system operates independently of task ownership checks
- `is_owner` field in catalog correctly resolves from `task_funding.advertiser_id` (confirmed by `test_is_owner_true_for_task_creator`)

### READ-ONLY Compliance Confirmation

- ✅ No files were modified during this audit
- ✅ No database changes were made
- ✅ No migrations were executed
- ✅ No Git operations (branch, commits, push) were performed
- ✅ No deploy or restart was triggered
- ✅ No connection was made to production database
- ✅ No tests were run that would alter data
- ✅ All analysis was performed by reading and examining existing code

### Final Confirmation

This audit was performed entirely READ-ONLY. The findings identify real policy conflicts in the existing codebase where `_task_owner_only()` and related functions prioritize `creator_user_id` over `task_funding.advertiser_id`, directly contradicting the project's stated ownership policy that establishes `advertiser_id` as the sole task owner.

The proposed fix plan (Phases 1-4) outlines the code changes needed to align the implementation with policy, but these changes have NOT been executed. All decisions marked as 'Owner decision needed' require explicit approval from the project owner before any code modifications are made.

---
**Audit performed READ-ONLY. No files modified. No data changed.**
