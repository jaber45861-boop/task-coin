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


class TestOwnerTaskDelete:
    """POST /api/tasks/<id>/delete — settled first, history kept.

    Old execution/financial records never block the delete anymore:
    the close settlement refunds the advertiser's unclaimed budget,
    then a task WITH history is safe-HIDDEN (row stays for audit and
    pending reviews) while a dependency-free task still takes the
    physical delete.
    """

    @staticmethod
    def _create_unfunded_owned_task() -> int:
        """Creator-owned task with NO funding/claims/ledger rows —
        the only shape a hard delete can ever accept."""
        spec = TaskSpec(
            title="مهمة مملوكة بلا تمويل",
            description="وصف المهمة",
            provider="instagram",
            action="follow",
            target={},
            verification=VERIFICATION_MANUAL,
            reward=1,
            approver_id=USER_A,
        )
        return create_task_from_spec(spec)

    def test_owner_can_delete_dependency_free_task(self, client):
        tid = self._create_unfunded_owned_task()
        r = client.post(
            f'/api/tasks/{tid}/delete',
            headers=_auth(USER_A),
            json={'confirm': True},
        )
        assert r.status_code == 200
        data = r.get_json()
        assert data['ok'] is True
        assert data['deleted'] is True
        assert db.get_task(tid) is None

    def test_delete_requires_confirmation(self, client):
        tid = self._create_unfunded_owned_task()
        r = client.post(
            f'/api/tasks/{tid}/delete', headers=_auth(USER_A), json={}
        )
        assert r.status_code == 400
        assert r.get_json()['error'] == 'confirmation_required'
        assert db.get_task(tid) is not None

    def test_non_owner_cannot_delete(self, client):
        tid = self._create_unfunded_owned_task()
        r = client.post(
            f'/api/tasks/{tid}/delete',
            headers=_auth(USER_B),
            json={'confirm': True},
        )
        assert r.status_code == 403
        assert db.get_task(tid) is not None

    def test_delete_settles_financial_task_instead_of_blocking(self, client):
        """The old contract blocked ANY task with history forever
        (409) — freezing the advertiser's money with it.  The new
        contract settles first (refund the unclaimed reward budget to
        the advertiser) and then SAFE-HIDES the task: every execution,
        funding and ledger row stays byte-identical for audit while
        the task disappears from owner views."""
        tid = _create_owned_task()
        with db.get_connection() as conn:
            pool = conn.execute(
                "SELECT reward_units FROM task_funding WHERE task_id = ?",
                (tid,),
            ).fetchone()["reward_units"]
            before = conn.execute(
                "SELECT available_units FROM wallets WHERE user_id = ?",
                (USER_A,),
            ).fetchone()["available_units"]

        r = client.post(
            f'/api/tasks/{tid}/delete',
            headers=_auth(USER_A),
            json={'confirm': True},
        )
        assert r.status_code == 200
        data = r.get_json()
        assert data['ok'] is True
        assert data['deleted'] is True
        assert data['mode'] == 'hidden'
        # Untouched task: paid=0, obligations=0 → the whole reward
        # budget returns to the advertiser (the commission is the
        # platform's fee and never returns).
        assert data['refunded_units'] == pool

        with db.get_connection() as conn:
            after = conn.execute(
                "SELECT available_units FROM wallets WHERE user_id = ?",
                (USER_A,),
            ).fetchone()["available_units"]
            # financial history kept, refund recorded exactly once
            assert after - before == pool
            assert conn.execute(
                "SELECT COUNT(*) AS c FROM task_funding WHERE task_id = ?",
                (tid,),
            ).fetchone()['c'] == 1
            refunds = conn.execute(
                "SELECT COUNT(*) AS c FROM ledger "
                "WHERE entry_type = 'credit' AND reference_type = 'task' "
                "AND reference_id GLOB ?",
                (f"task_refund:{tid}:*",),
            ).fetchone()['c']
            assert refunds == 1

        # The row survives for audit but is hidden from owner views.
        task = db.get_task(tid)
        assert task is not None
        assert task['deleted_at'] is not None
        resp = client.get('/api/tasks', headers=_auth(USER_A))
        assert tid not in [t['id'] for t in resp.get_json()['tasks']]

        # A second delete answers 404 — already gone from the surface.
        r2 = client.post(
            f'/api/tasks/{tid}/delete',
            headers=_auth(USER_A),
            json={'confirm': True},
        )
        assert r2.status_code == 404

    def test_delete_missing_task_404(self, client):
        r = client.post(
            '/api/tasks/999999/delete',
            headers=_auth(USER_A),
            json={'confirm': True},
        )
        assert r.status_code == 404

    def test_second_delete_is_404(self, client):
        tid = self._create_unfunded_owned_task()
        r1 = client.post(
            f'/api/tasks/{tid}/delete',
            headers=_auth(USER_A),
            json={'confirm': True},
        )
        assert r1.status_code == 200
        r2 = client.post(
            f'/api/tasks/{tid}/delete',
            headers=_auth(USER_A),
            json={'confirm': True},
        )
        assert r2.status_code == 404

    def test_unauthenticated_delete_rejected(self, client):
        tid = self._create_unfunded_owned_task()
        r = client.post(f'/api/tasks/{tid}/delete', json={'confirm': True})
        assert r.status_code == 401
        assert db.get_task(tid) is not None
