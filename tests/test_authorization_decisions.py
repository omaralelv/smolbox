from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from conftest import actor_headers
from fastapi import HTTPException
from sqlalchemy import event, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from app.api.v1.endpoints.expenses import _authorize_expense_with_actor, _reject_expense_with_actor
from app.models.attachment import Attachment, AttachmentType
from app.models.audit_log import AuditLog
from app.models.authorization_area import AuthorizationArea, UserAuthorizationArea
from app.models.expense import Expense, ExpenseStatus
from app.models.reimbursement_request import ReimbursementRequest, ReimbursementRequestStatus
from app.models.store import StoreUserAssignment
from app.models.user import User, UserRole
from app.services.authorization_workflow import lock_request_for_authorization
from app.services.reimbursement_validation import summarize_reimbursement_request


@pytest.fixture
def flow(client, base_records, session_factory):
    with session_factory() as db:
        actors = {
            name: User(email=f"{name}@test.invalid", full_name=name, role=role)
            for name, role in {
                "admin": UserRole.admin, "store": UserRole.store,
                "systems": UserRole.authorizer, "hr": UserRole.authorizer,
                "systems2": UserRole.authorizer,
            }.items()
        }
        systems = AuthorizationArea(name="Sistemas", normalized_name="SISTEMAS")
        hr = AuthorizationArea(name="Recursos Humanos", normalized_name="RECURSOS HUMANOS")
        db.add_all([*actors.values(), systems, hr])
        db.flush()
        for name, area in [("systems", systems), ("systems2", systems), ("hr", hr)]:
            db.add(UserAuthorizationArea(user_id=actors[name].id, authorization_area_id=area.id))
        db.add(StoreUserAssignment(store_id=UUID(base_records["store_id"]),
                                   user_id=actors["store"].id, role=UserRole.store))
        request = db.get(ReimbursementRequest, UUID(base_records["request_id"]))
        request.status = ReimbursementRequestStatus.submitted
        request.reimbursement_ends_on = date(2026, 8, 7)
        expenses = []
        for amount, area in [("1000.00", systems), ("500.00", hr)]:
            expense = Expense(period_id=request.period_id, reimbursement_request_id=request.id,
                              merchant="Test", amount=Decimal(amount), currency="MXN",
                              spent_on=date(2026, 8, 7), category="Pasajes y Taxis",
                              status=ExpenseStatus.submitted, requires_authorization=True,
                              authorization_area_id=area.id)
            db.add(expense)
            db.flush()
            db.add(Attachment(expense_id=expense.id, attachment_type=AttachmentType.other,
                              filename="voucher.pdf", content_type="application/pdf",
                              storage_path=f"test/{expense.id}.pdf", size_bytes=10,
                              checksum_sha256="0" * 64))
            expenses.append(expense.id)
        db.commit()
        return {**base_records, "actors": {name: user.id for name, user in actors.items()},
                "areas": [systems.id, hr.id], "expenses": expenses}


def _decide(client, flow, actor, expense_index, action="authorize", **values):
    return client.post(
        f"/api/v1/expenses/{flow['expenses'][expense_index]}/{action}/me",
        headers=actor_headers(client, flow["actors"][actor]),
        json=values or ({"note": "Approved"} if action == "authorize" else {"reason": "Rejected"}),
    )


def _request(session_factory, flow):
    with session_factory() as db:
        request = lock_request_for_authorization(db, UUID(flow["request_id"]))
        summary = summarize_reimbursement_request(request)
        return request.status, request.reported_total, summary


@pytest.mark.parametrize("action", ["authorize", "reject", "remove", "transition"])
def test_legacy_decisions_require_session_and_reject_impersonation(client, flow, action):
    if action == "transition":
        path = f"/api/v1/reimbursement-requests/{flow['request_id']}/transition"
        values = {"target_status": "authorization_review"}
    else:
        path = f"/api/v1/expenses/{flow['expenses'][0]}/{action}"
        values = {"reason": "Rejected"} if action in {"reject", "remove"} else {"note": "Approved"}
    values["actor_user_id"] = str(flow["actors"]["admin"])
    assert client.post(path, json=values).status_code == 401
    response = client.post(path, json=values, headers=actor_headers(client, flow["actors"]["store"]))
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "ACTOR_SESSION_MISMATCH"


