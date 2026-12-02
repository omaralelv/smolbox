export async function loadWorkQueuePages(fetchPage, pageSize = 200) {
    const records = [];
    const seen = new Set();
    let offset = 0;
    while (true) {
        const page = await fetchPage(offset, pageSize);
        if (!Array.isArray(page)) throw new Error('No se pudo cargar la bandeja.');
        let added = 0;
        for (const row of page) {
            const id = row.backendId || row.backend_id || row.id;
            if (!id || seen.has(id)) continue;
            seen.add(id);
            records.push(row);
            added += 1;
        }
        if (page.length < pageSize) return records;
        if (!added) throw new Error('No se pudo cargar la siguiente p\u00e1gina de la bandeja.');
        offset += page.length;
    }
}
