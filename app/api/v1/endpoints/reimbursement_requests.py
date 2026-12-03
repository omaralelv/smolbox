from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from typing import Annotated
from uuid import UUID
from zipfile import ZIP_DEFLATED, ZipFile
from zoneinfo import ZoneInfo

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    UploadFile,
    status,
)
from fastapi.responses import StreamingResponse
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.api.dependencies.auth import ensure_session_actor, get_current_user
from app.core.config import Settings, get_settings
from app.db.session import get_db
from app.models.attachment import Attachment, AttachmentType
from app.models.audit_log import AuditActorType, AuditLog
from app.models.cfdi_validation import CfdiValidation
from app.models.expense import Expense, ExpenseStatus
from app.models.payment import Payment, PaymentStatus
from app.models.period import Period, PeriodStatus
from app.models.reimbursement_request import ReimbursementRequest, ReimbursementRequestStatus
from app.models.store import Store
from app.models.user import User, UserRole
from app.schemas.attachment import AttachmentRead
from app.schemas.audit_log import AuditLogRead, FrontendAuditLogRead
from app.schemas.expense_import import ExpenseImportErrorRead, ExpenseImportResult
from app.schemas.payment import PaymentCreate, PaymentRead
from app.schemas.reimbursement_request import (
    AuthenticatedReimbursementRequestTransition,
    AuthenticatedSapPolicyPrepare,
    AutomatedReviewRead,
    ExpenseDetailRead,
    ReimbursementRequestCreate,
    ReimbursementRequestDetailRead,
    ReimbursementRequestRead,
    ReimbursementRequestTransition,
    ReimbursementRequestUpdate,
    ReimbursementValidationSummary,
    SapPolicyPrepare,
    SapPolicyRead,
)
from app.services.accounting_queue import mark_accounting_request_taken_on_open
from app.services.authorization_areas import (
    expense_is_visible_to_authorizer,
    request_has_authorization_area_for_user,
    request_has_authorization_visible_to_user,
)
from app.services.authorization_workflow import lock_request_for_authorization
from app.services.automation_review import build_automated_review
from app.services.email_notifications import send_payment_registered_email
from app.services.expense_authorization_rules import resolve_expense_authorization
from app.services.expense_import import ExpenseImportUnsupported, parse_expense_import
from app.services.file_validation import InvalidAttachment, detect_attachment_content_type
from app.services.frontend_actions import ACTION_LABELS, available_actions_for_request
from app.services.observation_history import OBSERVATION_ACTIONS, public_audit_event_condition
from app.services.permissions import user_can_transition_store_request
from app.services.reimbursement_periods import (
    ExpenseOutsideReimbursementPeriod,
    ReimbursementPeriodBoundaryUnavailable,
    actualizar_fecha_fin_reembolso,
    obtener_contexto_periodo_reembolso,
    outside_period_message,
    validate_expense_date_for_reimbursement,
)
from app.services.reimbursement_validation import summarize_reimbursement_request
from app.services.request_editability import is_request_editable
from app.services.request_expense_artifacts import (
    invalidate_request_expense_artifacts,
    policy_is_current,
)
from app.services.sap_policy import SapPolicyPreparationError, prepare_sap_policy_placeholder
from app.services.storage import (
    EmptyUpload,
    StorageService,
    UploadTooLarge,
    read_upload_limited,
)
from app.services.workflow import (
    REVIEW_STEP_RETURN_TARGETS,
    WorkflowTransitionError,
    transition_reimbursement_request,
)

router = APIRouter()
MEXICO_CITY_TZ = ZoneInfo("America/Mexico_City")

@router.post("/", response_model=ReimbursementRequestRead, status_code=status.HTTP_201_CREATED)
def create_reimbursement_request(
    request_in: ReimbursementRequestCreate,
    db: Annotated[Session, Depends(get_db)],
) -> ReimbursementRequest:
    store = db.get(Store, request_in.store_id)
    if store is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Store not found")

    period = db.get(Period, request_in.period_id)
    if period is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Period not found")
    if period.status == PeriodStatus.closed:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "PERIOD_CLOSED", "message": "The reimbursement period is closed"},
        )

    request_data = request_in.model_dump()
    folio = request_data.get("folio") or _generate_request_folio(store, db)
    try:
        period_context = obtener_contexto_periodo_reembolso(
            db,
            store.id,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": "INVALID_REIMBURSEMENT_PERIOD",
                "message": "No se pudo validar el periodo. Contacta a soporte.",
            },
        ) from exc

    request_data.update(
        {
            "folio": folio,
            "reimbursement_starts_on": period_context.current_starts_on,
            "reimbursement_ends_on": None,
            "previous_reimbursement_request_id": period_context.previous_request_id,
            "previous_reimbursement_starts_on": period_context.previous_starts_on,
            "previous_reimbursement_ends_on": period_context.previous_ends_on,
            "previous_reimbursement_amount": period_context.previous_amount,
        }
    )

    reimbursement_request = ReimbursementRequest(**request_data)
    db.add(reimbursement_request)
    try:
        db.flush()
        db.add(
            AuditLog(
                reimbursement_request_id=reimbursement_request.id,
                actor_type=AuditActorType.system,
                action="request_created",
                to_status=reimbursement_request.status.value,
                message="Reimbursement request created.",
            )
        )
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "DUPLICATE_REIMBURSEMENT_FOLIO",
                "message": "A request already exists with this folio",
            },
        ) from exc
    db.refresh(reimbursement_request)
    return reimbursement_request


