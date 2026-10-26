# Owner task management tests (Phase 18)
import json
import sqlite3

import pytest

import db
import wallet
from wallet import USDT_SCALE
from test_task_routes import _auth, _create_owned_task, USER_A, USER_B
from task_creation import TaskSpec, create_task_from_spec
from task_taxonomy import VERIFICATION_MANUAL
import task_capacity


OWNER_SEED = 1000 * USDT_SCALE


class TestOwnerTaskManagement:
    def test_owner_can_edit_title_description_reward(self, client):
        tid = _create_owned_task()
        wallet.credit_units(USER_A, 5 * USDT_SCALE)
        resp = client.patch(
            f'/api/tasks/{tid}/owner',
            headers=_auth(USER_A),
            json={'title': 'عنوان جديد', 'description': 'وصف جديد', 'reward': 2},
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data['ok'] is True
        task = data['task']
        assert task['title'] == 'عنوان جديد'
        assert task['description'] == 'وصف جديد'
        assert task['reward'] == 2

    def test_non_owner_cannot_edit(self, client):
        tid = _create_owned_task()
        resp = client.patch(
            f'/api/tasks/{tid}/owner',
            headers=_auth(USER_B),
            json={'title': 'hacked'},
        )
        assert resp.status_code == 403
        assert resp.get_json()['error'] == 'not_owner'

    def test_non_owner_cannot_pause(self, client):
        tid = _create_owned_task()
        resp = client.post(f'/api/tasks/{tid}/pause', headers=_auth(USER_B))
        assert resp.status_code == 403

    def test_non_owner_cannot_resume(self, client):
        tid = _create_owned_task()
        client.post(f'/api/tasks/{tid}/pause', headers=_auth(USER_A))
        resp = client.post(f'/api/tasks/{tid}/resume', headers=_auth(USER_B))
        assert resp.status_code == 403

    def test_non_owner_cannot_archive(self, client):
        tid = _create_owned_task()
        resp = client.post(
            f'/api/tasks/{tid}/archive',
            headers=_auth(USER_B),
            json={'confirm': True},
        )
        assert resp.status_code == 403

    def test_pause_resume_lifecycle(self, client):
        tid = _create_owned_task()
        r = client.post(f'/api/tasks/{tid}/pause', headers=_auth(USER_A))
        assert r.status_code == 200
        assert r.get_json()['paused'] is True
        r2 = client.post(f'/api/tasks/{tid}/pause', headers=_auth(USER_A))
        assert r2.status_code == 409
        assert r2.get_json()['error'] == 'already_paused'
        r3 = client.post(f'/api/tasks/{tid}/resume', headers=_auth(USER_A))
        assert r3.status_code == 200
        assert r3.get_json()['paused'] is False
        r4 = client.post(f'/api/tasks/{tid}/resume', headers=_auth(USER_A))
        assert r4.status_code == 409
        assert r4.get_json()['error'] == 'not_paused'

    def test_archive_lifecycle(self, client):
        tid = _create_owned_task()
        r = client.post(f'/api/tasks/{tid}/archive', headers=_auth(USER_A), json={})
        assert r.status_code == 400
        assert r.get_json()['error'] == 'confirmation_required'
        r2 = client.post(
            f'/api/tasks/{tid}/archive',
            headers=_auth(USER_A),
            json={'confirm': True},
        )
        assert r2.status_code == 200
        assert r2.get_json()['archived'] is True
        r3 = client.post(
            f'/api/tasks/{tid}/archive',
            headers=_auth(USER_A),
            json={'confirm': True},
        )
        assert r3.status_code == 409
        assert r3.get_json()['error'] == 'already_archived'

    def test_archived_task_rejects_edit(self, client):
        tid = _create_owned_task()
        client.post(
            f'/api/tasks/{tid}/archive',
            headers=_auth(USER_A),
            json={'confirm': True},
        )
        resp = client.patch(
            f'/api/tasks/{tid}/owner',
            headers=_auth(USER_A),
            json={'title': 'nope'},
        )
        assert resp.status_code in (404, 409, 400)

    def test_archived_task_rejects_pause(self, client):
        tid = _create_owned_task()
        client.post(
            f'/api/tasks/{tid}/archive',
            headers=_auth(USER_A),
            json={'confirm': True},
        )
        resp = client.post(f'/api/tasks/{tid}/pause', headers=_auth(USER_A))
        assert resp.status_code in (404, 409)

    def test_archived_excluded_from_catalog(self, client):
        tid = _create_owned_task()
        client.post(
            f'/api/tasks/{tid}/archive',
            headers=_auth(USER_A),
            json={'confirm': True},
        )
        resp = client.get('/api/tasks', headers=_auth(USER_A))
        ids = [t['id'] for t in resp.get_json()['tasks']]
        assert tid not in ids

    def test_rejected_edit_does_not_alter_record(self, client):
        tid = _create_owned_task()
        before = db.get_task(tid)
        client.patch(
            f'/api/tasks/{tid}/owner',
            headers=_auth(USER_B),
            json={'title': 'hacked', 'reward': 999},
        )
        after = db.get_task(tid)
        assert after['title'] == before['title']
        assert after['reward'] == before['reward']

    def test_unauthenticated_rejected(self, client):
        tid = _create_owned_task()
        r = client.patch(f'/api/tasks/{tid}/owner', json={'title': 'x'})
        assert r.status_code == 401
        r = client.post(f'/api/tasks/{tid}/pause')
        assert r.status_code == 401
        r = client.post(f'/api/tasks/{tid}/resume')
        assert r.status_code == 401
        r = client.post(f'/api/tasks/{tid}/archive', json={'confirm': True})
        assert r.status_code == 401

    def test_reward_increase_requires_balance(self, client):
        tid = _create_owned_task()
        resp = client.patch(
            f'/api/tasks/{tid}/owner',
            headers=_auth(USER_A),
            json={'reward': 100000},
        )
        assert resp.status_code == 400
        assert resp.get_json()['error'] == 'balance_insufficient'

    def test_reward_increase_no_partial_write(self, client):
        tid = _create_owned_task()
        before = db.get_task(tid)
        resp = client.patch(
            f'/api/tasks/{tid}/owner',
            headers=_auth(USER_A),
            json={'title': 'new title', 'reward': 100000},
        )
        assert resp.status_code == 400
        after = db.get_task(tid)
        assert after['title'] == before['title']
        assert after['reward'] == before['reward']

    def test_decreasing_reward_no_refund(self, client):
        tid = _create_owned_task()
        resp = client.patch(
            f'/api/tasks/{tid}/owner',
            headers=_auth(USER_A),
            json={'reward': 0},
        )
        assert resp.status_code == 200
        after = db.get_task(tid)
        assert after['reward'] == 0

    def test_paused_task_flag(self, client):
        tid = _create_owned_task()
        client.post(f'/api/tasks/{tid}/pause', headers=_auth(USER_A))
        t = db.get_task(tid)
        assert bool(t['paused']) is True

    def test_edit_empty_title_rejected(self, client):
        tid = _create_owned_task()
        resp = client.patch(
            f'/api/tasks/{tid}/owner',
            headers=_auth(USER_A),
            json={'title': '   '},
        )
        assert resp.status_code == 400
        assert resp.get_json()['error'] == 'invalid_payload'

    def test_edit_invalid_reward_rejected(self, client):
        tid = _create_owned_task()
        resp = client.patch(
            f'/api/tasks/{tid}/owner',
            headers=_auth(USER_A),
            json={'reward': 'abc'},
        )
        assert resp.status_code == 400
        assert resp.get_json()['error'] == 'invalid_payload'

    def test_archived_task_rejects_resume(self, client):
        tid = _create_owned_task()
        client.post(f'/api/tasks/{tid}/pause', headers=_auth(USER_A))
        client.post(
            f'/api/tasks/{tid}/archive',
            headers=_auth(USER_A),
            json={'confirm': True},
        )
        resp = client.post(f'/api/tasks/{tid}/resume', headers=_auth(USER_A))
        assert resp.status_code in (404, 409)

    def test_edit_does_not_change_balances_or_ledger_on_reject(self, client):
        tid = _create_owned_task()
        # snapshot ledger count
        with db.get_connection() as conn:
            before_count = conn.execute(
                'SELECT COUNT(*) AS c FROM ledger'
            ).fetchone()['c']
        client.patch(
            f'/api/tasks/{tid}/owner',
            headers=_auth(USER_B),
            json={'title': 'hacked', 'reward': 999},
        )
        with db.get_connection() as conn:
            after_count = conn.execute(
                'SELECT COUNT(*) AS c FROM ledger'
            ).fetchone()['c']
        assert after_count == before_count

    # ── Atomic single-transaction update (financial race hardening) ──

    def test_creator_edit_via_new_aliases(self, client):
        """Creator can edit using the new_title/new_description/new_reward
        aliases; reward_units follows the same MT-ADMIN-13 rule."""
        tid = _create_owned_task()
        resp = client.patch(
            f'/api/tasks/{tid}/owner',
            headers=_auth(USER_A),
            json={
                'new_title': 'عنوان جديد',
                'new_description': 'وصف جديد',
                'new_reward': 5,
            },
        )
        assert resp.status_code == 200
        task = resp.get_json()['task']
        assert task['title'] == 'عنوان جديد'
        assert task['description'] == 'وصف جديد'
        assert task['reward'] == 5
        assert db.get_task(tid)['reward_units'] == 5 * USDT_SCALE

    def test_legacy_advertiser_fallback_edit_when_task_data_missing(self, client):
        """Missing task_data falls back to advertiser_id on the update path:
        the funding advertiser of a legacy task can still edit, and an
        unrelated user is still rejected with 403 (no cross-over)."""
        tid = _create_owned_task()  # creator == funder == USER_A
        with db.get_connection() as conn:
            conn.execute(
                'UPDATE tasks SET task_data = NULL WHERE id = ?', (tid,)
            )
        resp = client.patch(
            f'/api/tasks/{tid}/owner',
            headers=_auth(USER_A),
            json={'title': 'legacy edit'},
        )
        assert resp.status_code == 200
        assert db.get_task(tid)['title'] == 'legacy edit'
        resp = client.patch(
            f'/api/tasks/{tid}/owner',
            headers=_auth(USER_B),
            json={'title': 'no'},
        )
        assert resp.status_code == 403

    def test_archived_task_edit_rejected_with_409(self, client):
        tid = _create_owned_task()
        client.post(
            f'/api/tasks/{tid}/archive',
            headers=_auth(USER_A),
            json={'confirm': True},
        )
        resp = client.patch(
            f'/api/tasks/{tid}/owner',
            headers=_auth(USER_A),
            json={'title': 'nope'},
        )
        assert resp.status_code == 409
        assert resp.get_json()['error'] == 'task_archived'

    def test_reward_increase_succeeds_when_balance_sufficient(self, client):
        tid = _create_owned_task()  # funds 10 USDT + commission
        wallet.credit_units(USER_A, 50 * USDT_SCALE)
        resp = client.patch(
            f'/api/tasks/{tid}/owner',
            headers=_auth(USER_A),
            json={'reward': 30},
        )
        assert resp.status_code == 200
        after = db.get_task(tid)
        assert after['reward'] == 30
        assert after['reward_units'] == 30 * USDT_SCALE

    def test_update_failure_rolls_back_whole_transaction(self, client, monkeypatch):
        """db.update_task() writes on the transaction connection and then
        raises -> db.transaction() rolls the change back; the task row is
        left exactly as it was (no partial commit)."""
        tid = _create_owned_task()
        before = db.get_task(tid)
        real_update_task = db.update_task

        def _write_then_raise(*args, **kwargs):
            ok = real_update_task(*args, **kwargs)
            assert ok is True
            raise RuntimeError('simulated write failure')

        monkeypatch.setattr(db, 'update_task', _write_then_raise)
        resp = client.patch(
            f'/api/tasks/{tid}/owner',
            headers=_auth(USER_A),
            json={'title': 'changed then failed'},
        )
        assert resp.status_code == 500
        after = db.get_task(tid)
        assert after['title'] == before['title']
        assert after['reward'] == before['reward']

    def test_db_update_task_without_conn_keeps_working(self, client):
        """db.update_task() without a caller connection keeps its own
        connection/commit behaviour (used by bot.py, admin_control.py and
        the existing test suite)."""
        tid = _create_owned_task()
        assert db.update_task(tid, description='محدثة بدون conn') is True
        assert db.get_task(tid)['description'] == 'محدثة بدون conn'
        assert db.update_task(tid, active=False) is True
        assert db.get_task(tid)['active'] is False
        assert db.update_task(tid, reward=7) is True
        assert db.get_task(tid)['reward'] == 7
        assert db.get_task(tid)['reward_units'] == 7 * USDT_SCALE


class TestApproverIsReviewerNotOwner:
    """REG RESSION — the exact production misassignment: a task published
    from a user's «إضافة مهمة» proposal stores the APPROVING ADMIN in
    task_data.approver while ``task_funding.advertiser_id`` is the
    REQUESTING USER (``task_request_admin._approve`` funds from
    ``claimed.user_id``).  Ownership (and the owner UI buttons) must
    follow the funder of record — the admin reviewer must NOT be treated
    as the task owner.
    """

    ADMIN_ID = 6175354851      # the platform's configured admin (reviewer)

    @staticmethod
    def _create_user_published_task() -> int:
        """Mirror of ``task_request_admin._approve``: approver = admin,
        funding = the requesting user (USER_A)."""
        wallet.credit_units(USER_A, 100 * USDT_SCALE)
        spec = TaskSpec(
            title="مهمة مستخدم تم اعتمادها",
            description="تخضع لمراجعة الأدمن إداريًا",
            provider="instagram",
            action="follow",
            target={},
            verification=VERIFICATION_MANUAL,
            reward=1,
            approver_id=TestApproverIsReviewerNotOwner.ADMIN_ID,
            reward_units=1 * USDT_SCALE,
        )
        return create_task_from_spec(spec, funding_advertiser_id=USER_A)

    def test_real_owner_sees_button_admin_reviewer_does_not(self, client):
        task_id = self._create_user_published_task()
        # The requesting user (owner of record) sees is_owner True
        owner_view = client.get('/api/tasks', headers=_auth(USER_A))
        assert owner_view.status_code == 200
        owner_tasks = {t['id']: t for t in owner_view.get_json()['tasks']}
        assert owner_tasks[task_id]['is_owner'] is True
        # The reviewing admin sees is_owner NOT true — no owner buttons
        admin_view = client.get('/api/tasks', headers=_auth(self.ADMIN_ID))
        assert admin_view.status_code == 200
        admin_tasks = {t['id']: t for t in admin_view.get_json()['tasks']}
        assert admin_tasks[task_id].get('is_owner') is not True

    def test_only_real_owner_can_edit(self, client):
        task_id = self._create_user_published_task()
        # Admin reviewer is refused server-side
        resp = client.patch(
            f'/api/tasks/{task_id}/owner',
            headers=_auth(self.ADMIN_ID),
            json={'title': 'تعديل من الأدمن'},
        )
        assert resp.status_code == 403
        assert resp.get_json()['error'] == 'not_owner'
        # The requesting user (owner of record) edits successfully
        resp = client.patch(
            f'/api/tasks/{task_id}/owner',
            headers=_auth(USER_A),
            json={'title': 'تعديل من المالك الحقيقي'},
        )
        assert resp.status_code == 200
        assert db.get_task(task_id)['title'] == 'تعديل من المالك الحقيقي'
        # A third, unrelated user is also refused
        resp = client.patch(
            f'/api/tasks/{task_id}/owner',
            headers=_auth(USER_B),
            json={'title': 'تعديل من طرف ثالث'},
        )
        assert resp.status_code == 403

    def test_admin_reviewer_cannot_manage_lifecycle(self, client):
        task_id = self._create_user_published_task()
        for op, body in (('pause', None), ('resume', None),
                         ('archive', {'confirm': True})):
            resp = client.post(
                f'/api/tasks/{task_id}/{op}',
                headers=_auth(self.ADMIN_ID),
                json=body,
            )
            assert resp.status_code == 403, \
                f'admin reviewer should be refused on {op}, got {resp.status_code}'

    def test_state_never_leaks_between_accounts(self, client):
        """One GET per identity always reflects that identity's OWN
        ownership — no shared cache/global leaks the owner flag."""
        task_id = self._create_user_published_task()
        views = {}
        for uid in (USER_A, self.ADMIN_ID, USER_B):
            r = client.get('/api/tasks', headers=_auth(uid))
            tasks = {t['id']: t for t in r.get_json()['tasks']}
            views[uid] = tasks[task_id].get('is_owner')
        assert views[USER_A] is True
        assert views[self.ADMIN_ID] is not True
        assert views[USER_B] is not True


class TestRewardEditPrecision:
    """The reward MUST be stored and displayed in EXACT atomic USDT
    units (1 USDT = 100,000,000).  A sub-whole reward (e.g. 0.5 USDT)
    previously collapsed to 0.00000000 because the editor parsed the
    whole-USDT display field with parseInt.  Now the API accepts the
    exact ``reward_units`` and the frontend sends it."""

    @staticmethod
    def _create_owned_funded(units: int, wallet_seed: int = 5000) -> int:
        wallet.credit_units(USER_A, wallet_seed * USDT_SCALE)
        spec = TaskSpec(
            title='مهمة مكافأة دقيقة',
            description='وصف',
            provider='instagram',
            action='follow',
            target={},
            verification=VERIFICATION_MANUAL,
            reward=units // USDT_SCALE,
            approver_id=USER_A,
            reward_units=units,
        )
        return create_task_from_spec(spec, funding_advertiser_id=USER_A)

    def test_subwhole_reward_survives_noop_edit(self, client):
        tid = self._create_owned_funded(50_000_000)   # 0.5 USDT
        entry = client.get('/api/tasks', headers=_auth(USER_A)).get_json()
        task = {t['id']: t for t in entry['tasks']}[tid]
        assert task['reward'] == 0
        assert task['reward_units'] == 50_000_000
        # Saving the SAME value (frontend sends exact units) must not
        # zero it — the exact regression from the report.
        resp = client.patch(
            f'/api/tasks/{tid}/owner', headers=_auth(USER_A),
            json={'title': task['title'], 'description': task['description'],
                  'reward_units': 50_000_000, 'max_executions': None},
        )
        assert resp.status_code == 200, resp.get_data(as_text=True)
        after = db.get_task(tid)
        assert after['reward_units'] == 50_000_000
        assert after['reward'] == 0

    def test_fractional_updates_are_exact_and_survive_reload(self, client):
        tid = self._create_owned_funded(100_000_000)   # 1 USDT
        # 1.25 USDT
        resp = client.patch(
            f'/api/tasks/{tid}/owner', headers=_auth(USER_A),
            json={'reward_units': 125_000_000},
        )
        assert resp.status_code == 200
        after = db.get_task(tid)
        assert after['reward'] == 1
        assert after['reward_units'] == 125_000_000
        # 0.01 USDT (below one whole)
        resp = client.patch(
            f'/api/tasks/{tid}/owner', headers=_auth(USER_A),
            json={'reward_units': 1_000_000},
        )
        assert resp.status_code == 200
        after = db.get_task(tid)
        assert after['reward'] == 0
        assert after['reward_units'] == 1_000_000

    def test_small_and_large_exact_values(self, client):
        tid = self._create_owned_funded(1, wallet_seed=100_000)  # tiny
        assert db.get_task(tid)['reward_units'] == 1
        # large whole value (still far below the safe-int ceiling)
        resp = client.patch(
            f'/api/tasks/{tid}/owner', headers=_auth(USER_A),
            json={'reward_units': 1_000_000_000_000},   # 10,000 USDT
        )
        assert resp.status_code == 200
        after = db.get_task(tid)
        assert after['reward'] == 10_000
        assert after['reward_units'] == 1_000_000_000_000

    def test_reward_visible_same_for_owner_and_other_users(self, client):
        tid = self._create_owned_funded(150_000_000)   # 1.5 USDT
        owner_view = {t['id']: t for t in client.get(
            '/api/tasks', headers=_auth(USER_A)).get_json()['tasks']}
        other_view = {t['id']: t for t in client.get(
            '/api/tasks', headers=_auth(USER_B)).get_json()['tasks']}
        assert owner_view[tid]['reward_units'] == 150_000_000
        assert other_view[tid]['reward_units'] == 150_000_000
        # Update by the owner is seen identically by everyone
        client.patch(
            f'/api/tasks/{tid}/owner', headers=_auth(USER_A),
            json={'reward_units': 175_000_000},
        )
        both = [t['reward_units'] for t in client.get(
            '/api/tasks', headers=_auth(USER_B)).get_json()['tasks']
            if t['id'] == tid]
        assert both == [175_000_000]

    def test_invalid_reward_units_rejected(self, client):
        tid = self._create_owned_funded(100_000_000)
        for bad in ('-1', '1.5', 'abc', True, 10**19):
            resp = client.patch(
                f'/api/tasks/{tid}/owner', headers=_auth(USER_A),
                json={'reward_units': bad},
            )
            assert resp.status_code == 400, (bad, resp.status_code)
        assert db.get_task(tid)['reward_units'] == 100_000_000

    def test_increase_requires_available_balance(self, client):
        tid = self._create_owned_funded(1_000_000, wallet_seed=5)  # tiny
        resp = client.patch(
            f'/api/tasks/{tid}/owner', headers=_auth(USER_A),
            json={'reward_units': 10_000_000_000_000},
        )
        assert resp.status_code == 400
        assert resp.get_json()['error'] == 'balance_insufficient'
        assert db.get_task(tid)['reward_units'] == 1_000_000



class TestMaxExecutionsEdit:
    """The task model already owns ``tasks.max_executions`` (MT-TASK-28,
    NULL = unlimited).  The owner editor now sets it with server-side
    validation and a claimed-capacity guard."""

    @staticmethod
    def _create_owned() -> int:
        wallet.credit_units(USER_A, 500 * USDT_SCALE)
        spec = TaskSpec(
            title='مهمة عدد تنفيذات',
            description='وصف',
            provider='instagram',
            action='follow',
            target={},
            verification=VERIFICATION_MANUAL,
            reward=1,
            approver_id=USER_A,
            reward_units=1 * USDT_SCALE,
        )
        return create_task_from_spec(spec, funding_advertiser_id=USER_A)

    def test_default_is_unlimited(self, client):
        tid = self._create_owned()
        entry = {t['id']: t for t in client.get(
            '/api/tasks', headers=_auth(USER_A)).get_json()['tasks']}[tid]
        assert entry.get('max_executions') is None

    def test_set_clear_persists_across_reload(self, client):
        tid = self._create_owned()
        resp = client.patch(
            f'/api/tasks/{tid}/owner', headers=_auth(USER_A),
            json={'max_executions': 5},
        )
        assert resp.status_code == 200
        assert db.get_task(tid)['max_executions'] == 5
        # survives reload
        entry = {t['id']: t for t in client.get(
            '/api/tasks', headers=_auth(USER_A)).get_json()['tasks']}[tid]
        assert entry.get('max_executions') == 5
        # clear back to unlimited
        for clear in (None, ''):
            resp = client.patch(
                f'/api/tasks/{tid}/owner', headers=_auth(USER_A),
                json={'max_executions': clear},
            )
            assert resp.status_code == 200
            assert db.get_task(tid)['max_executions'] is None

    def test_invalid_values_rejected(self, client):
        tid = self._create_owned()
        for bad in (0, -3, 'abc', 1.5, True, 1_000_001):
            resp = client.patch(
                f'/api/tasks/{tid}/owner', headers=_auth(USER_A),
                json={'max_executions': bad},
            )
            assert resp.status_code == 400, (bad, resp.status_code)
        assert db.get_task(tid)['max_executions'] is None

    def test_unauthorized_user_rejected(self, client):
        tid = self._create_owned()
        resp = client.patch(
            f'/api/tasks/{tid}/owner', headers=_auth(USER_B),
            json={'max_executions': 3},
        )
        assert resp.status_code == 403

    def test_cannot_reduce_below_occupied_slots(self, client):
        tid = self._create_owned()
        # occupy two execution slots (started user_tasks, non-expired);
        # register first so the FK is satisfied BEFORE the write tx
        for uid in (USER_B, 910100):
            db.register_user(uid, 'u', 'U')
        with db.get_connection() as conn:
            for uid in (USER_B, 910100):
                conn.execute(
                    'INSERT INTO user_tasks (user_id, task_id, status) '
                    'VALUES (?, ?, ?)',
                    (uid, tid, db.USER_TASK_STATUS_STARTED),
                )
        claimed = task_capacity.claimed_capacity(tid)
        assert claimed == 2
        resp = client.patch(
            f'/api/tasks/{tid}/owner', headers=_auth(USER_A),
            json={'max_executions': 1},
        )
        assert resp.status_code == 409
        assert resp.get_json()['error'] == 'max_executions_below_claimed'
        assert db.get_task(tid)['max_executions'] is None
        # raising above the occupied count is fine and does NOT reset
        # the occupied/completed count
        resp = client.patch(
            f'/api/tasks/{tid}/owner', headers=_auth(USER_A),
            json={'max_executions': 3},
        )
        assert resp.status_code == 200
        assert task_capacity.claimed_capacity(tid) == 2
        assert db.get_task(tid)['max_executions'] == 3

    def test_unlimited_when_clear_with_occupied_slots_is_allowed(self, client):
        tid = self._create_owned()
        db.register_user(USER_B, 'u', 'U')
        with db.get_connection() as conn:
            conn.execute(
                'INSERT INTO user_tasks (user_id, task_id, status) '
                'VALUES (?, ?, ?)',
                (USER_B, tid, db.USER_TASK_STATUS_STARTED),
            )
        resp = client.patch(
            f'/api/tasks/{tid}/owner', headers=_auth(USER_A),
            json={'max_executions': None},
        )
        assert resp.status_code == 200
        assert db.get_task(tid)['max_executions'] is None


from test_task_routes import _Members, USER_A, USER_B, CHANNELS, Channel, CHANNEL_SLUG, CHANNEL_ID, CHANNEL_USERNAME, _TEST_BOT_TOKEN, _make_init_data
import os


@pytest.fixture
def members():
    return _Members()


@pytest.fixture
def env(monkeypatch, tmp_path, members):
    monkeypatch.setenv('TELEGRAM_BOT_TOKEN', _TEST_BOT_TOKEN)
    db_path = str(tmp_path / 'owner_task_test.db')
    monkeypatch.setattr(db, 'DB_PATH', db_path)
    db.init_db(db_path)
    db.register_user(USER_A, 'alice', 'Alice')
    db.register_user(USER_B, 'bob', 'Bob')
    CHANNELS.clear()
    CHANNELS[CHANNEL_SLUG] = Channel(
        slug=CHANNEL_SLUG,
        channel_id=CHANNEL_ID,
        username=CHANNEL_USERNAME,
        title='TaskCoin',
        required=True,
    )
    from channel_task_verifier import ChannelTaskVerifier, register_channel_task_verifier
    register_channel_task_verifier(
        ChannelTaskVerifier(membership_checker=members)
    )
    yield db_path
    CHANNELS.clear()
    register_channel_task_verifier()


@pytest.fixture
def client(env):
    import serve_miniapp
    serve_miniapp.app.config['TESTING'] = True
    return serve_miniapp.app.test_client()
