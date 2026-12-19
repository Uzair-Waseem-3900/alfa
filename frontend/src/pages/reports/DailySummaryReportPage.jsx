import { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import {
    CalendarDays, ChevronLeft, ChevronRight, RefreshCw, Printer, Receipt, Wallet, Undo2, CircleCheck,
} from 'lucide-react';
import { useAuth } from '../../context/AuthContext';
import { useToast } from '../../context/ToastContext';
import { reportsApi } from '../../services/reportsApi';
import { useDailySummary } from '../../hooks/useDailySummary';
import { printReport } from '../../utils/print';
import { todayLocalDate } from '../../utils/helpers';
import { extractErrorMessage } from '../../utils/errorMessage';
import Card from '../../components/ui/Card';
import Button from '../../components/ui/Button';
import BackLink from '../../components/ui/BackLink';
import Badge from '../../components/ui/Badge';
import LoadingSpinner from '../../components/ui/LoadingSpinner';
import InlineAlert from '../../components/ui/InlineAlert';
import EmptyState from '../../components/ui/EmptyState';
import SummaryTile from '../../components/reports/SummaryTile';
import DailySummarySection from '../../components/reports/DailySummarySection';

// Fallback first day until the API reports the real one (start_date) — mirrors
// reports.models.DAILY_SUMMARY_START_DATE.
const DEFAULT_START_DATE = '2026-12-20';

const rs = (value) =>
    `Rs. ${Number(value || 0).toLocaleString('en-PK', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

const toNumber = (value) => {
    const n = typeof value === 'string' ? parseFloat(value) : value;
    return Number.isNaN(n) ? 0 : n;
};

const WHEN_BADGE = {
    advance: { label: 'Advance', variant: 'info' },
    today: { label: "Today's invoice", variant: 'success' },
    previous: { label: 'Previous invoice', variant: 'default' },
};

const invoiceColumns = [
    { key: 'bill_number', label: 'Bill #', width: '150px' },
    { key: 'customer_name', label: 'Customer' },
    { key: 'grand_total', label: 'Amount', render: (v) => rs(v) },
    { key: 'remaining_amount', label: 'Outstanding', render: (v) => rs(v) },
    {
        key: 'payment_status',
        label: 'Status',
        render: (v) => <Badge variant={v}>{v ? v.charAt(0).toUpperCase() + v.slice(1) : 'N/A'}</Badge>,
    },
];

const paymentColumns = [
    { key: 'reference_number', label: 'Reference #', width: '140px' },
    { key: 'invoice_bill_number', label: 'Bill #' },
    { key: 'customer_name', label: 'Customer' },
    { key: 'amount', label: 'Amount', render: (v) => rs(v) },
    { key: 'method_display', label: 'Method', render: (v) => <Badge>{v || 'N/A'}</Badge> },
    {
        key: 'invoice_when',
        label: 'Applied to',
        render: (v) => {
            const cfg = WHEN_BADGE[v] || WHEN_BADGE.previous;
            return <Badge variant={cfg.variant}>{cfg.label}</Badge>;
        },
    },
];

const returnColumns = [
    { key: 'reference_number', label: 'Reference #', width: '140px' },
    { key: 'bill_number', label: 'Bill #' },
    { key: 'customer_name', label: 'Customer' },
    { key: 'total_return_amount', label: 'Return Amount', render: (v) => rs(v) },
];

const DailySummaryReportPage = () => {
    const { user } = useAuth();
    const navigate = useNavigate();
    const { toast } = useToast();
    const isAdmin = user?.role === 'admin' || user?.role === 'superuser';

    const today = todayLocalDate();
    const [date, setDate] = useState(today);
    const [printing, setPrinting] = useState(false);

    const isToday = date === today;
    const { data, error, initialLoading, refreshToken, lastUpdated, refresh } = useDailySummary(date, isToday);

    const START_DATE = data?.start_date || DEFAULT_START_DATE;

    if (!isAdmin) {
        navigate('/dashboard');
        return null;
    }

    const handlePrint = async () => {
        setPrinting(true);
        try {
            await printReport('/reports/daily-summary/print/', { date });
        } catch (err) {
            toast.error(extractErrorMessage(err, 'Failed to print report'));
        } finally {
            setPrinting(false);
        }
    };

    // The date input can be typed into freely — clamp to the valid window.
    const handleDateChange = (value) => {
        if (!value) return;
        setDate(value < START_DATE ? START_DATE : value > today ? today : value);
    };

    const prevDate = data?.prev_date;
    const nextDate = data?.next_date;
    const methods = data?.payment_methods || [];
    const methodsTotal = methods.reduce((sum, m) => sum + toNumber(m.amount), 0);

    return (
        <div className="space-y-6">
            <div>
                <BackLink to="/reports">Back to Reports</BackLink>
                <div className="flex items-center gap-3 mt-2">
                    <div className="w-10 h-10 rounded-xl bg-gradient-to-br from-primary-700 to-accent-600 flex items-center justify-center shadow-md shadow-primary-900/20 flex-shrink-0">
                        <CalendarDays className="w-5 h-5 text-white" />
                    </div>
                    <h1 className="text-3xl font-bold text-neutral-900">Daily Summary</h1>
                </div>
                <p className="text-neutral-500 mt-1">Everything about the day on one screen: sales, cash collected and returns</p>
            </div>

            {/* Date bar */}
            <Card hover={false} className="p-4">
                <div className="flex flex-wrap items-center gap-3">
                    <Button
                        variant="secondary" icon={ChevronLeft} aria-label="Previous day"
                        disabled={!prevDate || date === START_DATE}
                        onClick={() => prevDate && setDate(prevDate)}
                    />
                    <input
                        type="date"
                        value={date}
                        min={START_DATE}
                        max={today}
                        onChange={(e) => handleDateChange(e.target.value)}
                        aria-label="Select day"
                        className="px-3 py-2 rounded-lg border border-neutral-200 bg-white text-neutral-900 focus:outline-none focus:ring-2 focus:ring-primary-500"
                    />
                    <Button
                        variant="secondary" icon={ChevronRight} aria-label="Next day"
                        disabled={!nextDate}
                        onClick={() => nextDate && setDate(nextDate)}
                    />
                    {!isToday && (
                        <Button variant="secondary" onClick={() => setDate(today)}>Today</Button>
                    )}

                    {data && (
                        isToday ? (
                            <span className="inline-flex items-center gap-2 text-sm font-medium text-success-700 bg-success-50 border border-success-200 rounded-full px-3 py-1">
                                <span className="relative flex h-2 w-2">
                                    <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-success-500 opacity-60" />
                                    <span className="relative inline-flex rounded-full h-2 w-2 bg-success-500" />
                                </span>
                                LIVE
                            </span>
                        ) : (
                            <span className="inline-flex items-center gap-1.5 text-sm font-medium text-neutral-600 bg-neutral-100 border border-neutral-200 rounded-full px-3 py-1">
                                <CircleCheck className="w-4 h-4" />
                                {data.is_frozen ? 'Closed' : 'Closed (not yet stored)'}
                            </span>
                        )
                    )}

                    <div className="ml-auto flex items-center gap-3">
                        {isToday && lastUpdated && (
                            <span className="hidden sm:inline text-xs text-neutral-500">
                                Updated {lastUpdated.toLocaleTimeString()} · refreshes every minute
                            </span>
                        )}
                        <Button variant="secondary" icon={RefreshCw} onClick={refresh}>Refresh</Button>
                        <Button variant="secondary" icon={Printer} onClick={handlePrint} loading={printing}>Print</Button>
                    </div>
                </div>
            </Card>

            {error && <InlineAlert variant="error" message={error} onRetry={refresh} />}

            {initialLoading ? (
                <div className="flex items-center justify-center min-h-[40vh]">
                    <LoadingSpinner size="lg" />
                </div>
            ) : data && !data.has_activity ? (
                <Card hover={false}>
                    <EmptyState
                        title={isToday ? 'No work done yet today' : 'No work done on this day'}
                        description={isToday
                            ? 'New invoices, payments and returns will appear here automatically.'
                            : 'No invoices, payments or returns were recorded on this day.'}
                    />
                </Card>
            ) : data && (
                <>
                    {/* Headline figures */}
                    <section aria-label="Sales" className="space-y-3">
                        <h2 className="text-sm font-semibold uppercase tracking-wide text-neutral-500">Sales</h2>
                        <div className="grid grid-cols-1 sm:grid-cols-3 gap-4">
                            <SummaryTile label="Total Invoices" value={data.total_invoices} />
                            <SummaryTile label="Invoices Amount" value={rs(data.total_invoices_amount)} />
                            <SummaryTile
                                label="Net Outstanding From Today's Invoices"
                                value={rs(data.net_outstanding_today_invoices)}
                                hint="Invoices amount minus cash collected against today's invoices"
                                tone={toNumber(data.net_outstanding_today_invoices) > 0 ? 'warning' : 'success'}
                            />
                        </div>
                    </section>

                    <section aria-label="Cash collected" className="space-y-3">
                        <h2 className="text-sm font-semibold uppercase tracking-wide text-neutral-500">Cash Collected</h2>
                        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
                            <SummaryTile
                                label="Total Cash Collected" emphasis tone="success"
                                value={rs(data.total_cash_collected)}
                                hint={`${data.total_payments} payment${data.total_payments === 1 ? '' : 's'} received`}
                            />
                            <SummaryTile
                                label="Collected On Today's Invoices" value={rs(data.cash_on_today_invoices)}
                            />
                            <SummaryTile
                                label="Collected On Previous Invoices" value={rs(data.cash_on_previous_invoices)}
                            />
                            <SummaryTile
                                label="Advance Payments" tone="primary"
                                value={rs(data.advance_payments_amount)}
                                hint={`${data.advance_payments_count} advance payment${data.advance_payments_count === 1 ? '' : 's'} (included in the total)`}
                            />
                            <SummaryTile label="Payments Received" value={data.total_payments} />
                        </div>

                        {methods.length > 0 && (
                            <Card hover={false} className="p-4">
                                <p className="text-sm font-medium text-neutral-700 mb-3">By payment method</p>
                                <ul className="space-y-3">
                                    {methods.map((m) => {
                                        const pct = methodsTotal > 0 ? (toNumber(m.amount) / methodsTotal) * 100 : 0;
                                        return (
                                            <li key={m.name}>
                                                <div className="flex justify-between text-sm">
                                                    <span className="text-neutral-700">{m.name}</span>
                                                    <span className="font-semibold tabular-nums text-neutral-900">{rs(m.amount)}</span>
                                                </div>
                                                <div className="mt-1 h-2 rounded-full bg-neutral-100 overflow-hidden">
                                                    <div
                                                        className="h-full rounded-full bg-gradient-to-r from-primary-700 to-accent-600"
                                                        style={{ width: `${pct}%` }}
                                                    />
                                                </div>
                                            </li>
                                        );
                                    })}
                                </ul>
                            </Card>
                        )}
                    </section>

                    <section aria-label="Returns" className="space-y-3">
                        <h2 className="text-sm font-semibold uppercase tracking-wide text-neutral-500">Returns</h2>
                        <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
                            <SummaryTile label="Total Returns" value={data.total_returns} />
                            <SummaryTile label="Returns Amount" value={rs(data.total_returns_amount)} tone="error" />
                        </div>
                    </section>

                    {/* Detail lists — each paginated, remounted per date */}
                    <DailySummarySection
                        key={`inv-${date}`} date={date} title="Invoices" icon={Receipt}
                        fetchFn={reportsApi.dailySummary.invoices} columns={invoiceColumns}
                        emptyText="No invoices on this day" refreshToken={refreshToken}
                        onRowClick={(row) => navigate(`/billing/invoices/${row.id}`)}
                    />
                    <DailySummarySection
                        key={`pay-${date}`} date={date} title="Payments Received" icon={Wallet}
                        fetchFn={reportsApi.dailySummary.payments} columns={paymentColumns}
                        emptyText="No payments on this day" refreshToken={refreshToken}
                        onRowClick={(row) => navigate(`/billing/payments/${row.id}`)}
                    />
                    <DailySummarySection
                        key={`ret-${date}`} date={date} title="Customer Returns" icon={Undo2}
                        fetchFn={reportsApi.dailySummary.returns} columns={returnColumns}
                        emptyText="No returns on this day" refreshToken={refreshToken}
                        onRowClick={(row) => navigate(`/billing/returns/${row.id}`)}
                    />
                </>
            )}
        </div>
    );
};

export default DailySummaryReportPage;