@router.get("/", response_model=list[ReimbursementRequestRead])
def list_reimbursement_requests(
    db: Annotated[Session, Depends(get_db)],
    store_id: UUID | None = None,
    period_id: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[ReimbursementRequest]:
    statement = (
        select(ReimbursementRequest)
        .order_by(ReimbursementRequest.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    if store_id is not None:
        statement = statement.where(ReimbursementRequest.store_id == store_id)
    if period_id is not None:
        statement = statement.where(ReimbursementRequest.period_id == period_id)
    return list(db.scalars(statement))


@router.get("/{request_id}", response_model=ReimbursementRequestRead)
def get_reimbursement_request(
    request_id: UUID,
    db: Annotated[Session, Depends(get_db)],
) -> ReimbursementRequest:
    reimbursement_request = db.get(ReimbursementRequest, request_id)
    if reimbursement_request is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Reimbursement request not found",
        )
    return reimbursement_request


@router.get("/{request_id}/detail/me", response_model=ReimbursementRequestDetailRead)
def get_reimbursement_request_detail_as_current_user(
    request_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> ReimbursementRequestDetailRead:
    reimbursement_request = _get_request_detail_or_404(request_id, db)
    _ensure_request_visible_to_user(reimbursement_request, current_user, db)
    reimbursement_request = _mark_accounting_request_taken_if_needed(
        reimbursement_request,
        current_user,
        db,
    )
    return _build_request_detail(reimbursement_request, current_user, db)


@router.get("/{request_id}/invoices.zip/me")
def download_request_invoices_zip_as_current_user(
    request_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> StreamingResponse:
    reimbursement_request = _get_request_detail_or_404(request_id, db)
    _ensure_request_visible_to_user(reimbursement_request, current_user, db)

    invoice_attachments = _invoice_attachments_for_zip(
        reimbursement_request,
        current_user,
        db,
    )
    if not invoice_attachments:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "NO_INVOICE_ATTACHMENTS",
                "message": "No invoice attachments were found for this request.",
            },
        )

    zip_buffer = BytesIO()
    used_names: set[str] = set()
    upload_root = settings.upload_dir.resolve()

    with ZipFile(zip_buffer, mode="w", compression=ZIP_DEFLATED) as zip_file:
        for index, expense, attachment in invoice_attachments:
            file_path = (upload_root / Path(attachment.storage_path)).resolve()
            if not _is_relative_to(file_path, upload_root) or not file_path.is_file():
                continue

            archive_name = _unique_zip_name(
                        _invoice_zip_name(index, expense, attachment),
                        used_names,
                    )
            zip_file.write(file_path, archive_name)

    if not used_names:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "INVOICE_FILES_NOT_FOUND",
                "message": "Invoice files were not found on disk.",
            },
        )

    db.add(
        AuditLog(
            reimbursement_request_id=reimbursement_request.id,
            actor_user_id=current_user.id,
            action="download_invoices_zip",
            message="Downloaded invoices ZIP",
        )
    )
    db.commit()

    zip_buffer.seek(0)
    filename = f"{_safe_filename(reimbursement_request.folio or str(reimbursement_request.id))}-facturas.zip"
    return StreamingResponse(
        zip_buffer,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.patch("/{request_id}", response_model=ReimbursementRequestRead)
def update_reimbursement_request(
    request_id: UUID,
    request_in: ReimbursementRequestUpdate,
    db: Annotated[Session, Depends(get_db)],
) -> ReimbursementRequest:
    reimbursement_request = db.get(ReimbursementRequest, request_id)
    if reimbursement_request is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Reimbursement request not found",
        )

    _ensure_request_editable(reimbursement_request)
    updates = request_in.model_dump(exclude_unset=True)
    if "previous_reimbursement_ends_on" in updates:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": "REIMBURSEMENT_PERIOD_END_IMMUTABLE",
                "message": "No se puede modificar este campo.",
            },
        )
    starts_on = updates.get(
        "previous_reimbursement_starts_on",
        reimbursement_request.previous_reimbursement_starts_on,
    )
    ends_on = updates.get(
        "previous_reimbursement_ends_on",
        reimbursement_request.previous_reimbursement_ends_on,
    )
    if starts_on and ends_on and ends_on < starts_on:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                "previous_reimbursement_ends_on must be on or after "
                "previous_reimbursement_starts_on"
            ),
        )

    changed_fields = sorted(updates)
    for field, value in updates.items():
        setattr(reimbursement_request, field, value)

    if changed_fields:
        db.add(
            AuditLog(
                reimbursement_request_id=reimbursement_request.id,
                actor_type=AuditActorType.system,
                action="request_updated",
                message="Reimbursement request updated.",
                event_payload={"changed_fields": changed_fields},
            )
        )
    db.commit()
    db.refresh(reimbursement_request)
    return reimbursement_request


@router.get("/{request_id}/validation-summary", response_model=ReimbursementValidationSummary)
def get_reimbursement_validation_summary(
    request_id: UUID,
    db: Annotated[Session, Depends(get_db)],
) -> ReimbursementValidationSummary:
    statement = (
        select(ReimbursementRequest)
        .options(
            selectinload(ReimbursementRequest.period),
            selectinload(ReimbursementRequest.expenses).selectinload(Expense.attachments),
            selectinload(ReimbursementRequest.expenses).selectinload(Expense.cfdi_validations),
            selectinload(ReimbursementRequest.expenses).selectinload(Expense.authorization_area),
        )
        .where(ReimbursementRequest.id == request_id)
    )
    reimbursement_request = db.scalars(statement).first()
    if reimbursement_request is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Reimbursement request not found",
        )
    return summarize_reimbursement_request(reimbursement_request)


@router.post("/{request_id}/automated-review", response_model=AutomatedReviewRead)
def run_reimbursement_automated_review(
    request_id: UUID,
    db: Annotated[Session, Depends(get_db)],
) -> AutomatedReviewRead:
    statement = (
        select(ReimbursementRequest)
        .options(
            selectinload(ReimbursementRequest.period),
            selectinload(ReimbursementRequest.expenses).selectinload(Expense.attachments),
            selectinload(ReimbursementRequest.expenses).selectinload(Expense.cfdi_validations),
            selectinload(ReimbursementRequest.expenses).selectinload(Expense.authorization_area),
        )
        .where(ReimbursementRequest.id == request_id)
    )
    reimbursement_request = db.scalars(statement).first()
    if reimbursement_request is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Reimbursement request not found",
        )

    summary = summarize_reimbursement_request(reimbursement_request)
    review = build_automated_review(reimbursement_request, summary)
    db.add(
        AuditLog(
            reimbursement_request_id=reimbursement_request.id,
            actor_type=AuditActorType.system,
            action="automated_review_completed",
            message="Automatic validation flow completed.",
            event_payload={
                "overall_status": review.overall_status,
                "automatic_steps": [
                    {"code": step.code, "status": step.status, "blocking": step.blocking}
                    for step in review.automatic_steps
                ],
                "human_steps": [
                    {"code": step.code, "status": step.status, "blocking": step.blocking}
                    for step in review.human_steps
                ],
                "alert_codes": [issue.code for issue in review.alerts],
            },
        )
    )
    db.commit()
    return review


