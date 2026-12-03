import { ChevronLeft, ChevronRight } from 'lucide-react';

export default function Pagination({ page, total, pageSize = 50, onPageChange }) {
    const pages = Math.max(1, Math.ceil(total / pageSize));
    if (pages === 1) return null;
    return (
        <nav aria-label={'Paginaci\u00f3n'} style={{ display: 'flex', justifyContent: 'flex-end', alignItems: 'center', gap: 12, padding: '12px 0', flexWrap: 'wrap' }}>
            <span>{(page - 1) * pageSize + 1}-{Math.min(page * pageSize, total)} / {total}</span>
            <button type="button" title={'P\u00e1gina anterior'} aria-label={'P\u00e1gina anterior'} disabled={page <= 1} onClick={() => onPageChange(page - 1)} style={buttonStyle}>
                <ChevronLeft size={18} />
            </button>
            <span>{page} / {pages}</span>
            <button type="button" title={'P\u00e1gina siguiente'} aria-label={'P\u00e1gina siguiente'} disabled={page >= pages} onClick={() => onPageChange(page + 1)} style={buttonStyle}>
                <ChevronRight size={18} />
            </button>
        </nav>
    );
}

const buttonStyle = { width: 34, height: 34, display: 'inline-flex', alignItems: 'center', justifyContent: 'center', padding: 0, border: '1px solid #f08080', borderRadius: 6, background: 'white', color: '#805050', cursor: 'pointer' };
