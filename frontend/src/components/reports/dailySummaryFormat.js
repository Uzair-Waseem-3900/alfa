// Shared number formatting for the Daily Summary page and its sections.
export const rs = (value) =>
    `Rs. ${Number(value || 0).toLocaleString('en-PK', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

export const toNumber = (value) => {
    const n = typeof value === 'string' ? parseFloat(value) : value;
    return Number.isNaN(n) ? 0 : n;
};

export const units = (value) => Number(value || 0).toLocaleString('en-PK');