@router.post("/{request_id}/transition", response_model=ReimbursementRequestRead)
def transition_request(
    request_id: UUID,
    transition_in: ReimbursementRequestTransition,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> ReimbursementRequest:
    actor = ensure_session_actor(current_user, transition_in.actor_user_id)
    return _transition_request_with_actor(
        request_id,
        actor=actor,
        target_status=transition_in.target_status,
        note=transition_in.note,
        action_key=transition_in.action_key,
        authenticated=True,
        db=db,
    )


@router.post("/{request_id}/transition/me", response_model=ReimbursementRequestRead)
def transition_request_as_current_user(
    request_id: UUID,
    transition_in: AuthenticatedReimbursementRequestTransition,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> ReimbursementRequest:
    return _transition_request_with_actor(
        request_id,
        actor=current_user,
        target_status=transition_in.target_status,
        note=transition_in.note,
        action_key=transition_in.action_key,
        authenticated=True,
        db=db,
    )


@router.post("/{request_id}/sap-policy/prepare", response_model=SapPolicyRead)
def prepare_reimbursement_request_sap_policy(
    request_id: UUID,
    policy_in: SapPolicyPrepare,
    db: Annotated[Session, Depends(get_db)],
) -> SapPolicyRead:
    reimbursement_request = db.get(ReimbursementRequest, request_id)
    if reimbursement_request is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Reimbursement request not found",
        )

    actor = db.get(User, policy_in.actor_user_id)
    if actor is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Actor user not found")
    if not user_can_transition_store_request(db, actor, reimbursement_request.store_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "STORE_ASSIGNMENT_REQUIRED",
                "message": "Actor must be assigned to the request store for this action",
            },
        )

    return _prepare_sap_policy_with_actor(
        reimbursement_request,
        actor=actor,
        reference=policy_in.reference,
        note=policy_in.note,
        authenticated=False,
        db=db,
    )


@router.post("/{request_id}/sap-policy/prepare/me", response_model=SapPolicyRead)
def prepare_reimbursement_request_sap_policy_as_current_user(
    request_id: UUID,
    policy_in: AuthenticatedSapPolicyPrepare,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> SapPolicyRead:
    reimbursement_request = db.get(ReimbursementRequest, request_id)
    if reimbursement_request is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Reimbursement request not found",
        )
    return _prepare_sap_policy_with_actor(
        reimbursement_request,
        actor=current_user,
        reference=policy_in.reference,
        note=policy_in.note,
        authenticated=True,
        db=db,
    )


@router.get("/{request_id}/payments", response_model=list[PaymentRead])
def list_reimbursement_request_payments(
    request_id: UUID,
    db: Annotated[Session, Depends(get_db)],
) -> list[Payment]:
    if db.get(ReimbursementRequest, request_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Reimbursement request not found",
        )
    return list(
        db.scalars(
            select(Payment)
            .where(Payment.reimbursement_request_id == request_id)
            .order_by(Payment.created_at.desc())
        )
    )


@router.post("/{request_id}/payments/me", response_model=PaymentRead, status_code=status.HTTP_201_CREATED)
def record_reimbursement_request_payment_as_current_user(
    request_id: UUID,
    payment_in: PaymentCreate,
    background_tasks: BackgroundTasks,
    settings: Annotated[Settings, Depends(get_settings)],
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> Payment:
    reimbursement_request = db.get(ReimbursementRequest, request_id)
    if reimbursement_request is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Reimbursement request not found",
        )
    if current_user.role not in {
        UserRole.accounting_manager,
        UserRole.treasury,
        UserRole.admin,
    }:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "FORBIDDEN_ROLE",
                "message": f"Role {current_user.role.value} cannot record payments",
            },
        )
    if not user_can_transition_store_request(db, current_user, reimbursement_request.store_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "STORE_ASSIGNMENT_REQUIRED",
                "message": "Actor must be assigned to the request store for this action",
            },
        )
    existing_paid_payment = db.scalar(
        select(Payment.id).where(
            Payment.reimbursement_request_id == reimbursement_request.id,
            Payment.status == PaymentStatus.paid,
        )
    )
    if (
        reimbursement_request.status == ReimbursementRequestStatus.paid
        or existing_paid_payment is not None
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "PAYMENT_ALREADY_RECORDED",
                "message": "This request already has a recorded payment",
                "suggestion": "Open the payment history instead of recording a second payment.",
            },
        )
    if reimbursement_request.status != ReimbursementRequestStatus.approved_for_payment:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "REQUEST_NOT_APPROVED_FOR_PAYMENT",
                "message": "Payments can only be recorded after payment approval",
            },
        )

    summary = summarize_reimbursement_request(reimbursement_request)
    expected_amount = summary.calculated_total.quantize(Decimal("0.01"))
    payment_amount = (payment_in.amount or expected_amount).quantize(Decimal("0.01"))
    if summary.expense_count == 0 or expected_amount <= Decimal("0.00"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "NO_PAYABLE_EXPENSES",
                "message": "The request does not have an approved amount to pay",
            },
        )
    payment_currency = payment_in.currency.upper()
    expected_currency = _active_request_currency(reimbursement_request)
    if payment_currency != expected_currency:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "PAYMENT_CURRENCY_MISMATCH",
                "message": "Payment currency must match the approved request currency",
                "expected_currency": expected_currency,
                "received_currency": payment_currency,
            },
        )
    if payment_amount != expected_amount:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "PAYMENT_AMOUNT_MISMATCH",
                "message": "Payment amount must match the approved request total",
                "expected_amount": str(expected_amount),
                "received_amount": str(payment_amount),
            },
        )
    now = datetime.now(UTC)
    payment = Payment(
        reimbursement_request_id=reimbursement_request.id,
        amount=payment_amount,
        currency=payment_currency,
        payment_method=payment_in.payment_method,
        reference=payment_in.reference,
        note=payment_in.note,
        status=PaymentStatus.paid,
        paid_at=now,
        paid_by_user_id=current_user.id,
    )
    reimbursement_request.status = ReimbursementRequestStatus.paid
    reimbursement_request.paid_at = now
    db.add(payment)
    _add_button_selected_audit_event(
        db,
        reimbursement_request=reimbursement_request,
        actor=current_user,
        action_key="record_payment",
        authenticated=True,
    )
    db.add(
        AuditLog(
            reimbursement_request_id=reimbursement_request.id,
            actor_user_id=current_user.id,
            actor_type=AuditActorType.user,
            action="payment_recorded",
            from_status=ReimbursementRequestStatus.approved_for_payment.value,
            to_status=ReimbursementRequestStatus.paid.value,
            message=payment_in.note or "Payment recorded.",
            event_payload={
                "amount": str(payment_amount),
                "currency": payment_currency,
                "payment_method": payment_in.payment_method,
                "reference": payment_in.reference,
            },
        )
    )
    db.commit()
    db.refresh(payment)

    store = db.get(Store, reimbursement_request.store_id)
    payment_paid_at = payment.paid_at
    if payment_paid_at.tzinfo is None:
        payment_paid_at = payment_paid_at.replace(tzinfo=UTC)
    background_tasks.add_task(
        send_payment_registered_email,
        settings,
        payment_id=str(payment.id),
        store_id=str(reimbursement_request.store_id),
        to_address=store.contact_email if store else None,
        store_name=store.name if store else "",
        request_ref=reimbursement_request.folio or f"Solicitud {str(reimbursement_request.id)[:8]}",
        amount=str(payment.amount),
        currency=payment.currency,
        paid_at=payment_paid_at.astimezone(MEXICO_CITY_TZ).strftime("%d/%m/%Y %H:%M"),
        reference=payment.reference,
    )
    return payment