def test_multiple_areas_finish_atomically_without_frontend_transition(client, flow, session_factory):
    assert _decide(client, flow, "systems", 0).status_code == 200
    state, _, summary = _request(session_factory, flow)
    assert state == ReimbursementRequestStatus.authorization_review
    assert len(summary.missing_authorization_expense_ids) == 1
    queue = client.get("/api/v1/frontend/bandeja/me", headers=actor_headers(client, flow["actors"]["systems"]))
    assert queue.json() == []
    assert _decide(client, flow, "hr", 1).status_code == 200
    state, _, summary = _request(session_factory, flow)
    assert state == ReimbursementRequestStatus.authorized
    assert summary.ready_for_authorization_approval


def test_admin_open_is_neutral_but_explicit_approval_finishes_request(client, flow, session_factory):
    response = client.get(f"/api/v1/frontend/solicitudes/{flow['request_id']}/me",
                          headers=actor_headers(client, flow["actors"]["admin"]))
    assert response.status_code == 200
    assert _request(session_factory, flow)[0] == ReimbursementRequestStatus.submitted
    assert _decide(client, flow, "admin", 0).status_code == 200
    assert _decide(client, flow, "admin", 1).status_code == 200
    with session_factory() as db:
        request = db.get(ReimbursementRequest, UUID(flow["request_id"]))
        assert request.status == ReimbursementRequestStatus.authorized
        assert request.accounting_queue_status.value == "single"
        assert request.accounting_queue_taken_by_user_id is None


def test_approval_retries_keep_original_actor_timestamp_and_audit(client, flow, session_factory):
    first = _decide(client, flow, "systems", 0)
    assert first.status_code == 200
    for actor in ["systems", "systems2"]:
        retry = _decide(client, flow, actor, 0, note="Different retry note")
        assert retry.status_code == 200
        for field in ["authorized_at", "authorized_by_user_id", "authorization_note"]:
            assert retry.json()[field] == first.json()[field]
    assert _decide(client, flow, "hr", 1).status_code == 200
    assert _decide(client, flow, "systems", 0).status_code == 200
    with session_factory() as db:
        events = list(db.scalars(select(AuditLog).where(
            AuditLog.expense_id == flow["expenses"][0], AuditLog.action == "expense_authorized")))
        assert len(events) == 1
        assert db.get(ReimbursementRequest, UUID(flow["request_id"])).expense_content_revision == 2


def test_authorizer_cannot_decide_for_another_area(client, flow):
    assert _decide(client, flow, "systems", 1).status_code == 403
    assert _decide(client, flow, "hr", 0, "reject").status_code == 403


def test_conflicting_decision_does_not_replace_approval(client, flow, session_factory):
    assert _decide(client, flow, "systems", 0).status_code == 200
    assert _decide(client, flow, "systems2", 0, "reject").status_code == 409
    with session_factory() as db:
        expense = db.get(Expense, flow["expenses"][0])
        assert expense.status == ExpenseStatus.approved
        assert expense.authorized_by_user_id == flow["actors"]["systems"]


def test_stale_sessions_recalculate_rejections_and_close_empty_request(flow, session_factory, test_settings):
    with session_factory() as a, session_factory() as b:
        for db in [a, b]:
            request = lock_request_for_authorization(db, UUID(flow["request_id"]))
            assert len(request.expenses) == 2
            db.commit()
        for db, name, index in [(a, "systems", 0), (b, "hr", 1)]:
            expense = db.get(Expense, flow["expenses"][index])
            _reject_expense_with_actor(expense, actor=db.get(User, flow["actors"][name]),
                reason="Rejected", adjust_reported_total=True, require_store_assignment=True,
                db=db, settings=test_settings)
    state, total, summary = _request(session_factory, flow)
    assert state == ReimbursementRequestStatus.rejected
    assert total == summary.calculated_total == Decimal("0.00")


