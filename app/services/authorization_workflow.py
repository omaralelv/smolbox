from datetime import UTC, datetime
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models.audit_log import AuditActorType, AuditLog
from app.models.expense import Expense
from app.models.reimbursement_request import ReimbursementRequest, ReimbursementRequestStatus
from app.models.user import User
from app.services.reimbursement_validation import summarize_reimbursement_request
from app.services.workflow import WorkflowTransitionError, transition_reimbursement_request


def lock_request_for_authorization(db: Session, request_id: UUID) -> ReimbursementRequest | None:
    # Lock the parent before loading children so decisions in different areas serialize.
    return db.scalar(
        select(ReimbursementRequest)
        .where(ReimbursementRequest.id == request_id)
        .with_for_update()
        .execution_options(populate_existing=True)
        .options(
            selectinload(ReimbursementRequest.period),
            selectinload(ReimbursementRequest.expenses).selectinload(Expense.attachments),
            selectinload(ReimbursementRequest.expenses).selectinload(Expense.cfdi_validations),
            selectinload(ReimbursementRequest.expenses).selectinload(Expense.authorization_area),
        )
    )


def change_authorization_stage(
    db: Session,
    request: ReimbursementRequest,
    actor: User,
    target_status: ReimbursementRequestStatus,
) -> None:
    db.flush()
    summary = summarize_reimbursement_request(request)
    try:
        from_status, to_status = transition_reimbursement_request(
            request, actor=actor, target_status=target_status, summary=summary,
        )
    except WorkflowTransitionError as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": "INVALID_WORKFLOW_TRANSITION", "message": str(exc)},
        ) from exc
    db.add(AuditLog(
        reimbursement_request_id=request.id,
        actor_user_id=actor.id,
        actor_type=AuditActorType.user,
        action="request_status_changed",
        created_at=datetime.now(UTC),
        from_status=from_status.value,
        to_status=to_status.value,
        message=(
            "Revisi\u00f3n de autorizaci\u00f3n iniciada al resolver un gasto."
            if target_status == ReimbursementRequestStatus.authorization_review
            else "Autorizaci\u00f3n completa: no quedan gastos pendientes de ninguna \u00e1rea."
        ),
        event_payload={
            "automatic": True,
            "source": "expense_authorization",
            "authenticated": True,
            "ready_for_authorization_approval": summary.ready_for_authorization_approval,
            "pending_authorization_expense_ids": [
                str(expense_id) for expense_id in summary.missing_authorization_expense_ids
            ],
        },
    ))


def finish_authorization_if_ready(db: Session, request: ReimbursementRequest, actor: User) -> None:
    db.flush()
    if (
        request.status == ReimbursementRequestStatus.authorization_review
        and summarize_reimbursement_request(request).ready_for_authorization_approval
    ):
        change_authorization_stage(db, request, actor, ReimbursementRequestStatus.authorized)