@router.get("/{request_id}/audit-events", response_model=list[FrontendAuditLogRead])
def list_reimbursement_request_audit_events(
    request_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    observations_only: bool = False,
) -> list[FrontendAuditLogRead]:
    reimbursement_request = db.get(ReimbursementRequest, request_id)
    if reimbursement_request is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Reimbursement request not found",
        )

    _ensure_request_visible_to_user(reimbursement_request, current_user, db)
    statement = select(AuditLog, User).outerjoin(User, AuditLog.actor_user_id == User.id).where(
        AuditLog.reimbursement_request_id == request_id,
    )
    if observations_only:
        statement = statement.where(
            AuditLog.action.in_(OBSERVATION_ACTIONS),
            AuditLog.expense_id.is_not(None),
            AuditLog.message.is_not(None),
            AuditLog.message != "",
        )
    if current_user.role in {UserRole.store, UserRole.authorizer}:
        statement = statement.where(public_audit_event_condition())
    if current_user.role == UserRole.authorizer:
        visible_ids = {
            expense.id for expense in reimbursement_request.expenses
            if expense_is_visible_to_authorizer(
                db, current_user, expense, store_id=reimbursement_request.store_id,
            )
        }
        visible_ids.update(
            expense.partition_parent_expense_id
            for expense in reimbursement_request.expenses
            if expense.id in visible_ids and expense.partition_parent_expense_id is not None
        )
        statement = statement.where(or_(
            AuditLog.expense_id.is_(None), AuditLog.expense_id.in_(visible_ids),
        ))
    statement = statement.order_by(
        AuditLog.created_at.desc(), AuditLog.id.desc(),
    ).limit(limit).offset(offset)
    expenses_by_id = {expense.id: expense for expense in reimbursement_request.expenses}
    return [
        FrontendAuditLogRead(
            **AuditLogRead.model_validate(event).model_dump(),
            actor_role=(event.event_payload or {}).get("actor_role") or (actor.role.value if actor else None),
            actor_name=(event.event_payload or {}).get("actor_name") or (actor.full_name if actor else None),
            request_folio=reimbursement_request.folio,
            expense_parent_id=expense.partition_parent_expense_id if expense else None,
            expense_partition_index=expense.partition_index if expense else None,
            expense_partition_count=expense.partition_count if expense else None,
            expense_archived=bool(expense and (
                expense.removed_at is not None
                or expense.status in {ExpenseStatus.removed, ExpenseStatus.rejected}
            )),
        )
        for event, actor in db.execute(statement)
        for expense in [expenses_by_id.get(event.expense_id)]
    ]


@router.post(
    "/{request_id}/expenses/import",
    response_model=ExpenseImportResult,
    status_code=status.HTTP_201_CREATED,
)
async def import_reimbursement_request_expenses(
    request_id: UUID,
    file: Annotated[UploadFile, File()],
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    dry_run: Annotated[bool, Form()] = False,
) -> ExpenseImportResult:
    statement = (
        select(ReimbursementRequest)
        .options(selectinload(ReimbursementRequest.period))
        .where(ReimbursementRequest.id == request_id)
    )
    reimbursement_request = db.scalars(statement).first()
    if reimbursement_request is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Reimbursement request not found",
        )

    _ensure_request_editable(reimbursement_request)
    if reimbursement_request.period.status == PeriodStatus.closed:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "PERIOD_CLOSED", "message": "The reimbursement period is closed"},
        )

    try:
        content = await read_upload_limited(file, settings.max_upload_bytes)
    except EmptyUpload as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except UploadTooLarge as exc:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=str(exc),
        ) from exc

    try:
        content_type = detect_attachment_content_type(
            file.filename or "expense-import.xlsx",
            content,
            AttachmentType.cash_box_format,
        )
        parsed_rows, row_errors = parse_expense_import(content, file.filename or "expense-import.xlsx")
    except InvalidAttachment as exc:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=str(exc),
        ) from exc
    except ExpenseImportUnsupported as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "IMPORT_FILE_NOT_READABLE", "message": str(exc)},
        ) from exc

    errors = [
        ExpenseImportErrorRead(
            row_number=error.row_number,
            field=error.field,
            message=error.message,
        )
        for error in row_errors
    ]

    try:
        for row in parsed_rows:
            validate_expense_date_for_reimbursement(
                row.spent_on,
                previous_ends_on=(
                    reimbursement_request.previous_reimbursement_ends_on
                ),
            )
    except ExpenseOutsideReimbursementPeriod:
        errors.extend(
            ExpenseImportErrorRead(
                row_number=row.row_number,
                field="spent_on",
                message=outside_period_message(
                    reimbursement_request.previous_reimbursement_ends_on
                ),
            )
            for row in parsed_rows
            if reimbursement_request.previous_reimbursement_ends_on is not None
            and row.spent_on < reimbursement_request.previous_reimbursement_ends_on
        )
    except ReimbursementPeriodBoundaryUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "REIMBURSEMENT_PERIOD_UNAVAILABLE",
                "message": "No se pudo validar el periodo. Contacta a soporte.",
            },
        ) from exc

    if not parsed_rows and not errors:
        errors.append(
            ExpenseImportErrorRead(
                row_number=1,
                field="file",
                message="No expense rows found",
            )
        )

    if errors:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": "IMPORT_VALIDATION_FAILED",
                "message": "The file contains rows that cannot be imported",
                "errors": [error.model_dump(mode="json") for error in errors],
            },
        )

    if dry_run:
        return ExpenseImportResult(
            request_id=reimbursement_request.id,
            imported_count=len(parsed_rows),
            dry_run=True,
            attachment_id=None,
            expenses=[],
            errors=[],
        )

    storage = StorageService(settings.upload_dir, settings.max_upload_bytes)
    stored = storage.save_bytes(
        content,
        filename=file.filename or "expense-import.xlsx",
        reimbursement_request_id=request_id,
    )
    attachment = Attachment(
        reimbursement_request_id=reimbursement_request.id,
        attachment_type=AttachmentType.cash_box_format,
        filename=stored.filename,
        content_type=content_type,
        storage_path=stored.storage_path,
        size_bytes=stored.size_bytes,
        checksum_sha256=stored.checksum_sha256,
    )
    expenses = []
    for row in parsed_rows:
        authorization_decision = resolve_expense_authorization(
            db,
            explicit=row.requires_authorization,
            category=row.category,
            amount=row.amount,
            description=row.description,
            merchant=row.merchant,
            store_code=reimbursement_request.store.code if reimbursement_request.store else None,
        )
        expenses.append(
            Expense(
                period_id=reimbursement_request.period_id,
                reimbursement_request_id=reimbursement_request.id,
                merchant=row.merchant,
                amount=row.amount,
                currency=row.currency,
                spent_on=row.spent_on,
                category=row.category,
                description=row.description,
                supplier_tax_id=row.supplier_tax_id,
                requires_authorization=authorization_decision.requires_authorization,
                authorization_area_id=authorization_decision.authorization_area_id,
            ),
        )

    try:
        db.add(attachment)
        for expense in expenses:
            db.add(expense)
        db.flush()
        actualizar_fecha_fin_reembolso(db, reimbursement_request)
        if expenses:
            invalidate_request_expense_artifacts(
                db,
                reimbursement_request,
                settings,
                reason="Expense import changed the request contents.",
            )
        db.add(
            AuditLog(
                reimbursement_request_id=reimbursement_request.id,
                actor_type=AuditActorType.system,
                action="expenses_imported",
                message=f"{len(expenses)} expenses imported from {stored.filename}.",
                event_payload={
                    "attachment_id": str(attachment.id),
                    "filename": stored.filename,
                    "imported_count": len(expenses),
                },
            )
        )
        db.commit()
    except Exception:
        db.rollback()
        storage.delete(stored.storage_path)
        raise

    db.refresh(attachment)
    for expense in expenses:
        db.refresh(expense)

    return ExpenseImportResult(
        request_id=reimbursement_request.id,
        imported_count=len(expenses),
        dry_run=False,
        attachment_id=attachment.id,
        expenses=expenses,
        errors=[],
    )