def test_stale_rejection_cannot_overwrite_approved_expense(flow, session_factory, test_settings):
    with session_factory() as a, session_factory() as b:
        lock_request_for_authorization(a, UUID(flow["request_id"]))
        lock_request_for_authorization(b, UUID(flow["request_id"]))
        expense_a = a.get(Expense, flow["expenses"][0])
        expense_b = b.get(Expense, flow["expenses"][0])
        assert expense_b.authorized_at is None
        _authorize_expense_with_actor(expense_a, actor=a.get(User, flow["actors"]["systems"]),
            note="Approved", require_store_assignment=True, db=a, settings=test_settings)
        with pytest.raises(HTTPException) as caught:
            _reject_expense_with_actor(expense_b, actor=b.get(User, flow["actors"]["systems2"]),
                reason="Rejected", adjust_reported_total=True, require_store_assignment=True,
                db=b, settings=test_settings)
        assert caught.value.status_code == 409
        b.rollback()


def test_rejection_retry_does_not_duplicate_audits_or_change_totals(client, flow, session_factory):
    assert _decide(client, flow, "systems", 0, "reject").status_code == 200
    assert _decide(client, flow, "systems", 0, "reject", reason="Retry").status_code == 200
    with session_factory() as db:
        events = list(db.scalars(select(AuditLog).where(
            AuditLog.expense_id == flow["expenses"][0],
            AuditLog.action == "expense_authorization_rejected")))
        assert len(events) == 1
        assert db.get(ReimbursementRequest, UUID(flow["request_id"])).reported_total == Decimal("500.00")


@pytest.mark.parametrize("failure", ["total", "evidence"])
def test_no_advance_when_global_validation_is_not_ready(client, flow, session_factory, failure):
    with session_factory() as db:
        if failure == "total":
            db.get(ReimbursementRequest, UUID(flow["request_id"])).reported_total = Decimal("2000.00")
        else:
            attachment = db.scalar(select(Attachment).where(Attachment.expense_id == flow["expenses"][0]))
            db.delete(attachment)
        db.commit()
    assert _decide(client, flow, "systems", 0).status_code == 200
    assert _decide(client, flow, "hr", 1).status_code == 200
    state, _, summary = _request(session_factory, flow)
    assert state == ReimbursementRequestStatus.authorization_review
    assert not summary.missing_authorization_expense_ids
    assert not summary.ready_for_authorization_approval


@pytest.mark.parametrize("path", ["/frontend/bandeja/me", "/work-queue/me"])
def test_queue_filters_area_before_limit_and_supports_pagination(client, flow, session_factory, path):
    with session_factory() as db:
        original = db.get(ReimbursementRequest, UUID(flow["request_id"]))
        original.created_at = datetime.now(UTC) - timedelta(days=1)
        for index in range(201):
            request = ReimbursementRequest(store_id=original.store_id, period_id=original.period_id,
                status=ReimbursementRequestStatus.authorization_review, reported_total=Decimal("100.00"),
                created_at=datetime.now(UTC) + timedelta(seconds=index))
            db.add(request)
            db.flush()
            db.add(Expense(period_id=request.period_id, reimbursement_request_id=request.id,
                merchant="Other area", amount=Decimal("100.00"), currency="MXN",
                spent_on=date(2026,8,7), requires_authorization=True,
                authorization_area_id=flow["areas"][1], status=ExpenseStatus.submitted))
        db.commit()
    headers = actor_headers(client, flow["actors"]["systems"])
    first = client.get(f"/api/v1{path}?limit=1&offset=0", headers=headers)
    assert first.status_code == 200, first.text
    rows = first.json()
    assert len(rows) == 1
    assert rows[0].get("backendId", rows[0]["id"]) == flow["request_id"]
    assert client.get(f"/api/v1{path}?limit=1&offset=1", headers=headers).json() == []


def test_transition_retries_do_not_duplicate_status_events(client, flow, session_factory):
    path = f"/api/v1/reimbursement-requests/{flow['request_id']}/transition/me"
    for actor in ["systems", "hr"]:
        response = client.post(path, headers=actor_headers(client, flow["actors"][actor]),
                               json={"target_status": "authorization_review"})
        assert response.status_code == 200, response.text
    with session_factory() as db:
        events = list(db.scalars(select(AuditLog).where(
            AuditLog.reimbursement_request_id == UUID(flow["request_id"]),
            AuditLog.action == "request_status_changed")))
        assert len(events) == 1


