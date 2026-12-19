import PropTypes from 'prop-types';
import { Link } from 'react-router-dom';
import { ChevronRight } from 'lucide-react';
import { useDraftStockInvoices } from '../../hooks/useBilling';
import Button from '../ui/Button';
import InlineAlert from '../ui/InlineAlert';
import LoadingSpinner from '../ui/LoadingSpinner';

// Drill-down for one Draft Stock row: the draft invoices holding this product
// (bill number + quantity only — no customer/money by design). Mounted by the
// page the first time its row is expanded, so it fetches lazily, once.
const DraftStockInvoicesPanel = ({ productId, filters }) => {
    const { items, loading, error, hasMore, loadMore, retry } = useDraftStockInvoices(productId, filters);

    return (
        <div className="border-t border-neutral-100 bg-neutral-50/60 px-4 py-3 sm:px-5">
            {error && <InlineAlert variant="error" message={error} onRetry={retry} />}

            {!error && items.length === 0 && loading && (
                <div className="flex justify-center py-4"><LoadingSpinner size="sm" /></div>
            )}

            {items.length > 0 && (
                <ul className="divide-y divide-neutral-100">
                    {items.map((it) => (
                        <li key={it.invoice_id}>
                            <Link
                                to={`/billing/invoices/${it.invoice_id}`}
                                className="flex items-center justify-between gap-3 py-3 min-h-[44px] rounded-lg hover:bg-white active:bg-white transition-colors px-2 -mx-2"
                            >
                                <div className="min-w-0">
                                    <p className="text-sm font-semibold text-neutral-900 truncate">{it.bill_number}</p>
                                    <p className="text-xs text-neutral-500">
                                        {new Date(it.created_at).toLocaleDateString()}
                                    </p>
                                </div>
                                <div className="flex items-center gap-2 flex-shrink-0">
                                    <span className="text-sm font-medium text-neutral-700">
                                        {it.quantity.toLocaleString()} unit{it.quantity !== 1 ? 's' : ''}
                                    </span>
                                    <ChevronRight className="w-4 h-4 text-neutral-400" />
                                </div>
                            </Link>
                        </li>
                    ))}
                </ul>
            )}

            {hasMore && (
                <div className="pt-2">
                    <Button size="sm" variant="secondary" onClick={loadMore} disabled={loading}>
                        {loading ? 'Loading...' : 'Show more'}
                    </Button>
                </div>
            )}
        </div>
    );
};

DraftStockInvoicesPanel.propTypes = {
    productId: PropTypes.number.isRequired,
    filters: PropTypes.object,
};

export default DraftStockInvoicesPanel;
