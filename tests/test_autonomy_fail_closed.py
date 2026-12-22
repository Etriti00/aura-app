"""
The autonomy gate must fail closed: if the permission check errors or gives
no clear answer, the action is blocked instead of executed.
"""

from unittest.mock import MagicMock

import pytest

from controllers.autonomy_controller import AutonomyController
from core.agent_engine import AgentEngine
from core.key_vault import KeyVault
from core.orchestrator_engine import OrchestratorEngine
from database.schema import Agent, AgentTask


def _raising():
    ctrl = MagicMock()
    ctrl.check_permission.side_effect = RuntimeError("db is locked")
    return ctrl


def _returning(result):
    ctrl = MagicMock()
    ctrl.check_permission.return_value = result
    return ctrl


def _queue_raises():
    ctrl = _returning({"success": True, "data": {"allowed": False, "needs_approval": True}})
    ctrl.queue_for_approval.side_effect = RuntimeError("db is locked")
    return ctrl


def _queue_returns_error():
    ctrl = _returning({"success": True, "data": {"allowed": False, "needs_approval": True}})
    ctrl.queue_for_approval.return_value = {"success": False, "error": "db is locked"}
    return ctrl


BROKEN_CONTROLLERS = {
    "check_raises": _raising,
    "check_returns_error": lambda: _returning({"success": False, "error": "db is locked"}),
    "check_returns_empty": lambda: _returning({}),
    "check_returns_none": lambda: _returning(None),
    "queue_raises": _queue_raises,
    "queue_returns_error": _queue_returns_error,
}


@pytest.fixture(params=list(BROKEN_CONTROLLERS))
def broken_controller(request):
    return BROKEN_CONTROLLERS[request.param]()


def _agent_engine(db, controller):
    engine = AgentEngine(db, KeyVault())
    engine.autonomy_controller = controller
    engine.router_engine = MagicMock()
    with db.session_scope() as session:
        agent = Agent(name="TestBot", role="worker", identity_emoji="T",
                      model_tier="haiku", rank=3, status="idle")
        session.add(agent)
        session.flush()
        return engine, agent.id


class TestOrchestratorFailsClosed:

    def test_action_is_blocked(self, db_full, broken_controller):
        orch = OrchestratorEngine(db_full, KeyVault())
        result = orch._check_autonomy("send_email", {"autonomy": broken_controller})
        assert result is not None  # None means "allowed"
        assert result["success"] is False
        assert not result.get("approval_queued")

    def test_allowed_action_still_passes(self, db_full):
        orch = OrchestratorEngine(db_full, KeyVault())
        ctrl = _returning({"success": True, "data": {"allowed": True, "needs_approval": False}})
        assert orch._check_autonomy("send_email", {"autonomy": ctrl}) is None


class TestAgentEngineFailsClosed:

    def test_task_is_not_executed(self, db_full, broken_controller):
        engine, agent_id = _agent_engine(db_full, broken_controller)

        result = engine.run_task(agent_id, "send_email", {"lead_id": 1})

        assert result["success"] is False
        assert engine.router_engine.mock_calls == []

    def test_task_failed_and_agent_released(self, db_full, broken_controller):
        engine, agent_id = _agent_engine(db_full, broken_controller)

        engine.run_task(agent_id, "send_email", {"lead_id": 1})

        with db_full.session_scope() as session:
            task = session.query(AgentTask).filter_by(agent_id=agent_id).one()
            assert task.status == "failed"
            assert task.error
            agent = session.query(Agent).filter_by(id=agent_id).one()
            assert agent.status == "idle"
            assert agent.current_task is None


class TestUnreadableLevel:

    def test_unreadable_level_is_not_treated_as_supervised(self):
        """A failed settings read must not fall back to a looser level."""
        db = MagicMock()
        db.session_scope.side_effect = RuntimeError("db is locked")

        result = AutonomyController(db).check_permission("start_campaign")

        assert result["success"] is False
        assert "data" not in result
