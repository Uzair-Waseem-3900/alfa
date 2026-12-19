import { useState } from 'react';
import { ChevronDown } from 'lucide-react';
import { billingApi } from '../../services/billingApi';
import { useDraftStockSummary } from '../../hooks/useBilling';
import { usePaginatedList } from '../../hooks/usePaginatedList';
import DraftStockInvoicesPanel from '../../components/billing/DraftStockInvoicesPanel';
import SearchBar from '../../components/ui/SearchBar';
import Badge from '../../components/ui/Badge';
import LoadingSpinner from '../../components/ui/LoadingSpinner';
import Pagination from '../../components/ui/Pagination';
import InlineAlert from '../../components/ui/InlineAlert';
import EmptyState from '../../components/ui/EmptyState';

const fmtNum = (n) => Number(n ?? 0).toLocaleString();

const SummaryTile = ({ label, value, loading }) => (
    <div className="bg-white rounded-2xl shadow-card p-4 sm:p-5">
        <p className="text-xs sm:text-sm text-neutral-500">{label}</p>
        {loading ? (
            <div className="h-8 w-16 mt-1 rounded bg-neutral-100 animate-pulse" />
        ) : (
            <p className="text-2xl sm:text-3xl font-bold text-neutral-900 mt-1">{fmtNum(value)}</p>
        )}
    </div>
);

const Figure = ({ label, value, boxClass = 'bg-neutral-50', tone = 'text-neutral-900' }) => (
    <div className={`rounded-xl p-3 min-w-0 ${boxClass}`}>
        <p className="text-[11px] uppercase tracking-wide text-neutral-500 leading-tight">{label}</p>
        <p className={`text-lg font-bold mt-1 ${tone}`}>{value}</p>
    </div>
);

const DraftStockPage = () => {
    const [searchTerm, setSearchTerm] = useState('');
    // Rows opened at least once stay mounted (hidden when collapsed) so the
    // drill-down fetches once and re-opening is instant.
    const [opened, setOpened] = useState({});
    const [expanded, setExpanded] = useState({});

    const fetchRows = (params) => {
        const p = { ...params };
        if (searchTerm) p.search = searchTerm;
        return billingApi.draftStock.getAll(p);
    };

    const {
        data: rows, meta, page, setPage, initialLoading, error, refetch,
    } = usePaginatedList(fetchRows, {}, 25, [searchTerm]);

    const summary = useDraftStockSummary();

    const handleSearch = (value) => {
        setSearchTerm(value);
        setPage(1);
    };

    const toggle = (id) => {
        setOpened((o) => ({ ...o, [id]: true }));
        setExpanded((e) => ({ ...e, [id]: !e[id] }));
    };

    if (initialLoading) {
        return (
            <div className="flex items-center justify-center min-h-[60vh]">
                <LoadingSpinner size="lg" />
            </div>
        );
    }

    return (
        <div className="space-y-6">
            <div>
                <h1 className="text-3xl font-bold text-neutral-900">Draft Stock</h1>
                <p className="text-neutral-500 mt-1">Stock currently reserved by draft invoices.</p>
            </div>

            {summary.error && (
                <InlineAlert variant="error" message={summary.error} onRetry={summary.refetch} />
            )}

            <div className="grid grid-cols-3 gap-2 sm:gap-4">
                <SummaryTile label="Products" value={summary.data?.products_count} loading={summary.loading} />
                <SummaryTile label="Reserved units" value={summary.data?.total_reserved_units} loading={summary.loading} />
                <SummaryTile label="Draft invoices" value={summary.data?.draft_invoices_count} loading={summary.loading} />
            </div>

            <SearchBar
                onSearch={handleSearch}
                placeholder="Search by product name or code..."
                value={searchTerm}
            />

            {error && <InlineAlert variant="error" message={error} onRetry={refetch} />}

            {!error && rows.length === 0 ? (
                <EmptyState
                    title={searchTerm ? 'No matching products' : 'No stock is reserved right now'}
                    description={
                        searchTerm
                            ? 'No draft invoice holds a product matching your search.'
                            : 'Products appear here while they sit on a draft invoice.'
                    }
                />
            ) : (
                <ul className="grid grid-cols-1 lg:grid-cols-2 2xl:grid-cols-3 gap-4 items-start">
                    {rows.map((r) => {
                        const isOpen = !!expanded[r.product_id];
                        const over = r.available_after_drafts < 0;
                        return (
                            <li
                                key={r.product_id}
                                className="bg-white rounded-2xl shadow-card overflow-hidden min-w-0"
                            >
                                <button
                                    type="button"
                                    onClick={() => toggle(r.product_id)}
                                    aria-expanded={isOpen}
                                    className="w-full text-left p-4 sm:p-5 hover:bg-neutral-50/60 active:bg-neutral-100 transition-colors cursor-pointer"
                                >
                                    <div className="flex items-start justify-between gap-3">
                                        <div className="min-w-0">
                                            <p className="font-semibold text-neutral-900 truncate">{r.name}</p>
                                            <p className="text-xs text-neutral-500">{r.code}</p>
                                        </div>
                                        <ChevronDown
                                            className={`w-5 h-5 text-neutral-400 flex-shrink-0 transition-transform ${isOpen ? 'rotate-180' : ''}`}
                                        />
                                    </div>

                                    <div className="mt-3 grid grid-cols-3 gap-2 sm:gap-3">
                                        <Figure label="In stock" value={fmtNum(r.in_stock)} />
                                        <Figure
                                            label="Reserved"
                                            value={fmtNum(r.reserved)}
                                            boxClass="bg-warning-50"
                                            tone="text-warning-700"
                                        />
                                        <Figure
                                            label="Available"
                                            value={fmtNum(r.available_after_drafts)}
                                            boxClass={over ? 'bg-error-50' : 'bg-success-50'}
                                            tone={over ? 'text-error-700' : 'text-success-700'}
                                        />
                                    </div>

                                    <div className="mt-3 flex flex-wrap items-center gap-2">
                                        <Badge variant="draft">
                                            {r.draft_invoice_count} draft{r.draft_invoice_count !== 1 ? 's' : ''}
                                        </Badge>
                                        {over && <Badge variant="error">Over-reserved</Badge>}
                                    </div>
                                </button>

                                {opened[r.product_id] && (
                                    <div className={isOpen ? '' : 'hidden'}>
                                        <DraftStockInvoicesPanel productId={r.product_id} />
                                    </div>
                                )}
                            </li>
                        );
                    })}
                </ul>
            )}

            {meta.totalPages > 1 && (
                <Pagination currentPage={page} totalPages={meta.totalPages} onPageChange={setPage} />
            )}
        </div>
    );
};

export default DraftStockPage;