@router.post(
    "/{request_id}/attachments",
    response_model=AttachmentRead,
    status_code=status.HTTP_201_CREATED,
)
async def upload_reimbursement_request_attachment(
    request_id: UUID,
    file: Annotated[UploadFile, File()],
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    attachment_type: Annotated[AttachmentType, Form()] = AttachmentType.cash_box_format,
) -> Attachment:
    reimbursement_request = db.get(ReimbursementRequest, request_id)
    if reimbursement_request is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Reimbursement request not found",
        )

    if attachment_type != AttachmentType.cash_box_format:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Request-level attachments must use the cash_box_format type",
        )

    _ensure_request_editable(reimbursement_request)

    storage = StorageService(settings.upload_dir, settings.max_upload_bytes)
    try:
        content = await read_upload_limited(file, settings.max_upload_bytes)
    except EmptyUpload as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except UploadTooLarge as exc:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=str(exc),
        ) from exc

    try:
        content_type = detect_attachment_content_type(
            file.filename or "upload",
            content,
            attachment_type,
        )
    except InvalidAttachment as exc:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=str(exc),
        ) from exc

    stored = storage.save_bytes(
        content,
        filename=file.filename or "upload",
        reimbursement_request_id=request_id,
    )
    attachment = Attachment(
        reimbursement_request_id=reimbursement_request.id,
        attachment_type=attachment_type,
        filename=stored.filename,
        content_type=content_type,
        storage_path=stored.storage_path,
        size_bytes=stored.size_bytes,
        checksum_sha256=stored.checksum_sha256,
    )
    db.add(attachment)
    db.add(
        AuditLog(
            reimbursement_request_id=reimbursement_request.id,
            actor_type=AuditActorType.system,
            action="request_attachment_uploaded",
            message=f"Attachment uploaded: {stored.filename}",
            event_payload={
                "attachment_type": attachment_type.value,
                "size_bytes": stored.size_bytes,
                "checksum_sha256": stored.checksum_sha256,
            },
        )
    )
    try:
        db.commit()
    except Exception:
        db.rollback()
        storage.delete(stored.storage_path)
        raise
    db.refresh(attachment)
    return attachment


@router.post(
    "/{request_id}/reimbursement-excel/me",
    response_model=AttachmentRead,
    status_code=status.HTTP_201_CREATED,
)
async def upload_reimbursement_excel_as_current_user(
    request_id: UUID,
    file: Annotated[UploadFile, File()],
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> Attachment:
    reimbursement_request = db.get(ReimbursementRequest, request_id)
    if reimbursement_request is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Reimbursement request not found",
        )

    if not user_can_transition_store_request(db, current_user, reimbursement_request.store_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "STORE_ASSIGNMENT_REQUIRED",
                "message": "Actor must be assigned to the request store",
            },
        )

    if not policy_is_current(reimbursement_request):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "CURRENT_POLICY_REQUIRED",
                "message": (
                    "Descarga la póliza de la versión actual de la solicitud "
                    "antes de cargar el reembolso."
                ),
            },
        )

    try:
        content = await read_upload_limited(file, settings.max_upload_bytes)
    except EmptyUpload as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except UploadTooLarge as exc:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=str(exc),
        ) from exc

    try:
        content_type = detect_attachment_content_type(
            file.filename or "reembolso.xlsx",
            content,
            AttachmentType.cash_box_format,
        )
    except InvalidAttachment as exc:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=str(exc),
        ) from exc

    storage = StorageService(settings.upload_dir, settings.max_upload_bytes)
    stored = storage.save_bytes(
        content,
        filename=file.filename or "reembolso.xlsx",
        reimbursement_request_id=request_id,
    )
    attachment = Attachment(
        reimbursement_request_id=reimbursement_request.id,
        attachment_type=AttachmentType.cash_box_format,
        filename=stored.filename,
        content_type=content_type,
        storage_path=stored.storage_path,
        size_bytes=stored.size_bytes,
        checksum_sha256=stored.checksum_sha256,
    )
    audit_now = datetime.now(UTC)
    db.add(attachment)
    db.flush()
    reimbursement_request.reimbursement_excel_revision = (
        reimbursement_request.expense_content_revision
    )
    reimbursement_request.artifacts_refresh_required = False
    db.add(
        AuditLog(
            reimbursement_request_id=reimbursement_request.id,
            actor_user_id=current_user.id,
            actor_type=AuditActorType.user,
            action="reimbursement_excel_uploaded",
            message=f"Excel de reembolso cargado: {stored.filename}",
            created_at=audit_now,
            event_payload={
                "attachment_type": AttachmentType.cash_box_format.value,
                "attachment_id": str(attachment.id),
                "expense_content_revision": reimbursement_request.expense_content_revision,
                "filename": stored.filename,
                "size_bytes": stored.size_bytes,
                "checksum_sha256": stored.checksum_sha256,
            },
        )
    )
    try:
        db.commit()
    except Exception:
        db.rollback()
        storage.delete(stored.storage_path)
        raise
    db.refresh(attachment)
    return attachment


