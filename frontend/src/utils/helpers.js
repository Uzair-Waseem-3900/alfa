// Returns today's date as YYYY-MM-DD in the browser's LOCAL timezone.
//
// `new Date().toISOString().split('T')[0]` looks equivalent but isn't —
// toISOString() always returns UTC, so for any UTC+ timezone (e.g.
// Pakistan, UTC+5) it silently returns YESTERDAY's date whenever the local
// time is between midnight and the UTC offset (e.g. 12:00am-5:00am PKT).
// Every date-input default across the app must use this instead.
// Formats ANY Date object as YYYY-MM-DD using its local getters — the
// building block every helper below (and any future one) should use
// instead of reaching for .toISOString() on a computed date.
export const toLocalDateString = (d) => {
    const year = d.getFullYear();
    const month = String(d.getMonth() + 1).padStart(2, '0');
    const day = String(d.getDate()).padStart(2, '0');
    return `${year}-${month}-${day}`;
};

// Display a stored YYYY-MM-DD date without the UTC shift new Date("YYYY-MM-DD") causes.
export const formatLocalDate = (value) => {
    if (!value) return '';
    const [y, m, d] = String(value).slice(0, 10).split('-').map(Number);
    return new Date(y, m - 1, d).toLocaleDateString();
};

export const todayLocalDate = () => toLocalDateString(new Date());

// Same local-date fix as todayLocalDate, for "N days from today" defaults
// (e.g. a due date) — computed on a real Date object, still read back with
// local getters, never toISOString().
export const daysFromTodayLocalDate = (days) => {
    const d = new Date();
    d.setDate(d.getDate() + days);
    return toLocalDateString(d);
};

// Same fix, for "current month" defaults (YYYY-MM) — e.g. a recurring
// expense due-period picker. toISOString().slice(0,7) has the identical
// UTC-vs-local bug as the date form of this mistake.
export const currentMonthLocal = () => {
    const d = new Date();
    const year = d.getFullYear();
    const month = String(d.getMonth() + 1).padStart(2, '0');
    return `${year}-${month}`;
};

// Text color class for a customer's credit score tier — matches the
// backend's own good (70+) / average (31-69) / poor (<=30) thresholds
// (credit_score/utils.py), never re-derived from the raw score here.
export const creditScoreColorClass = (tier) => {
    if (tier === 'good') return 'text-success-600';
    if (tier === 'average') return 'text-warning-600';
    if (tier === 'poor') return 'text-error-600';
    return 'text-neutral-500';
};

// Human-readable summary of the shelves the backend auto-picked when a stock
// outflow (invoice confirm, purchase-return accept, lost inventory) was
// submitted without a complete shelf allocation. rows =
// [{ product_name, shelf_name, quantity }]; '' when nothing was auto-allocated.
// direction 'out' (default): stock left those shelves ("10 from Shelf A");
// 'in': stock was put away on them ("10 on Shelf A").
export const describeAutoAllocatedShelves = (rows, direction = 'out') => {
    if (!rows || rows.length === 0) return '';
    const preposition = direction === 'in' ? 'on' : 'from';
    const byProduct = new Map();
    rows.forEach((r) => {
        byProduct.set(r.product_name, [...(byProduct.get(r.product_name) || []), `${r.quantity} ${preposition} ${r.shelf_name}`]);
    });
    const parts = [...byProduct].map(([name, picks]) => `${name}: ${picks.join(', ')}`);
    const extra = parts.length > 3 ? ` (+${parts.length - 3} more item(s) — see the shelf allocation details)` : '';
    return `Shelves were auto-allocated — ${parts.slice(0, 3).join('; ')}${extra}.`;
};

// Returns true if a payment was auto-created against a return (credit note payment)
export const isReturnPayment = (payment) => {
    if (!payment) return false;
    const amount = typeof payment.amount === 'string' ? parseFloat(payment.amount) : Number(payment.amount || 0);
    const note = (payment.note || '').toLowerCase();
    return amount < 0 || note.includes('credit note for return') || note.includes('auto credit note');
};


// A draft holding an advance can't be deleted (or the advance lowered) by a
// normal user — that would remove a recorded payment. Mirrors the backend rule.
export const hasAdvancePayment = (invoice) =>
    invoice?.payment_type === 'advance' && parseFloat(invoice?.advance_amount) > 0;
