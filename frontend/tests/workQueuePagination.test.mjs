import assert from 'node:assert/strict';
import test from 'node:test';

import { loadWorkQueuePages } from '../src/lib/workQueuePagination.js';

test('loads every page without the previous 200-request cutoff', async () => {
    const rows = Array.from({ length: 451 }, (_, index) => ({ backendId: `request-${index}` }));
    const offsets = [];
    const result = await loadWorkQueuePages(async (offset, limit) => {
        offsets.push(offset);
        return rows.slice(offset, offset + limit);
    });
    assert.deepEqual(offsets, [0, 200, 400]);
    assert.deepEqual(result, rows);
});

test('deduplicates overlapping rows while loading subsequent pages', async () => {
    const pages = [[{ backendId: 'a' }, { backendId: 'b' }], [{ backendId: 'b' }, { backendId: 'c' }], []];
    assert.deepEqual(await loadWorkQueuePages(async () => pages.shift(), 2), [
        { backendId: 'a' }, { backendId: 'b' }, { backendId: 'c' },
    ]);
});

test('does not loop forever if an older server ignores pagination', async () => {
    await assert.rejects(loadWorkQueuePages(async () => [{ id: 'a' }, { id: 'b' }], 2), /siguiente/);
});

test('empty work queue is returned as an empty array', async () => {
    assert.deepEqual(await loadWorkQueuePages(async () => []), []);
});

test('does not silently return partial data after a failed page', async () => {
    await assert.rejects(loadWorkQueuePages(async (offset) => {
        if (offset) throw new Error('Connection interrupted');
        return [{ id: 'a' }, { id: 'b' }];
    }, 2), /Connection interrupted/);
    await assert.rejects(loadWorkQueuePages(async () => ({})), /cargar la bandeja/);
});