def _transition_request_with_actor(
    request_id: UUID,
    *,
    actor: User,
    target_status: ReimbursementRequestStatus,
    note: str | None,
    action_key: str | None,
    authenticated: bool,
    db: Session,
) -> ReimbursementRequest:
    reimbursement_request = lock_request_for_authorization(db, request_id)
    if reimbursement_request is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Reimbursement request not found",
        )

    if _should_sync_reported_total_before_submission(
        reimbursement_request,
        actor=actor,
        target_status=target_status,
    ):
        reimbursement_request.reported_total = _active_request_expense_total(
            reimbursement_request,
        )
        db.flush()

    summary = summarize_reimbursement_request(reimbursement_request)
    if (
        reimbursement_request.status == target_status
        and target_status in {
            ReimbursementRequestStatus.authorization_review,
            ReimbursementRequestStatus.authorized,
        }
        and actor.is_active
        and (
            actor.role == UserRole.admin
            or (
                actor.role == UserRole.authorizer
                and request_has_authorization_area_for_user(reimbursement_request, actor, db)
            )
        )
    ):
        return reimbursement_request
    if not user_can_transition_store_request(
        db,
        actor,
        reimbursement_request.store_id,
    ) and not _authorizer_can_transition_by_area_without_store_assignment(
        reimbursement_request,
        actor=actor,
        target_status=target_status,
        summary=summary,
        db=db,
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "STORE_ASSIGNMENT_REQUIRED",
                "message": "Actor must be assigned to the request store for this transition",
            },
        )
    if _is_duplicate_rejected_transition(
        reimbursement_request,
        actor=actor,
        target_status=target_status,
        summary=summary,
    ):
        return reimbursement_request

    _ensure_authorization_transition_area_allowed(
        reimbursement_request,
        actor=actor,
        target_status=target_status,
        summary=summary,
        db=db,
    )
    try:
        from_status, to_status = transition_reimbursement_request(
            reimbursement_request,
            actor=actor,
            target_status=target_status,
            summary=summary,
        )
    except WorkflowTransitionError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "INVALID_WORKFLOW_TRANSITION", "message": str(exc)},
        ) from exc

    if to_status == ReimbursementRequestStatus.correction_required:
        reimbursement_request.correction_requested_at = datetime.now(UTC)
        reimbursement_request.correction_requested_by_user_id = actor.id
        reimbursement_request.correction_return_status = from_status
        reimbursement_request.correction_reason = note
    elif _is_review_step_return(from_status, to_status):
        reimbursement_request.correction_requested_at = datetime.now(UTC)
        reimbursement_request.correction_requested_by_user_id = actor.id
        reimbursement_request.correction_return_status = to_status
        reimbursement_request.correction_reason = note

    audit_now = datetime.now(UTC)
    _add_button_selected_audit_event(
        db,
        reimbursement_request=reimbursement_request,
        actor=actor,
        action_key=action_key,
        authenticated=authenticated,
        created_at=audit_now,
    )
    db.add(
        AuditLog(
            reimbursement_request_id=reimbursement_request.id,
            actor_user_id=actor.id,
            actor_type=AuditActorType.user,
            action="request_status_changed",
            from_status=from_status.value,
            to_status=to_status.value,
            message=note,
            created_at=audit_now + timedelta(microseconds=1),
            event_payload={
                "ready_for_submission": summary.ready_for_submission,
                "ready_for_authorization_approval": summary.ready_for_authorization_approval,
                "ready_for_accounting_approval": summary.ready_for_accounting_approval,
                "authenticated": authenticated,
            },
        )
    )
    db.commit()
    db.refresh(reimbursement_request)
    return reimbursement_request


def _add_button_selected_audit_event(
    db: Session,
    *,
    reimbursement_request: ReimbursementRequest,
    actor: User,
    action_key: str | None,
    authenticated: bool,
    created_at: datetime | None = None,
) -> None:
    if not action_key:
        return

    button_label = ACTION_LABELS.get(action_key, action_key)
    db.add(
        AuditLog(
            reimbursement_request_id=reimbursement_request.id,
            actor_user_id=actor.id,
            actor_type=AuditActorType.user,
            action="button_selected",
            message=f"Botón seleccionado: {button_label}.",
            created_at=created_at,
            event_payload={
                "action_key": action_key,
                "button_label": button_label,
                "request_status": reimbursement_request.status.value,
                "authenticated": authenticated,
            },
        )
    )


def _is_duplicate_rejected_transition(
    reimbursement_request: ReimbursementRequest,
    *,
    actor: User,
    target_status: ReimbursementRequestStatus,
    summary: ReimbursementValidationSummary,
) -> bool:
    return (
        reimbursement_request.status == ReimbursementRequestStatus.rejected
        and target_status == ReimbursementRequestStatus.rejected
        and summary.expense_count == 0
        and actor.role
        in {
            UserRole.authorizer,
            UserRole.accountant,
            UserRole.accounting_manager,
            UserRole.treasury,
            UserRole.director,
            UserRole.admin,
        }
    )


def _ensure_authorization_transition_area_allowed(
    reimbursement_request: ReimbursementRequest,
    *,
    actor: User,
    target_status: ReimbursementRequestStatus,
    summary: ReimbursementValidationSummary,
    db: Session,
) -> None:
    if actor.role != UserRole.authorizer:
        return

    if target_status == ReimbursementRequestStatus.authorization_review:
        pending_authorization_ids = set(summary.missing_authorization_expense_ids)
        if not pending_authorization_ids:
            return
        has_area_access = request_has_authorization_visible_to_user(
            reimbursement_request,
            actor,
            db,
            pending_expense_ids=pending_authorization_ids,
        )
    elif (
        reimbursement_request.status == ReimbursementRequestStatus.authorization_review
        and target_status
        in {
            ReimbursementRequestStatus.authorized,
            ReimbursementRequestStatus.rejected,
        }
    ):
        has_area_access = request_has_authorization_area_for_user(
            reimbursement_request,
            actor,
            db,
        )
    else:
        return

    if has_area_access:
        return

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "code": "AUTHORIZATION_AREA_FORBIDDEN",
            "message": "Actor cannot transition this authorization area.",
        },
    )


def _authorizer_can_transition_by_area_without_store_assignment(
    reimbursement_request: ReimbursementRequest,
    *,
    actor: User,
    target_status: ReimbursementRequestStatus,
    summary: ReimbursementValidationSummary,
    db: Session,
) -> bool:
    if actor.role != UserRole.authorizer:
        return False

    if target_status == ReimbursementRequestStatus.authorization_review:
        pending_authorization_ids = set(summary.missing_authorization_expense_ids)
        return request_has_authorization_visible_to_user(
            reimbursement_request,
            actor,
            db,
            pending_expense_ids=pending_authorization_ids,
        )

    if (
        reimbursement_request.status == ReimbursementRequestStatus.authorization_review
        and target_status
        in {
            ReimbursementRequestStatus.authorized,
            ReimbursementRequestStatus.rejected,
        }
    ):
        return request_has_authorization_area_for_user(reimbursement_request, actor, db)

    return False


