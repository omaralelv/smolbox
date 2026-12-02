import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import process from 'node:process';

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE || 'playwright');
const browser = await chromium.launch({ headless: true, executablePath: process.env.CHROME_EXECUTABLE });
const baseURL = process.env.FRONTEND_TEST_URL || 'http://127.0.0.1:5173';

async function setup({ role = 'supervisor', count = 1, ready = false, failRefresh = false } = {}) {
    const context = await browser.newContext({ viewport: { width: 1366, height: 900 } });
    const errors = [], dialogs = [], decisions = [], transitions = [], reads = [];
    let saved = false;
    const rows = Array.from({ length: count }, (_, index) => {
        const expenseId = randomUUID();
        return {
            id: `TEST-${index + 1}`, folio: `TEST-${index + 1}`, backendId: randomUUID(), tienda: `T${index + 1}`,
            backendStatus: 'authorization_review', status: 'En revisi\u00f3n', fecha: '02/12/2026',
            authorizationPendingCount: ready ? 0 : 1, readyForAuthorizationApproval: ready,
            availableActions: ready ? ['approve_authorization'] : ['authorize_expense', 'reject_expense'],
            gastos: [{ id: expenseId, backendId: expenseId, nombre: `Gasto de prueba ${index + 1}`,
                tipo: 'Pasajes y Taxis', monto: 100, requiresAuthorization: true,
                backendStatus: ready ? 'approved' : 'submitted', autorizacion: ready ? 'autorizado' : 'pendiente' }],
        };
    });
    await context.addInitScript((currentRole) => {
        localStorage.setItem('smolboxApiToken', 'test-token');
        localStorage.setItem('smolboxFrontendRole', currentRole);
    }, role);
    await context.route('**/api/v1/**', async (route) => {
        const req = route.request(), url = new URL(req.url()), path = url.pathname;
        let data = {}, status = 200;
        if (path.endsWith('/health')) data = { version: 'test' };
        else if (path.endsWith('/frontend/context/me')) data = { currentRole: role, tienda: 'T1' };
        else if (path.endsWith('/frontend/bandeja/me')) {
            const offset = Number(url.searchParams.get('offset') || 0);
            reads.push(offset);
            if (saved && failRefresh) { status = 503; data = { detail: 'Temporary read failure' }; }
            else data = saved ? [] : rows.slice(offset, offset + 200);
        } else if (path.endsWith('/authorize/me') || path.endsWith('/reject/me')) {
            decisions.push({ path, data: req.postDataJSON() }); saved = true;
            data = { id: rows[0].gastos[0].id, status: 'approved' };
        } else if (path.endsWith('/transition/me')) {
            transitions.push(req.postDataJSON()); saved = true;
            data = { status: 'authorized' };
        } else if (path.endsWith('/clicks/me')) status = 201;
        else if (path.endsWith('/audit-events')) data = [];
        else if (path.includes('/frontend/solicitudes/') && path.endsWith('/me')) {
            errors.push('Request details must not be read after the authorizer loses visibility');
            status = 403; data = { detail: 'Request is no longer visible' };
        } else { errors.push(`Unexpected API ${req.method()} ${path}`); status = 404; }
        await route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(data) });
    });
    const page = await context.newPage();
    page.setDefaultTimeout(10_000);
    page.on('pageerror', (error) => errors.push(error.message));
    page.on('dialog', async (dialog) => { dialogs.push(dialog.message()); await dialog.accept(); });
    await page.goto(`${baseURL}/autorizacion`);
    await page.getByText('Gasto de prueba 1', { exact: true }).waitFor();
    return { context, page, errors, dialogs, decisions, transitions, reads };
}

