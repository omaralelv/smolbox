from conftest import actor_headers, authenticated_audit_headers, create_expense
from fastapi.testclient import TestClient


def _auth_headers(client: TestClient, email: str) -> dict[str, str]:
    login = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "secret-password"},
    )
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


def _cfdi_xml(amount: str) -> bytes:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<cfdi:Comprobante
    xmlns:cfdi="http://www.sat.gob.mx/cfd/4"
    xmlns:tfd="http://www.sat.gob.mx/TimbreFiscalDigital"
    Version="4.0"
    Fecha="2026-08-07T12:10:00"
    Total="{amount}"
    Moneda="MXN">
  <cfdi:Emisor Rfc="AAA010101AAA" Nombre="Proveedor Demo"/>
  <cfdi:Receptor Rfc="BBB010101BBB" Nombre="Smolbox Demo"/>
  <cfdi:Complemento>
    <tfd:TimbreFiscalDigital UUID="21111111-2222-4333-8444-555555555555"/>
  </cfdi:Complemento>
</cfdi:Comprobante>
""".encode()


def test_can_patch_core_records(client: TestClient, base_records: dict[str, str]) -> None:
    store = client.patch(
        f"/api/v1/stores/{base_records['store_id']}",
        json={"name": "Tienda Centro Actualizada", "assigned_accountant": "Nuevo Contador"},
    )
    assert store.status_code == 200, store.text
    assert store.json()["name"] == "Tienda Centro Actualizada"
    assert store.json()["assigned_accountant"] == "Nuevo Contador"

    period = client.patch(
        f"/api/v1/periods/{base_records['period_id']}",
        json={"ends_on": "2026-09-05"},
    )
    assert period.status_code == 200, period.text
    assert period.json()["ends_on"] == "2026-09-05"

    request = client.patch(
        f"/api/v1/reimbursement-requests/{base_records['request_id']}",
        json={"reported_total": "125.00", "notes": "Monto corregido por tienda"},
    )
    assert request.status_code == 200, request.text
    assert request.json()["reported_total"] == "125.00"
    assert request.json()["notes"] == "Monto corregido por tienda"

    expense = create_expense(client, base_records, amount="123.45")
    updated_expense = client.patch(
        f"/api/v1/expenses/{expense['id']}",
        json={"amount": "125.00", "category": "limpieza"},
    )
    assert updated_expense.status_code == 200, updated_expense.text
    assert updated_expense.json()["amount"] == "125.00"
    assert updated_expense.json()["category"] == "limpieza"

    user = client.post(
        "/api/v1/users/",
        json={
            "email": "usuario.edicion@example.com",
            "full_name": "Usuario Edicion",
            "role": "store",
        },
    )
    assert user.status_code == 201, user.text

    updated_user = client.patch(
        f"/api/v1/users/{user.json()['id']}",
        json={"role": "accountant", "full_name": "Usuario Contable"},
    )
    assert updated_user.status_code == 200, updated_user.text
    assert updated_user.json()["role"] == "accountant"
    assert updated_user.json()["full_name"] == "Usuario Contable"

    deactivated_user = client.post(f"/api/v1/users/{user.json()['id']}/deactivate")
    assert deactivated_user.status_code == 200, deactivated_user.text
    assert deactivated_user.json()["is_active"] is False


def test_rejects_edit_after_submission(client: TestClient, base_records: dict[str, str]) -> None:
    expense_response = client.post(
        "/api/v1/expenses/",
        json={
            "reimbursement_request_id": base_records["request_id"],
            "merchant": "Proveedor con Autorizacion",
            "amount": "1500.00",
            "currency": "MXN",
            "spent_on": "2026-08-07",
            "category": "papeleria",
            "requires_authorization": True,
        },
    )
    assert expense_response.status_code == 201, expense_response.text
    expense = expense_response.json()
    receipt = client.post(
        f"/api/v1/expenses/{expense['id']}/attachments",
        data={"attachment_type": "receipt"},
        files={"file": ("receipt.pdf", b"%PDF-1.4\ncontent\n%%EOF", "application/pdf")},
    )
    assert receipt.status_code == 201, receipt.text
    cfdi = client.post(
        f"/api/v1/expenses/{expense['id']}/cfdi/validate",
        files={"file": ("invoice.xml", _cfdi_xml("1500.00"), "application/xml")},
    )
    assert cfdi.status_code == 200, cfdi.text
    assert cfdi.json()["is_valid"] is True

    user = client.post(
        "/api/v1/users/",
        json={
            "email": "tienda.submit@example.com",
            "full_name": "Tienda Submit",
            "role": "store",
        },
    )
    assert user.status_code == 201, user.text
    authorizer = client.post(
        "/api/v1/users/",
        json={
            "email": "autorizador.submit@example.com",
            "full_name": "Autorizador Submit",
            "role": "authorizer",
        },
    )
    assert authorizer.status_code == 201, authorizer.text
    admin = client.post(
        "/api/v1/users/",
        json={
            "email": "admin.submit@example.com",
            "full_name": "Admin Submit",
            "role": "admin",
            "password": "secret-password",
        },
    )
    assert admin.status_code == 201, admin.text

    assignment = client.post(
        f"/api/v1/stores/{base_records['store_id']}/users",
        json={"user_id": user.json()["id"], "role": "store"},
    )
    assert assignment.status_code == 201, assignment.text
    authorizer_assignment = client.post(
        f"/api/v1/stores/{base_records['store_id']}/users",
        json={"user_id": authorizer.json()["id"], "role": "authorizer"},
    )
    assert authorizer_assignment.status_code == 201, authorizer_assignment.text
    authorizer_area = client.post(
        f"/api/v1/authorization-areas/users/{authorizer.json()['id']}",
        headers=_auth_headers(client, "admin.submit@example.com"),
        json={"areaName": "Insumos"},
    )
    assert authorizer_area.status_code == 201, authorizer_area.text

    submitted = client.post(
        f"/api/v1/reimbursement-requests/{base_records['request_id']}/transition",
        headers=actor_headers(client, user.json()['id']),
        json={
            "target_status": "submitted",
            "actor_user_id": user.json()["id"],
            "note": "Enviar",
        },
    )
    assert submitted.status_code == 200, submitted.text

    blocked_request = client.patch(
        f"/api/v1/reimbursement-requests/{base_records['request_id']}",
        json={"notes": "Cambio tardio"},
    )
    assert blocked_request.status_code == 409
    assert blocked_request.json()["detail"]["code"] == "REQUEST_NOT_EDITABLE"

    blocked_expense_edit = client.patch(
        f"/api/v1/expenses/{expense['id']}",
        json={"category": "cambio-tardio"},
    )
    assert blocked_expense_edit.status_code == 409
    assert blocked_expense_edit.json()["detail"]["code"] == "REQUEST_NOT_EDITABLE"

    blocked_expense_create = client.post(
        "/api/v1/expenses/",
        json={
            "reimbursement_request_id": base_records["request_id"],
            "merchant": "Proveedor Tardio",
            "amount": "10.00",
            "currency": "MXN",
            "spent_on": "2026-08-07",
            "category": "tardio",
        },
    )
    assert blocked_expense_create.status_code == 409
    assert blocked_expense_create.json()["detail"]["code"] == "REQUEST_NOT_EDITABLE"

    blocked_attachment = client.post(
        f"/api/v1/expenses/{expense['id']}/attachments",
        data={"attachment_type": "receipt"},
        files={"file": ("late-receipt.pdf", b"%PDF-1.4\ncontent\n%%EOF", "application/pdf")},
    )
    assert blocked_attachment.status_code == 409
    assert blocked_attachment.json()["detail"]["code"] == "REQUEST_NOT_EDITABLE"

    blocked_cfdi = client.post(
        f"/api/v1/expenses/{expense['id']}/cfdi/validate",
        files={"file": ("late.xml", b"<xml />", "application/xml")},
    )
    assert blocked_cfdi.status_code == 409
    assert blocked_cfdi.json()["detail"]["code"] == "REQUEST_NOT_EDITABLE"

    authorization_review = client.post(
        f"/api/v1/reimbursement-requests/{base_records['request_id']}/transition",
        headers=actor_headers(client, authorizer.json()['id']),
        json={
            "target_status": "authorization_review",
            "actor_user_id": authorizer.json()["id"],
            "note": "Revisar",
        },
    )
    assert authorization_review.status_code == 200, authorization_review.text

    correction = client.post(
        f"/api/v1/reimbursement-requests/{base_records['request_id']}/transition",
        headers=actor_headers(client, authorizer.json()['id']),
        json={
            "target_status": "correction_required",
            "actor_user_id": authorizer.json()["id"],
            "note": "Regresar a corrección",
        },
    )
    assert correction.status_code == 409
    assert correction.json()["detail"]["code"] == "INVALID_WORKFLOW_TRANSITION"

    corrected_expense = client.patch(
        f"/api/v1/expenses/{expense['id']}",
        json={"category": "corregido"},
    )
    assert corrected_expense.status_code == 409
    assert corrected_expense.json()["detail"]["code"] == "REQUEST_NOT_EDITABLE"


def test_accounting_review_can_edit_category_and_tax_rate(
    client: TestClient,
    base_records: dict[str, str],
) -> None:
    expense = create_expense(client, base_records, amount="1500.00", spent_on="2026-08-07")
    cfdi = client.post(
        f"/api/v1/expenses/{expense['id']}/cfdi/validate",
        files={"file": ("invoice.xml", _cfdi_xml("1500.00"), "application/xml")},
    )
    assert cfdi.status_code == 200, cfdi.text
    assert cfdi.json()["is_valid"] is True

    store_user = client.post(
        "/api/v1/users/",
        json={
            "email": "tienda.edita.iva@example.com",
            "full_name": "Tienda Edita IVA",
            "role": "store",
        },
    )
    assert store_user.status_code == 201, store_user.text
    accountant = client.post(
        "/api/v1/users/",
        json={
            "email": "contador.edita.iva@example.com",
            "full_name": "Contador Edita IVA",
            "role": "accountant",
        },
    )
    assert accountant.status_code == 201, accountant.text
    for user, role in [(store_user, "store"), (accountant, "accountant")]:
        assignment = client.post(
            f"/api/v1/stores/{base_records['store_id']}/users",
            json={"user_id": user.json()["id"], "role": role},
        )
        assert assignment.status_code == 201, assignment.text

    submitted = client.post(
        f"/api/v1/reimbursement-requests/{base_records['request_id']}/transition",
        headers=actor_headers(client, store_user.json()['id']),
        json={
            "target_status": "submitted",
            "actor_user_id": store_user.json()["id"],
            "note": "Enviar a contabilidad",
        },
    )
    assert submitted.status_code == 200, submitted.text
    accounting_review = client.post(
        f"/api/v1/reimbursement-requests/{base_records['request_id']}/transition",
        headers=actor_headers(client, accountant.json()['id']),
        json={
            "target_status": "under_accounting_review",
            "actor_user_id": accountant.json()["id"],
            "note": "Iniciar revisión contable",
        },
    )
    assert accounting_review.status_code == 200, accounting_review.text

    updated = client.patch(
        f"/api/v1/expenses/{expense['id']}/review",
        json={
            "actor_user_id": accountant.json()["id"],
            "category": "Agua",
            "cfdi_tax_rate": "8.00",
            "note": "Ajuste contable de categoria e IVA.",
        },
    )
    assert updated.status_code == 200, updated.text
    body = updated.json()
    assert body["category"] == "Agua"
    assert body["cfdi_tax_rate"] == "8.00"
    assert body["cfdi_tax_amount"] == "111.11"
    assert body["cfdi_subtotal"] == "1388.89"
    assert body["cfdi_total"] == "1500.00"
    assert body["sap_tax_index_override"] == "W6"
    audit_events = client.get(
        f"/api/v1/reimbursement-requests/{base_records['request_id']}/audit-events",
        headers=authenticated_audit_headers(client),
    )
    assert audit_events.status_code == 200, audit_events.text
    review_event = next(
        event
        for event in audit_events.json()
        if event["action"] == "expense_review_updated"
        and event["message"] == "Cambio de impuesto de 0% a 8%."
    )
    assert review_event["event_payload"]["changed_fields"] == ["cfdi_tax_rate"]
    assert review_event["event_payload"]["previous_values"] == {"cfdi_tax_rate": "0.00"}
    assert review_event["event_payload"]["new_values"] == {"cfdi_tax_rate": "8.00"}

    updated_zero_tax = client.patch(
        f"/api/v1/expenses/{expense['id']}/review",
        json={
            "actor_user_id": accountant.json()["id"],
            "category": "No Deducibles",
            "cfdi_tax_rate": "16.00",
            "note": "Ajuste contable a no deducible.",
        },
    )
    assert updated_zero_tax.status_code == 200, updated_zero_tax.text
    zero_tax_body = updated_zero_tax.json()
    assert zero_tax_body["category"] == "No Deducibles"
    assert zero_tax_body["cfdi_tax_rate"] == "16.00"
    assert zero_tax_body["cfdi_tax_amount"] == "206.90"
    assert zero_tax_body["cfdi_subtotal"] == "1293.10"
    assert zero_tax_body["cfdi_total"] == "1500.00"
    assert zero_tax_body["sap_tax_index_override"] == "W1"

    updated_taxable = client.patch(
        f"/api/v1/expenses/{expense['id']}/review",
        json={
            "actor_user_id": accountant.json()["id"],
            "category": "Papelería",
            "cfdi_tax_rate": "16.00",
            "note": "Ajuste contable a categoria con IVA.",
        },
    )
    assert updated_taxable.status_code == 200, updated_taxable.text
    taxable_body = updated_taxable.json()
    assert taxable_body["category"] == "Papelería"
    assert taxable_body["cfdi_tax_rate"] == "16.00"
    audit_events = client.get(
        f"/api/v1/reimbursement-requests/{base_records['request_id']}/audit-events",
        headers=authenticated_audit_headers(client),
    )
    assert audit_events.status_code == 200, audit_events.text
    taxable_event = next(
        event
        for event in audit_events.json()
        if event["action"] == "expense_review_updated"
        and event["message"] == "Cambio de categoría de No Deducibles a Papelería."
    )
    assert taxable_event["event_payload"]["changed_fields"] == ["category"]
    assert taxable_event["event_payload"]["previous_values"] == {
        "category": "No Deducibles",
    }
    assert taxable_event["event_payload"]["new_values"] == {
        "category": "Papelería",
    }

    updated_tax_only = client.patch(
        f"/api/v1/expenses/{expense['id']}/review",
        json={
            "actor_user_id": accountant.json()["id"],
            "cfdi_tax_rate": "8.00",
            "note": "Cambio de impuesto a 8.00%.",
        },
    )
    assert updated_tax_only.status_code == 200, updated_tax_only.text
    tax_only_body = updated_tax_only.json()
    assert tax_only_body["category"] == "Papelería"
    assert tax_only_body["cfdi_tax_rate"] == "8.00"
    assert tax_only_body["sap_tax_index_override"] == "W6"

    changed_to_pasajes = client.patch(
        f"/api/v1/expenses/{expense['id']}/review",
        json={
            "actor_user_id": accountant.json()["id"],
            "category": "Pasajes y Taxis",
            "note": "Cambio de categoría a pasajes.",
        },
    )
    assert changed_to_pasajes.status_code == 200, changed_to_pasajes.text
    pasajes_body = changed_to_pasajes.json()
    assert pasajes_body["cfdi_tax_rate"] == "0.00"
    assert pasajes_body["cfdi_tax_amount"] == "0.00"
    assert pasajes_body["sap_tax_index_override"] is None

    changed_from_pasajes = client.patch(
        f"/api/v1/expenses/{expense['id']}/review",
        json={
            "actor_user_id": accountant.json()["id"],
            "category": "Papelería",
            "note": "Cambio a categoría ordinaria.",
        },
    )
    assert changed_from_pasajes.status_code == 200, changed_from_pasajes.text
    ordinary_body = changed_from_pasajes.json()
    assert ordinary_body["cfdi_tax_rate"] == "16.00"
    assert ordinary_body["sap_tax_index_override"] is None

    manual_zero_tax = client.patch(
        f"/api/v1/expenses/{expense['id']}/review",
        json={
            "actor_user_id": accountant.json()["id"],
            "cfdi_tax_rate": "0.00",
            "note": "Cambio manual de impuesto a cero.",
        },
    )
    assert manual_zero_tax.status_code == 200, manual_zero_tax.text
    manual_zero_body = manual_zero_tax.json()
    assert manual_zero_body["cfdi_tax_rate"] == "0.00"
    assert manual_zero_body["cfdi_tax_amount"] == "0.00"
    assert manual_zero_body["sap_tax_index_override"] == "W0"

    audit_events = client.get(
        f"/api/v1/reimbursement-requests/{base_records['request_id']}/audit-events",
        headers=authenticated_audit_headers(client),
    )
    assert audit_events.status_code == 200, audit_events.text
    tax_only_event = next(
        event
        for event in audit_events.json()
        if event["action"] == "expense_review_updated"
        and event["message"] == "Cambio de impuesto de 16% a 8%."
    )
    assert tax_only_event["event_payload"]["changed_fields"] == ["cfdi_tax_rate"]
    assert tax_only_event["event_payload"]["previous_values"] == {"cfdi_tax_rate": "16.00"}
    assert tax_only_event["event_payload"]["new_values"] == {"cfdi_tax_rate": "8.00"}
