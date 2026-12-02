from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import Select, select
from sqlalchemy.orm import Session, selectinload

from app.api.dependencies.auth import get_current_user
from app.db.session import get_db
from app.models.expense import Expense
from app.models.reimbursement_request import ReimbursementRequest, ReimbursementRequestStatus
from app.models.store import StoreUserAssignment
from app.models.user import User, UserRole
from app.schemas.reimbursement_request import (
    ReimbursementRequestQueueItemRead,
    ReimbursementRequestRead,
)
from app.services.authorization_areas import (
    authorizer_has_global_authorization_area,
    request_has_authorization_area_for_user,
    request_has_authorization_visible_to_user,
)
from app.services.frontend_actions import available_actions_for_request
from app.services.reimbursement_validation import summarize_reimbursement_request
from app.services.work_queue_visibility import work_queue_visibility_condition

router = APIRouter()


ROLE_QUEUE_STATUSES: dict[UserRole, set[ReimbursementRequestStatus]] = {
    UserRole.store: {
        ReimbursementRequestStatus.draft,
        ReimbursementRequestStatus.correction_required,
    },
    UserRole.authorizer: {
        ReimbursementRequestStatus.submitted,
        ReimbursementRequestStatus.authorization_review,
    },
    UserRole.accountant: {
        ReimbursementRequestStatus.submitted,
        ReimbursementRequestStatus.authorized,
        ReimbursementRequestStatus.under_accounting_review,
    },
    UserRole.accounting_manager: {
        ReimbursementRequestStatus.accounting_reviewed,
        ReimbursementRequestStatus.accounting_manager_review,
        ReimbursementRequestStatus.direction_approved,
        ReimbursementRequestStatus.approved_for_payment,
    },
    UserRole.treasury: {
        ReimbursementRequestStatus.accounting_manager_approved,
        ReimbursementRequestStatus.treasury_review,
        ReimbursementRequestStatus.direction_approved,
        ReimbursementRequestStatus.approved_for_payment,
    },
    UserRole.director: {
        ReimbursementRequestStatus.direction_review,
        ReimbursementRequestStatus.direction_approved,
    },
}


GLOBAL_QUEUE_ROLES = {
    UserRole.accountant,
    UserRole.accounting_manager,
    UserRole.treasury,
    UserRole.director,
}


@router.get("/me", response_model=list[ReimbursementRequestQueueItemRead])
def list_my_work_queue(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    limit: Annotated[int, Query(ge=1, le=200)] = 200,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[ReimbursementRequestQueueItemRead]:
    statement = (
        select(ReimbursementRequest)
        .options(
            selectinload(ReimbursementRequest.store),
            selectinload(ReimbursementRequest.period),
            selectinload(ReimbursementRequest.expenses).selectinload(Expense.attachments),
            selectinload(ReimbursementRequest.expenses).selectinload(Expense.cfdi_validations),
            selectinload(ReimbursementRequest.expenses).selectinload(Expense.authorization_area),
        )
        .order_by(ReimbursementRequest.created_at.desc(), ReimbursementRequest.id.desc())
    )

    if current_user.role == UserRole.admin:
        statement = statement.where(
            ReimbursementRequest.status != ReimbursementRequestStatus.draft
        )
        return [
            _build_queue_item(request, current_user)
            for request in db.scalars(statement.limit(limit).offset(offset))
        ]

    statuses = ROLE_QUEUE_STATUSES.get(current_user.role, set())
    if not statuses:
        return []

    statement = statement.where(ReimbursementRequest.status.in_(statuses))
    statement = _scope_to_assigned_stores(statement, current_user, db)
    statement = statement.where(work_queue_visibility_condition(db, current_user))
    requests = [
        request
        for request in db.scalars(statement.limit(limit).offset(offset))
        if _request_is_visible_for_role(request, current_user, db)
    ]
    return [_build_queue_item(request, current_user) for request in requests]


def _scope_to_assigned_stores(
    statement: Select[tuple[ReimbursementRequest]],
    current_user: User,
    db: Session,
) -> Select[tuple[ReimbursementRequest]]:
    if current_user.role in GLOBAL_QUEUE_ROLES:
        return statement
    if (
        current_user.role == UserRole.authorizer
        and authorizer_has_global_authorization_area(db, current_user)
    ):
        return statement

    return statement.where(
        ReimbursementRequest.store_id.in_(
            select(StoreUserAssignment.store_id).where(
                StoreUserAssignment.user_id == current_user.id,
                StoreUserAssignment.role == current_user.role,
                StoreUserAssignment.is_active.is_(True),
            )
        )
    )


def _request_is_visible_for_role(
    request: ReimbursementRequest,
    current_user: User,
    db: Session,
) -> bool:
    summary = summarize_reimbursement_request(request)
    pending_authorization_ids = set(summary.missing_authorization_expense_ids)
    has_pending_authorization = bool(pending_authorization_ids)

    if (
        current_user.role == UserRole.authorizer
        and request.status == ReimbursementRequestStatus.submitted
    ):
        return request_has_authorization_visible_to_user(
            request,
            current_user,
            db,
            pending_expense_ids=pending_authorization_ids,
        )

    if (
        current_user.role == UserRole.authorizer
        and request.status == ReimbursementRequestStatus.authorization_review
    ):
        if has_pending_authorization:
            return request_has_authorization_visible_to_user(
                request,
                current_user,
                db,
                pending_expense_ids=pending_authorization_ids,
            )
        return request_has_authorization_area_for_user(request, current_user, db)

    if request.status != ReimbursementRequestStatus.submitted:
        return True

    if current_user.role == UserRole.accountant:
        return not has_pending_authorization

    return True


def _build_queue_item(
    request: ReimbursementRequest,
    current_user: User,
) -> ReimbursementRequestQueueItemRead:
    summary = summarize_reimbursement_request(request)
    return ReimbursementRequestQueueItemRead(
        **ReimbursementRequestRead.model_validate(request).model_dump(),
        store=request.store,
        period=request.period,
        calculated_total=summary.calculated_total,
        expense_count=summary.expense_count,
        available_actions=available_actions_for_request(
            request,
            actor=current_user,
            summary=summary,
        ),
    )
