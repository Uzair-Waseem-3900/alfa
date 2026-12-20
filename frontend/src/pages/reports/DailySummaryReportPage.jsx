import { useState, useEffect } from 'react';
import { useNavigate } from 'react-router-dom';
import {
    CalendarDays, ChevronLeft, ChevronRight, RefreshCw, Printer, Receipt, Wallet, Undo2, CircleCheck, Filter,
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
import DailySummaryStock from '../../components/reports/DailySummaryStock';
import DailySummaryFilters from '../../components/reports/DailySummaryFilters';
import { rs, toNumber } from '../../components/reports/dailySummaryFormat';

const WHEN_BADGE = {
    advance: { label: 'Advance', variant: 'info' },
    today: { label: "Today's invoice", variant: 'success' },
    previous: { label: 'Previous invoice', variant: 'default' },
};

const invoiceColumns = [
    { key: 'bill_number', label: 'Bill #', width: '150px' },
    { key: 'customer_name', label: 'Customer' },
    { key: 'grand_total', label: 'Amount', render: (v) => rs(v) },
    { key: 'remaining_amount', label: 'Outstanding (end of day)', render: (v) => rs(v) },
    {
        key: 'payment_status',
        label: 'Status (end of day)',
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
    // Applied the moment a value is picked (no Apply button). '' = All.
    const [salesManId, setSalesManId] = useState('');
    const [linkNameId, setLinkNameId] = useState('');

    const isToday = date === today;
    const { data, error, initialLoading, refreshToken, lastUpdated, refresh } = useDailySummary(
        date, isToday, salesManId, linkNameId,
    );

    // The exact filters sent to every list and to Print — only ones actually applied.
    const filters = {
        ...(salesManId ? { sales_man_id: salesManId } : {}),
        ...(linkNameId ? { sales_man_link_name_id: linkNameId } : {}),
    };
    const filterKey = JSON.stringify(filters);

    // Real first day comes from the API (settings.DAILY_SUMMARY_START_DATE).
    const START_DATE = data?.start_date;

    useEffect(() => {
        if (!isAdmin) navigate('/dashboard', { replace: true });
    }, [isAdmin, navigate]);

    if (!isAdmin) return null;

    const handlePrint = async () => {
        setPrinting(true);
        try {
            await printReport('/reports/daily-summary/print/', { date, ...filters });
        } catch (err) {
            toast.error(extractErrorMessage(err, 'Failed to print report'));
        } finally {
            setPrinting(false);
        }
    };

    // The date input can be typed into freely — clamp to the valid window.
    const handleDateChange = (value) => {
        if (!value) return;
        setDate(START_DATE && value < START_DATE ? START_DATE : value > today ? today : value);
    };

    const prevDate = data?.prev_date;
    const nextDate = data?.next_date;
    const methods = data?.payment_methods || [];
    const methodsTotal = methods.reduce((sum, m) => sum + toNumber(m.amount), 0);

    return (
        <div className="space-y-5 sm:space-y-6">
            <div>
                <BackLink to="/reports">Back to Reports</BackLink>
                <div className="flex items-center gap-3 mt-2">
                    <div className="w-10 h-10 rounded-xl bg-gradient-to-br from-primary-700 to-accent-600 flex items-center justify-center shadow-md shadow-primary-900/20 flex-shrink-0">
                        <CalendarDays className="w-5 h-5 text-white" />
                    </div>
                    <h1 className="text-2xl sm:text-3xl font-bold text-neutral-900">Daily Summary</h1>
                </div>
                <p className="text-neutral-500 mt-1">Everything about the day on one screen: sales, cash collected and returns</p>
            </div>

            {/* Date bar: ONE row on desktop — day navigation, filters, status, actions (wraps only on small screens) */}
            <Card hover={false} className={`p-3 ${isToday && lastUpdated ? 'xl:pb-7' : ''}`}>
                <div className="flex flex-col gap-3 xl:flex-row xl:items-center">
                    <div className="flex w-full flex-wrap items-center gap-1.5 xl:w-auto xl:flex-shrink-0 xl:flex-nowrap">
                        <Button
                            size="sm" variant="secondary" icon={ChevronLeft} aria-label="Previous day" className="h-10"
                            disabled={!prevDate}
                            onClick={() => prevDate && setDate(prevDate)}
                        />
                        <input
                            type="date"
                            value={date}
                            min={START_DATE}
                            max={today}
                            onChange={(e) => handleDateChange(e.target.value)}
                            aria-label="Select day"
                            className="h-10 min-w-0 flex-1 rounded-xl border border-neutral-200 bg-white px-3 text-sm xl:flex-none text-neutral-900 shadow-sm focus:outline-none focus:ring-2 focus:ring-primary-500/30 focus:border-primary-500"
                        />
                        <Button
                            size="sm" variant="secondary" icon={ChevronRight} aria-label="Next day" className="h-10"
                            disabled={!nextDate}
                            onClick={() => nextDate && setDate(nextDate)}
                        />
                        {!isToday && (
                            <Button size="sm" variant="secondary" className="h-10" onClick={() => setDate(today)}>Today</Button>
                        )}
                        {data && (
                            <span
                                title={data.is_filtered && !isToday
                                    ? 'Filtered closed days are computed live from the data, not read from the frozen daily row.'
                                    : undefined}
                                className={`inline-flex h-8 flex-shrink-0 items-center gap-1.5 whitespace-nowrap rounded-full border px-3 text-xs font-semibold ${
                                    isToday
                                        ? 'border-success-200 bg-success-50 text-success-700'
                                        : data.is_filtered
                                            ? 'border-info-200 bg-info-50 text-info-700'
                                            : 'border-neutral-200 bg-neutral-100 text-neutral-600'
                                }`}
                            >
                                {isToday ? (
                                    <span className="relative flex h-2 w-2">
                                        <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-success-500 opacity-60" />
                                        <span className="relative inline-flex h-2 w-2 rounded-full bg-success-500" />
                                    </span>
                                ) : data.is_filtered ? (
                                    <Filter className="h-3.5 w-3.5" />
                                ) : (
                                    <CircleCheck className="h-3.5 w-3.5" />
                                )}
                                {isToday ? (data.is_filtered ? 'LIVE · Filtered' : 'LIVE')
                                    : data.is_filtered ? 'Filtered · live'
                                        : data.is_frozen ? 'Closed' : 'Closed (not stored)'}
                            </span>
                        )}
                    </div>

                    <div className="relative flex w-full flex-col gap-2 sm:flex-row sm:flex-wrap sm:items-center xl:ml-auto xl:w-auto xl:flex-shrink-0 xl:flex-nowrap">
                        <div className="grid w-full grid-cols-1 gap-2 sm:flex sm:w-auto sm:items-center">
                        <DailySummaryFilters
                            salesManId={salesManId}
                            linkNameId={linkNameId}
                            onChange={({ salesManId: sm, linkNameId: ln }) => {
                                setSalesManId(sm);
                                setLinkNameId(ln);
                            }}
                        />
                        </div>

                        <div className="grid grid-cols-2 gap-2 sm:flex sm:items-center">
                            <Button size="sm" variant="secondary" icon={RefreshCw} className="h-10 w-full sm:w-auto" onClick={refresh}>Refresh</Button>
                            <Button size="sm" variant="secondary" icon={Printer} className="h-10 w-full sm:w-auto" onClick={handlePrint} loading={printing}>Print</Button>
                        </div>
                        {isToday && lastUpdated && (
                            <span className="text-[11px] leading-none text-neutral-500 sm:basis-full sm:text-right xl:absolute xl:right-0 xl:top-full xl:mt-1.5 xl:basis-auto xl:whitespace-nowrap">
                                Updated {lastUpdated.toLocaleTimeString()} · refreshes every minute
                            </span>
                        )}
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
                        description={data.is_filtered
                            ? 'No invoices, payments or returns match the selected sales man / link name on this day.'
                            : isToday
                                ? 'New invoices, payments and returns will appear here automatically.'
                                : 'No invoices, payments or returns were recorded on this day.'}
                    />
                </Card>
            ) : data && (
                <>
                    {/* Headline figures */}
                    <section aria-label="Sales" className="space-y-3">
                        <h2 className="text-sm font-semibold uppercase tracking-wide text-neutral-500">Sales</h2>
                        <div className="grid grid-cols-1 sm:grid-cols-3 gap-3 sm:gap-4">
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
                        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3 sm:gap-4">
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
                                                <div className="flex justify-between gap-3 text-sm">
                                                    <span className="text-neutral-700 min-w-0 break-words">{m.name}</span>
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
                        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 sm:gap-4">
                            <SummaryTile label="Total Returns" value={data.total_returns} />
                            <SummaryTile label="Returns Amount" value={rs(data.total_returns_amount)} tone="error" />
                        </div>
                    </section>

                    <DailySummaryStock data={data} date={date} filters={filters} refreshToken={refreshToken} />

                    {/* Detail lists — each paginated, remounted per date */}
                    <DailySummarySection
                        key={`inv-${date}-${filterKey}`} date={date} filters={filters} title="Invoices" icon={Receipt}
                        fetchFn={reportsApi.dailySummary.invoices} columns={invoiceColumns}
                        emptyText="No invoices on this day" refreshToken={refreshToken}
                        onRowClick={(row) => navigate(`/billing/invoices/${row.id}`)}
                    />
                    <DailySummarySection
                        key={`pay-${date}-${filterKey}`} date={date} filters={filters} title="Payments Received" icon={Wallet}
                        fetchFn={reportsApi.dailySummary.payments} columns={paymentColumns}
                        emptyText="No payments on this day" refreshToken={refreshToken}
                        onRowClick={(row) => navigate(`/billing/payments/${row.id}`)}
                    />
                    <DailySummarySection
                        key={`ret-${date}-${filterKey}`} date={date} filters={filters} title="Customer Returns" icon={Undo2}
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
