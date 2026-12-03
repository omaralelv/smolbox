from sqlalchemy import and_, false, or_, select, true
from sqlalchemy.orm import Session, aliased

from app.models.authorization_area import AuthorizationArea
from app.models.expense import Expense, ExpenseStatus
from app.models.reimbursement_request import ReimbursementRequest, ReimbursementRequestStatus
from app.models.store import StoreUserAssignment
from app.models.user import User, UserRole
from app.services.authorization_areas import (
    SUPERVISOR_AUTHORIZATION_AREA_NORMALIZED,
    active_authorization_area_names_for_user,
)


def work_queue_visibility_condition(db: Session, user: User):
    child = aliased(Expense)
    active_children = select(child.id).where(
        child.partition_parent_expense_id == Expense.id,
        child.removed_at.is_(None),
        child.status.not_in({ExpenseStatus.removed, ExpenseStatus.rejected}),
    ).correlate(Expense).exists()
    pending = (
        select(Expense.id)
        .where(
            Expense.reimbursement_request_id == ReimbursementRequest.id,
            Expense.requires_authorization.is_(True),
            Expense.authorized_at.is_(None),
            Expense.amount > 0,
            Expense.removed_at.is_(None),
            Expense.status.not_in({ExpenseStatus.removed, ExpenseStatus.rejected}),
            ~active_children,
        )
        .correlate(ReimbursementRequest)
    )
    if user.role == UserRole.accountant:
        return or_(
            ReimbursementRequest.status != ReimbursementRequestStatus.submitted,
            ~pending.exists(),
        )
    if user.role != UserRole.authorizer:
        return true()

    assigned_store = select(StoreUserAssignment.id).where(
        StoreUserAssignment.store_id == ReimbursementRequest.store_id,
        StoreUserAssignment.user_id == user.id,
        StoreUserAssignment.role == UserRole.authorizer,
        StoreUserAssignment.is_active.is_(True),
    ).correlate(ReimbursementRequest).exists()
    active_areas = active_authorization_area_names_for_user(db, user)
    global_ids = [area for area, name in active_areas.items()
                  if name != SUPERVISOR_AUTHORIZATION_AREA_NORMALIZED]
    supervisor_ids = [area for area, name in active_areas.items()
                      if name == SUPERVISOR_AUTHORIZATION_AREA_NORMALIZED]
    global_access = Expense.authorization_area_id.in_(global_ids) if global_ids else false()
    if active_areas:
        supervisor_area = or_(
            Expense.authorization_area_id.is_(None),
            Expense.authorization_area_id.in_(supervisor_ids),
        ) if supervisor_ids else false()
    else:
        legacy_supervisor_area = select(AuthorizationArea.id).where(
            AuthorizationArea.normalized_name == SUPERVISOR_AUTHORIZATION_AREA_NORMALIZED,
        )
        supervisor_area = or_(
            Expense.authorization_area_id.is_(None),
            Expense.authorization_area_id.in_(legacy_supervisor_area),
        )
    area_access = or_(global_access, and_(assigned_store, supervisor_area))
    own_pending = pending.where(area_access).exists()
    own_authorization = select(Expense.id).where(
        Expense.reimbursement_request_id == ReimbursementRequest.id,
        Expense.requires_authorization.is_(True),
        area_access,
    ).correlate(ReimbursementRequest).exists()
    return or_(
        own_pending,
        and_(
            ReimbursementRequest.status == ReimbursementRequestStatus.authorization_review,
            ~pending.exists(),
            own_authorization,
        ),
    )