def _authorizer_can_view_request_by_area_without_store_assignment(
    reimbursement_request: ReimbursementRequest,
    current_user: User,
    db: Session,
) -> bool:
    if current_user.role != UserRole.authorizer:
        return False
    if reimbursement_request.status not in {
        ReimbursementRequestStatus.submitted,
        ReimbursementRequestStatus.authorization_review,
    }:
        return False

    summary = summarize_reimbursement_request(reimbursement_request)
    pending_authorization_ids = set(summary.missing_authorization_expense_ids)
    if pending_authorization_ids:
        return request_has_authorization_visible_to_user(
            reimbursement_request,
            current_user,
            db,
            pending_expense_ids=pending_authorization_ids,
        )
    return request_has_authorization_area_for_user(
        reimbursement_request,
        current_user,
        db,
    )


def _generate_request_folio(store: Store, db: Session) -> str:
    prefix = f"{store.code}-{datetime.now(MEXICO_CITY_TZ).date():%d%m%Y}"
    existing_folios = db.scalars(
        select(ReimbursementRequest.folio).where(
            ReimbursementRequest.folio.is_not(None),
            ReimbursementRequest.folio.like(f"{prefix}%"),
        )
    )
    highest_sequence = 0
    for folio in existing_folios:
        if folio is None or not folio.startswith(prefix):
            continue
        suffix = folio.removeprefix(prefix)
        if suffix.isdecimal():
            highest_sequence = max(highest_sequence, int(suffix))
    return f"{prefix}{highest_sequence + 1}"


def _get_request_detail_or_404(request_id: UUID, db: Session) -> ReimbursementRequest:
    statement = (
        select(ReimbursementRequest)
        .options(
            selectinload(ReimbursementRequest.store),
            selectinload(ReimbursementRequest.period),
            selectinload(ReimbursementRequest.attachments),
            selectinload(ReimbursementRequest.expenses).selectinload(Expense.attachments),
            selectinload(ReimbursementRequest.expenses).selectinload(Expense.cfdi_validations),
            selectinload(ReimbursementRequest.expenses).selectinload(Expense.authorization_area),
            selectinload(ReimbursementRequest.expenses).selectinload(Expense.partition_children),
            selectinload(ReimbursementRequest.expenses)
            .selectinload(Expense.partition_parent)
            .selectinload(Expense.attachments),
            selectinload(ReimbursementRequest.payments),
            selectinload(ReimbursementRequest.audit_events),
        )
        .where(ReimbursementRequest.id == request_id)
    )
    reimbursement_request = db.scalars(statement).first()
    if reimbursement_request is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Reimbursement request not found",
        )
    return reimbursement_request


def _ensure_request_visible_to_user(
    reimbursement_request: ReimbursementRequest,
    current_user: User,
    db: Session,
) -> None:
    if not user_can_transition_store_request(
        db,
        current_user,
        reimbursement_request.store_id,
    ) and not _authorizer_can_view_request_by_area_without_store_assignment(
        reimbursement_request,
        current_user,
        db,
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "STORE_ASSIGNMENT_REQUIRED",
                "message": "Actor must be assigned to the request store",
            },
        )
    if (
        current_user.role != UserRole.authorizer
        or reimbursement_request.status
        not in {
            ReimbursementRequestStatus.submitted,
            ReimbursementRequestStatus.authorization_review,
        }
    ):
        return

    summary = summarize_reimbursement_request(reimbursement_request)
    pending_authorization_ids = set(summary.missing_authorization_expense_ids)
    if pending_authorization_ids:
        has_area_access = request_has_authorization_visible_to_user(
            reimbursement_request,
            current_user,
            db,
            pending_expense_ids=pending_authorization_ids,
        )
    else:
        has_area_access = request_has_authorization_area_for_user(
            reimbursement_request,
            current_user,
            db,
        )

    if has_area_access:
        return

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "code": "AUTHORIZATION_AREA_FORBIDDEN",
            "message": "Actor cannot access this authorization area.",
        },
    )


def _mark_accounting_request_taken_if_needed(
    reimbursement_request: ReimbursementRequest,
    current_user: User,
    db: Session,
) -> ReimbursementRequest:
    summary = summarize_reimbursement_request(reimbursement_request)
    if not mark_accounting_request_taken_on_open(
        reimbursement_request,
        actor=current_user,
        summary=summary,
    ):
        return reimbursement_request

    db.add(
        AuditLog(
            reimbursement_request_id=reimbursement_request.id,
            actor_user_id=current_user.id,
            actor_type=AuditActorType.user,
            action="accounting_request_taken",
            from_status="single",
            to_status="taken",
            message="Accounting request opened by user.",
        )
    )
    db.commit()
    return _get_request_detail_or_404(reimbursement_request.id, db)


def _invoice_attachments_for_zip(
    reimbursement_request: ReimbursementRequest,
    current_user: User,
    db: Session,
) -> list[tuple[int, Expense, Attachment]]:
    invoice_attachments: list[tuple[int, Expense, Attachment]] = []
    active_partition_parent_ids = {
        expense.partition_parent_expense_id
        for expense in reimbursement_request.expenses
        if (
            expense.partition_parent_expense_id is not None
            and expense.status not in {ExpenseStatus.removed, ExpenseStatus.rejected}
            and expense.removed_at is None
        )
    }
    seen_attachment_ids: set[UUID] = set()
    for index, expense in enumerate(
        sorted(reimbursement_request.expenses, key=lambda item: (item.spent_on, item.merchant)),
        start=1,
    ):
        if expense.status in {ExpenseStatus.removed, ExpenseStatus.rejected}:
            continue
        if expense.id in active_partition_parent_ids:
            continue
        if not expense_is_visible_to_authorizer(
            db,
            current_user,
            expense,
            store_id=reimbursement_request.store_id,
        ):
            continue

        source_expense = _invoice_attachment_source_expense(expense)
        for attachment in sorted(source_expense.attachments, key=lambda item: item.uploaded_at):
            if attachment.id in seen_attachment_ids:
                continue
            seen_attachment_ids.add(attachment.id)
            invoice_attachments.append((index, expense, attachment))
    return invoice_attachments


def _invoice_attachment_source_expense(expense: Expense) -> Expense:
    return expense.partition_parent if expense.partition_parent is not None else expense


def _attachment_is_invoice(attachment: Attachment) -> bool:
    if attachment.attachment_type == AttachmentType.cfdi_xml:
        return True
    if attachment.content_type == "application/xml":
        return True
    extraction = attachment.ocr_extraction
    if extraction is not None and extraction.suggested_cfdi_uuid:
        return True
    filename = (attachment.filename or "").lower()
    return any(term in filename for term in ("factura", "invoice", "cfdi", "xml", "vale", "ticket", "nota", "comprobante", "receipt"))


