import { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { FileText, Pencil, Plus, Trash2 } from 'lucide-react';
import { useAuth } from '../../context/AuthContext';
import { useToast } from '../../context/ToastContext';
import { handoverApi } from '../../services/handoverApi';
import { usePersonList } from '../../hooks/useHandover';
import { extractErrorMessage } from '../../utils/errorMessage';
import Badge from '../../components/ui/Badge';
import Button from '../../components/ui/Button';
import Card from '../../components/ui/Card';
import ConfirmDialog from '../../components/ui/ConfirmDialog';
import EmptyState from '../../components/ui/EmptyState';
import InlineAlert from '../../components/ui/InlineAlert';
import Input from '../../components/ui/Input';
import LoadingSpinner from '../../components/ui/LoadingSpinner';
import Modal from '../../components/ui/Modal';
import Pagination from '../../components/ui/Pagination';
import SearchBar from '../../components/ui/SearchBar';
import Table from '../../components/ui/Table';

const PersonsPage = () => {
    const { user } = useAuth();
    const isAdmin = user?.role === 'admin' || user?.role === 'superuser';
    const navigate = useNavigate();
    const { toast } = useToast();
    const { data, meta, page, setPage, loading, initialLoading, hasLoadedOnce, error, setFilters, refetch } = usePersonList();

    const [searchTerm, setSearchTerm] = useState('');
    const [editing, setEditing] = useState(null); // null | {id?, name}
    const [nameError, setNameError] = useState('');
    const [saving, setSaving] = useState(false);
    const [deleteTarget, setDeleteTarget] = useState(null);
    const [deleting, setDeleting] = useState(false);

    const handleSearch = (value) => {
        setSearchTerm(value);
        setFilters(value ? { search: value } : {});
    };

    const openForm = (person) => {
        setNameError('');
        setEditing(person);
    };

    const handleSubmit = async (e) => {
        e.preventDefault();
        const name = editing.name.trim();
        if (!name) {
            setNameError('Name is required.');
            return;
        }
        setSaving(true);
        try {
            if (editing.id) await handoverApi.persons.update(editing.id, { name });
            else await handoverApi.persons.create({ name });
            toast.success(editing.id ? 'Person updated.' : 'Person added.');
            setEditing(null);
            refetch();
        } catch (err) {
            const message = extractErrorMessage(err, 'Failed to save person.');
            setNameError(message);
            toast.error(message);
        } finally {
            setSaving(false);
        }
    };

    const handleDelete = async () => {
        setDeleting(true);
        try {
            await handoverApi.persons.delete(deleteTarget.id);
            toast.success('Person deleted.');
            setDeleteTarget(null);
            if (data.length === 1 && page > 1) setPage(page - 1);
            else refetch();
        } catch (err) {
            toast.error(extractErrorMessage(err, 'Failed to delete person.'));
            setDeleteTarget(null);
        } finally {
            setDeleting(false);
        }
    };

    const columns = [
        {
            key: 'name',
            label: 'Name',
            render: (value, row) => (
                <span className="flex items-center gap-2 flex-wrap">
                    <span className="font-medium text-neutral-900">{value}</span>
                    {row.is_default && <Badge variant="info">Default</Badge>}
                </span>
            ),
        },
        {
            key: 'actions',
            label: 'Actions',
            render: (_, row) => (
                <div className="flex gap-2 flex-wrap justify-end">
                    <Button size="sm" variant="secondary" icon={FileText} onClick={() => navigate(`/handover/transfer?from=${row.id}`)}>
                        Invoices
                    </Button>
                    {isAdmin && (
                        <Button size="sm" variant="secondary" icon={Pencil} onClick={() => openForm({ id: row.id, name: row.name })}>
                            Edit
                        </Button>
                    )}
                    {isAdmin && !row.is_default && (
                        <Button size="sm" variant="danger" icon={Trash2} onClick={() => setDeleteTarget(row)}>
                            Delete
                        </Button>
                    )}
                </div>
            ),
        },
    ];

    if (initialLoading || !hasLoadedOnce) {
        return (
            <div className="flex items-center justify-center min-h-[60vh]">
                <LoadingSpinner size="lg" />
            </div>
        );
    }

    return (
        <div className="space-y-6">
            <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
                <div>
                    <h1 className="text-3xl font-bold text-neutral-900">Invoice Holders</h1>
                    <p className="text-neutral-500 mt-1">People who can hold invoices</p>
                </div>
                <Button icon={Plus} onClick={() => openForm({ name: '' })}>Add Person</Button>
            </div>

            <SearchBar
                onSearch={handleSearch}
                onClear={() => handleSearch('')}
                placeholder="Search by name..."
                value={searchTerm}
            />

            {error && <InlineAlert variant="error" message={error} onRetry={refetch} />}

            <Card className={`p-0 overflow-hidden transition-opacity ${loading ? 'opacity-60' : ''}`} hover={false}>
                {data.length === 0 ? (
                    <EmptyState title="No persons found" description="Add a person or change your search." />
                ) : (
                    <Table columns={columns} data={data} stacked />
                )}
            </Card>

            {meta.totalPages > 1 && (
                <Pagination currentPage={meta.currentPage} totalPages={meta.totalPages} onPageChange={setPage} />
            )}

            <Modal isOpen={!!editing} onClose={() => setEditing(null)} title={editing?.id ? 'Edit Person' : 'Add Person'}>
                <form onSubmit={handleSubmit} className="space-y-4">
                    <Input
                        label="Name"
                        value={editing?.name ?? ''}
                        onChange={(e) => {
                            setNameError('');
                            setEditing({ ...editing, name: e.target.value });
                        }}
                        error={nameError}
                        maxLength={255}
                        autoFocus
                        required
                    />
                    <div className="flex justify-end gap-3">
                        <Button variant="secondary" onClick={() => setEditing(null)}>Cancel</Button>
                        <Button type="submit" loading={saving}>Save</Button>
                    </div>
                </form>
            </Modal>

            <ConfirmDialog
                isOpen={!!deleteTarget}
                onClose={() => setDeleteTarget(null)}
                onConfirm={handleDelete}
                title="Delete Person"
                message={`Delete ${deleteTarget?.name}? This only works when they hold no invoices.`}
                confirmText="Delete"
                variant="danger"
                loading={deleting}
            />
        </div>
    );
};

export default PersonsPage;