def test_failed_completion_rolls_back_expense_stage_and_audit(client, flow, session_factory, monkeypatch):
    def fail_completion(db, request, actor):
        db.flush()
        raise HTTPException(status_code=409, detail="Test completion failure")

    monkeypatch.setattr("app.api.v1.endpoints.expenses.finish_authorization_if_ready", fail_completion)
    response = _decide(client, flow, "systems", 0)
    assert response.status_code == 409
    with session_factory() as db:
        expense = db.get(Expense, flow["expenses"][0])
        assert expense.authorized_at is None
        assert expense.status == ExpenseStatus.submitted
        assert db.get(ReimbursementRequest, UUID(flow["request_id"])).status == ReimbursementRequestStatus.submitted
        assert not list(db.scalars(select(AuditLog).where(
            AuditLog.reimbursement_request_id == UUID(flow["request_id"]),
            AuditLog.action.in_({"expense_authorized", "request_status_changed", "request_expense_artifacts_invalidated"}))))


def test_partition_children_require_both_areas_and_preserve_parent_evidence(client, flow, session_factory):
    with session_factory() as db:
        parent = db.get(Expense, flow["expenses"][0])
        children = []
        for index, (amount, area) in enumerate([(Decimal("400.00"), flow["areas"][0]),
                                                (Decimal("600.00"), flow["areas"][1])], start=1):
            child = Expense(period_id=parent.period_id, reimbursement_request_id=parent.reimbursement_request_id,
                partition_parent_expense_id=parent.id, partition_index=index, partition_count=2,
                merchant="Partition", amount=amount, currency="MXN", spent_on=parent.spent_on,
                category="Pasajes y Taxis", requires_authorization=True, authorization_area_id=area,
                status=ExpenseStatus.submitted)
            db.add(child)
            db.flush()
            children.append(child.id)
        db.commit()
    for child, actor in zip(children, ["systems", "hr"]):
        response = client.post(f"/api/v1/expenses/{child}/authorize/me",
            headers=actor_headers(client, flow["actors"][actor]), json={"note": "Partition approved"})
        assert response.status_code == 200, response.text
        assert _request(session_factory, flow)[0] == ReimbursementRequestStatus.authorization_review
    assert _decide(client, flow, "hr", 1).status_code == 200
    state, total, summary = _request(session_factory, flow)
    assert state == ReimbursementRequestStatus.authorized
    assert total == summary.calculated_total == Decimal("1500.00")
    assert summary.expense_count == 3
    with session_factory() as db:
        assert db.get(Expense, flow["expenses"][0]).authorized_at is None


def test_audit_orders_expense_approval_before_request_completion(client, flow, session_factory):
    assert _decide(client, flow, "systems", 0).status_code == 200
    assert _decide(client, flow, "hr", 1).status_code == 200
    with session_factory() as db:
        expense_event = db.scalar(select(AuditLog).where(
            AuditLog.expense_id == flow["expenses"][1], AuditLog.action == "expense_authorized"))
        completion_event = db.scalar(select(AuditLog).where(
            AuditLog.reimbursement_request_id == UUID(flow["request_id"]),
            AuditLog.action == "request_status_changed", AuditLog.to_status == "authorized"))
        assert expense_event.created_at < completion_event.created_at


@pytest.mark.parametrize("action", ["authorize", "reject", "remove", "transition"])
def test_decisions_acquire_parent_row_lock_for_postgresql(client, flow, session_factory, action):
    with session_factory() as db:
        db.get(ReimbursementRequest, UUID(flow["request_id"])).status = ReimbursementRequestStatus.authorization_review
        db.commit()
    locks = []

    def capture(execution):
        if execution.is_select:
            sql = str(execution.statement.compile(dialect=postgresql.dialect()))
            if "FOR UPDATE" in sql:
                locks.append(sql)

    event.listen(Session, "do_orm_execute", capture)
    try:
        if action == "transition":
            response = client.post(f"/api/v1/reimbursement-requests/{flow['request_id']}/transition/me",
                headers=actor_headers(client, flow["actors"]["systems"]),
                json={"target_status": "authorization_review"})
        else:
            response = _decide(client, flow, "systems", 0, action)
        assert response.status_code == 200, response.text
        assert any("FROM reimbursement_requests" in sql for sql in locks)
    finally:
        event.remove(Session, "do_orm_execute", capture)