def _invoice_zip_name(index: int, expense: Expense, attachment: Attachment) -> str:
    category = _safe_filename(expense.category or "gasto")
    merchant = _safe_filename(expense.merchant or "proveedor")
    filename = _safe_filename(attachment.filename or f"factura-{attachment.id}")
    return f"{index:02d}-{category}-{merchant}/{filename}"


def _safe_filename(value: str) -> str:
    cleaned = "".join(
        character if character.isalnum() or character in {"-", "_", ".", " "} else "-"
        for character in str(value).strip()
    )
    cleaned = "-".join(cleaned.split())
    return cleaned[:120] or "archivo"


def _unique_zip_name(name: str, used_names: set[str]) -> str:
    if name not in used_names:
        used_names.add(name)
        return name

    path = Path(name)
    stem = str(path.with_suffix(""))
    suffix = path.suffix
    counter = 2
    while True:
        candidate = f"{stem}-{counter}{suffix}"
        if candidate not in used_names:
            used_names.add(candidate)
            return candidate
        counter += 1


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def _build_request_detail(
    reimbursement_request: ReimbursementRequest,
    current_user: User,
    db: Session,
) -> ReimbursementRequestDetailRead:
    summary = summarize_reimbursement_request(reimbursement_request)
    visible_expenses = [
        expense
        for expense in reimbursement_request.expenses
        if expense_is_visible_to_authorizer(
            db,
            current_user,
            expense,
            store_id=reimbursement_request.store_id,
        )
    ]
    return ReimbursementRequestDetailRead(
        **ReimbursementRequestRead.model_validate(reimbursement_request).model_dump(),
        store=reimbursement_request.store,
        period=reimbursement_request.period,
        expenses=[
            _build_expense_detail(expense)
            for expense in sorted(
                visible_expenses,
                key=lambda expense: expense.created_at,
            )
        ],
        attachments=sorted(
            reimbursement_request.attachments,
            key=lambda attachment: attachment.uploaded_at,
            reverse=True,
        ),
        validation_summary=summary,
        payments=sorted(
            reimbursement_request.payments,
            key=lambda payment: payment.created_at,
            reverse=True,
        ),
        audit_events=sorted(
            reimbursement_request.audit_events,
            key=lambda audit_event: audit_event.created_at,
            reverse=True,
        ),
        available_actions=available_actions_for_request(
            reimbursement_request,
            actor=current_user,
            summary=summary,
        ),
    )


def _build_expense_detail(expense: Expense) -> ExpenseDetailRead:
    return ExpenseDetailRead(
        **ExpenseDetailRead.model_validate(expense).model_dump(
            exclude={"attachments", "current_cfdi_validation"}
        ),
        attachments=sorted(
            expense.attachments,
            key=lambda attachment: attachment.uploaded_at,
            reverse=True,
        ),
        current_cfdi_validation=_current_cfdi_validation(expense),
    )


def _current_cfdi_validation(expense: Expense) -> CfdiValidation | None:
    current_validations = [
        validation for validation in expense.cfdi_validations if validation.is_current
    ]
    if not current_validations:
        return None
    return max(current_validations, key=lambda validation: validation.validated_at)


def _is_review_step_return(
    from_status: ReimbursementRequestStatus,
    to_status: ReimbursementRequestStatus,
) -> bool:
    return REVIEW_STEP_RETURN_TARGETS.get(from_status) == to_status


def _prepare_sap_policy_with_actor(
    reimbursement_request: ReimbursementRequest,
    *,
    actor: User,
    reference: str | None,
    note: str | None,
    authenticated: bool,
    db: Session,
) -> SapPolicyRead:
    if not user_can_transition_store_request(db, actor, reimbursement_request.store_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "STORE_ASSIGNMENT_REQUIRED",
                "message": "Actor must be assigned to the request store for this action",
            },
        )

    try:
        payload = prepare_sap_policy_placeholder(
            reimbursement_request,
            actor=actor,
            reference=reference,
        )
    except SapPolicyPreparationError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "SAP_POLICY_NOT_READY", "message": str(exc)},
        ) from exc

    audit_now = datetime.now(UTC)
    _add_button_selected_audit_event(
        db,
        reimbursement_request=reimbursement_request,
        actor=actor,
        action_key="prepare_sap_policy",
        authenticated=authenticated,
        created_at=audit_now,
    )
    db.add(
        AuditLog(
            reimbursement_request_id=reimbursement_request.id,
            actor_user_id=actor.id,
            actor_type=AuditActorType.user,
            action="sap_policy_placeholder_prepared",
            message=note or "SAP policy placeholder prepared.",
            created_at=audit_now + timedelta(microseconds=1),
            event_payload={
                "reference": reimbursement_request.sap_policy_reference,
                "payload": payload,
                "authenticated": authenticated,
            },
        )
    )
    db.commit()
    db.refresh(reimbursement_request)
    return SapPolicyRead(
        request_id=reimbursement_request.id,
        status="prepared",
        reference=reimbursement_request.sap_policy_reference or "",
        generated_at=reimbursement_request.sap_policy_generated_at,
        generated_by_user_id=actor.id,
        payload=reimbursement_request.sap_policy_payload or {},
    )


def _ensure_request_editable(reimbursement_request: ReimbursementRequest) -> None:
    if not is_request_editable(reimbursement_request):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "REQUEST_NOT_EDITABLE",
                "message": "Requests can only be edited while draft or in correction.",
            },
        )


def _should_sync_reported_total_before_submission(
    reimbursement_request: ReimbursementRequest,
    *,
    actor: User,
    target_status: ReimbursementRequestStatus,
) -> bool:
    return (
        target_status == ReimbursementRequestStatus.submitted
        and reimbursement_request.status
        in {
            ReimbursementRequestStatus.draft,
            ReimbursementRequestStatus.correction_required,
        }
        and actor.role in {UserRole.store, UserRole.admin}
    )


def _active_request_expense_total(
    reimbursement_request: ReimbursementRequest,
) -> Decimal:
    return sum(
        (
            expense.amount
            for expense in reimbursement_request.expenses
            if expense.status not in {ExpenseStatus.removed, ExpenseStatus.rejected}
            and expense.removed_at is None
        ),
        Decimal("0.00"),
    ).quantize(Decimal("0.01"))


def _active_request_currency(reimbursement_request: ReimbursementRequest) -> str:
    currencies = {
        expense.currency.upper()
        for expense in reimbursement_request.expenses
        if expense.status not in {ExpenseStatus.removed, ExpenseStatus.rejected}
        and expense.removed_at is None
    }
    if len(currencies) == 1:
        return currencies.pop()
    if not currencies:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "NO_PAYABLE_EXPENSES",
                "message": "The request does not have active expenses to pay",
            },
        )
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={
            "code": "MULTI_CURRENCY_REQUEST",
            "message": "Payment recording requires one currency per request",
            "currencies": sorted(currencies),
        },
    )