try {
    for (const action of ['AUTORIZAR', 'NO AUTORIZAR']) {
        const test = await setup();
        await test.page.getByRole('button', { name: action, exact: true }).click();
        if (action === 'NO AUTORIZAR') await test.page.getByPlaceholder('Justificaci\u00f3n', { exact: true }).fill('No procede');
        await test.page.getByRole('button', { name: action, exact: true }).last().click();
        await test.page.getByText('No hay gastos que coincidan con los filtros seleccionados.', { exact: true }).waitFor();
        assert.equal(test.decisions.length, 1);
        assert.deepEqual(test.transitions, [], 'backend handles stage changes atomically');
        assert.deepEqual(test.dialogs, [], 'losing request visibility after success is not an error');
        assert.deepEqual(test.errors, []);
        await test.context.close();
    }
    {
        const test = await setup({ failRefresh: true });
        await test.page.getByRole('button', { name: 'AUTORIZAR', exact: true }).click();
        await test.page.getByRole('button', { name: 'AUTORIZAR', exact: true }).last().click();
        await test.page.getByRole('alert').waitFor();
        assert.match(await test.page.getByRole('alert').innerText(), /se guard\u00f3/);
        assert.equal(test.decisions.length, 1);
        assert.equal(await test.page.getByRole('button', { name: 'AUTORIZAR', exact: true }).count(), 0);
        assert.deepEqual(test.dialogs, []);
        assert.deepEqual(test.errors, []);
        await test.context.close();
    }
    for (const role of ['admin', 'supervisor']) {
        const test = await setup({ role, ready: true });
        await test.page.waitForLoadState('networkidle');
        assert.deepEqual(test.transitions, [], 'loading an already-ready request must be read-only');
        const completeButton = await test.page.getByRole('button', { name: 'Completar autorizaci\u00f3n', exact: true }).boundingBox();
        const statusBadge = await test.page.getByText('Autorizada', { exact: true }).boundingBox();
        assert.ok(completeButton.x >= statusBadge.x + statusBadge.width, 'recovery action must not overlap authorization status');
        await test.page.getByRole('button', { name: 'Completar autorizaci\u00f3n', exact: true }).click();
        await test.page.getByText('No hay gastos que coincidan con los filtros seleccionados.', { exact: true }).waitFor();
        assert.equal(test.transitions.length, 1);
        assert.equal(test.transitions[0].target_status, 'authorized');
        assert.deepEqual(test.errors, []);
        await test.context.close();
    }
    {
        const test = await setup({ count: 201 });
        await test.page.getByRole('navigation', { name: 'Paginaci\u00f3n' }).waitFor();
        assert.deepEqual([...new Set(test.reads)], [0, 200]);
        assert.equal(await test.page.getByRole('button', { name: 'AUTORIZAR', exact: true }).count(), 50);
        await test.page.getByRole('button', { name: 'P\u00e1gina siguiente', exact: true }).click();
        await test.page.getByText('Gasto de prueba 51', { exact: true }).waitFor();
        await test.page.getByRole('combobox').first().selectOption('T201');
        await test.page.getByText('Gasto de prueba 201', { exact: true }).waitFor();
        assert.equal(await test.page.getByRole('button', { name: 'AUTORIZAR', exact: true }).count(), 1);
        await test.page.getByRole('combobox').first().selectOption('todas');
        await test.page.setViewportSize({ width: 390, height: 844 });
        const pagination = test.page.getByRole('navigation', { name: 'Paginaci\u00f3n' });
        await pagination.scrollIntoViewIfNeeded();
        const bounds = await pagination.boundingBox();
        assert.ok(bounds.x >= 0 && bounds.x + bounds.width <= 391, 'pagination fits mobile');
        const table = test.page.locator('[data-authorization-table]');
        await table.evaluate((element) => { element.scrollLeft = element.scrollWidth; });
        const approveBounds = await test.page.getByRole('button', { name: 'AUTORIZAR', exact: true }).last().boundingBox();
        assert.ok(approveBounds.x >= 0 && approveBounds.x + approveBounds.width <= 391, 'authorization tools remain reachable on mobile');
        await test.page.screenshot({ path: '/tmp/smolbox-authorization-pagination-mobile.png' });
        await test.page.setViewportSize({ width: 1366, height: 900 });
        await test.page.screenshot({ path: '/tmp/smolbox-authorization-pagination-desktop.png' });
        assert.deepEqual(test.errors, []);
        await test.context.close();
    }
    console.log('Passed: multi-area decisions, saved-but-refresh-failed, neutral viewing, explicit recovery, 201 requests, filters and mobile pagination.');
} finally {
    await browser.close();
}
