import { useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { ArrowRightLeft, Search, X } from 'lucide-react';
import { useToast } from '../../context/ToastContext';
import { billingApi } from '../../services/billingApi';
import { handoverApi } from '../../services/handoverApi';
import { usePaginatedList } from '../../hooks/usePaginatedList';
import { extractErrorMessage } from '../../utils/errorMessage';
import InvoiceStatusBadge from '../../components/billing/InvoiceStatusBadge';
import Button from '../../components/ui/Button';
import Card from '../../components/ui/Card';
import ConfirmDialog from '../../components/ui/ConfirmDialog';
import EmptyState from '../../components/ui/EmptyState';
import InlineAlert from '../../components/ui/InlineAlert';
import Input from '../../components/ui/Input';
import TableSkeleton from '../../components/ui/TableSkeleton';
import Pagination from '../../components/ui/Pagination';
import PersonSelect from '../../components/handover/PersonSelect';
import Table from '../../components/ui/Table';

// The backend rejects more than this in one request.
const MAX_SELECTION = 500;
const NO_SEARCH = { holder_id: '', bill_number: '', customer_name: '' };

const money = (value) => (parseFloat(value) || 0).toFixed(2);

const Checkbox = (props) => (
    <label className="inline-flex items-center justify-center w-11 h-11 -m-3 cursor-pointer" onClick={(e) => e.stopPropagation()}>
        <input type="checkbox" className="w-4 h-4 accent-primary-600 cursor-pointer" {...props} />
    </label>
);

const BulkTransferPage = () => {
    const { toast } = useToast();
    const [searchParams] = useSearchParams();
    const initial = { ...NO_SEARCH, holder_id: searchParams.get('from') || '' };

    const [form, setForm] = useState(initial);
    const [selected, setSelected] = useState([]);
    const [toPersonId, setToPersonId] = useState('');
    const [toName, setToName] = useState('');
    const [confirming, setConfirming] = useState(false);
    const [saving, setSaving] = useState(false);

    const {
        data: invoices, meta, page, setPage, loading, hasLoadedOnce, error,
        setFilters, refetch,
    } = usePaginatedList(
        (params) => billingApi.invoices.getAll(params),
        Object.fromEntries(Object.entries(initial).filter(([, v]) => v)),
    );

    // The selection survives paging, but never a change of search: rows that
    // are no longer listed must not be transferred by accident.
    const applySearch = (values) => {
        setForm(values);
        setSelected([]);
        setFilters(Object.fromEntries(Object.entries(values).filter(([, v]) => v)));
    };

    const select = (ids) => {
        if (ids.length > MAX_SELECTION) {
            toast.error(`You can transfer up to ${MAX_SELECTION} invoices at once.`);
            return;
        }
        setSelected(ids);
    };

    const pageIds = invoices.map((invoice) => invoice.id);
    const wholePageSelected = pageIds.length > 0 && pageIds.every((id) => selected.includes(id));

    const transfer = async () => {
        setSaving(true);
        try {
            const { moved, unchanged } = await handoverApi.invoices.handOver(toPersonId, selected);
            const already = unchanged ? ` ${unchanged} already held.` : '';
            toast.success(`${moved} invoice(s) transferred to ${toName}.${already}`);
            setSelected([]);
            // The transferred rows may have left this list, taking the page with them.
            if (page > 1) setPage(1);
            else refetch();
        } catch (err) {
            toast.error(extractErrorMessage(err, 'Failed to transfer invoices.'));
        } finally {
            setSaving(false);
            setConfirming(false);
        }
    };

    const columns = [
        {
            key: 'select',
            width: '48px',
            label: (
                <Checkbox
                    checked={wholePageSelected}
                    onChange={() => select(
                        wholePageSelected
                            ? selected.filter((id) => !pageIds.includes(id))
                            : [...new Set([...selected, ...pageIds])]
                    )}
                    aria-label="Select all invoices on this page"
                />
            ),
            render: (_, row) => (
                <Checkbox
                    checked={selected.includes(row.id)}
                    onChange={() => select(
                        selected.includes(row.id)
                            ? selected.filter((id) => id !== row.id)
                            : [...selected, row.id]
                    )}
                    aria-label={`Select invoice ${row.bill_number}`}
                />
            ),
        },
        { key: 'bill_number', label: 'Bill #', render: (value) => <span className="font-medium text-neutral-900 whitespace-nowrap">{value}</span> },
        { key: 'customer', label: 'Customer', render: (value) => value?.name || 'N/A' },
        { key: 'holder_name', label: 'Held By', render: (value) => value || 'N/A' },
        { key: 'status', label: 'Status', render: (value) => <InvoiceStatusBadge status={value} /> },
        { key: 'grand_total', label: 'Total (PKR)', render: (value) => <span className="tabular-nums">{money(value)}</span> },
        { key: 'credit_outstanding', label: 'Outstanding (PKR)', render: (value) => <span className="tabular-nums">{money(value)}</span> },
        { key: 'created_at', label: 'Created', render: (value) => new Date(value).toLocaleDateString() },
    ];

    return (
        <div className="space-y-6">
            <div>
                <h1 className="text-3xl font-bold text-neutral-900">Bulk Transfer</h1>
                <p className="text-neutral-500 mt-1">Pick invoices and transfer them to another person</p>
            </div>

            <Card className="p-4 sm:p-5" hover={false}>
                <form
                    className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3 items-end"
                    onSubmit={(e) => { e.preventDefault(); applySearch(form); }}
                >
                    <PersonSelect
                        label="Currently held by"
                        value={form.holder_id}
                        onChange={(value) => applySearch({ ...form, holder_id: value })}
                        placeholder="Anyone"
                    />
                    <Input
                        label="Bill Number"
                        value={form.bill_number}
                        onChange={(e) => setForm({ ...form, bill_number: e.target.value })}
                    />
                    <Input
                        label="Customer Name"
                        value={form.customer_name}
                        onChange={(e) => setForm({ ...form, customer_name: e.target.value })}
                    />
                    <div className="flex gap-2">
                        <Button type="submit" icon={Search} className="flex-1">Search</Button>
                        <Button variant="secondary" icon={X} onClick={() => applySearch(NO_SEARCH)}>Clear</Button>
                    </div>
                </form>
            </Card>

            <Card className="p-4 sm:p-5" hover={false}>
                <div className="flex flex-col sm:flex-row sm:items-end justify-between gap-3">
                    <PersonSelect
                        label="Transfer to"
                        value={toPersonId}
                        onChange={(id, name) => { setToPersonId(id); setToName(name); }}
                        placeholder="Choose a person..."
                        className="w-full sm:max-w-xs"
                    />
                    <div className="flex items-center gap-3 flex-wrap">
                        <p className="text-sm text-neutral-600" role="status">{selected.length} selected</p>
                        {selected.length > 0 && (
                            <Button variant="secondary" onClick={() => setSelected([])}>Clear Selection</Button>
                        )}
                        <Button
                            icon={ArrowRightLeft}
                            disabled={!toPersonId || selected.length === 0 || loading}
                            onClick={() => setConfirming(true)}
                        >
                            Transfer
                        </Button>
                    </div>
                </div>
            </Card>

            {error && <InlineAlert variant="error" message={error} onRetry={refetch} />}

            <Card className="p-0 overflow-hidden" hover={false}>
                {loading || !hasLoadedOnce ? (
                    <TableSkeleton />
                ) : invoices.length === 0 ? (
                    <EmptyState title="No invoices found" description="Change the search to see invoices." />
                ) : (
                    <Table columns={columns} data={invoices} stacked />
                )}
            </Card>

            {meta.totalPages > 1 && (
                <Pagination
                    className="flex-wrap gap-2"
                    currentPage={meta.currentPage}
                    totalPages={meta.totalPages}
                    onPageChange={setPage}
                />
            )}

            <ConfirmDialog
                isOpen={confirming}
                onClose={() => setConfirming(false)}
                onConfirm={transfer}
                title="Transfer Invoices"
                message={`Transfer ${selected.length} invoice(s) to ${toName}?`}
                confirmText="Transfer"
                variant="primary"
                loading={saving}
            />
        </div>
    );
};

export default BulkTransferPage;
