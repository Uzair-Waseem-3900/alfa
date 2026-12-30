import { useState } from 'react';
import PropTypes from 'prop-types';
import { ArrowRight, ArrowRightLeft, UserRound } from 'lucide-react';
import { useInvoiceHandoverHistory } from '../../hooks/useHandover';
import Card from '../ui/Card';
import Button from '../ui/Button';
import InlineAlert from '../ui/InlineAlert';
import LoadingSpinner from '../ui/LoadingSpinner';
import Pagination from '../ui/Pagination';
import HandOverModal from './HandOverModal';

// Current holder of one invoice, plus who had it before.
const HolderCard = ({ invoiceId, holderName, onChanged }) => {
    const { data, meta, page, setPage, hasLoadedOnce, error, refetch } = useInvoiceHandoverHistory(invoiceId);
    const [showModal, setShowModal] = useState(false);

    const handleDone = ({ personId, personName }) => {
        setShowModal(false);
        // The new entry is the newest, so show the first page.
        if (page > 1) setPage(1);
        else refetch();
        onChanged(personId, personName);
    };

    return (
        <Card className="p-6" hover={false}>
            <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
                <div className="flex items-center gap-3">
                    <div className="w-10 h-10 rounded-xl bg-primary-50 flex items-center justify-center flex-shrink-0">
                        <UserRound className="w-5 h-5 text-primary-600" />
                    </div>
                    <div>
                        <p className="text-sm text-neutral-500">Held by</p>
                        <p className="font-semibold text-neutral-900">{holderName || 'N/A'}</p>
                    </div>
                </div>
                <Button variant="secondary" icon={ArrowRightLeft} onClick={() => setShowModal(true)}>
                    Hand Over
                </Button>
            </div>

            <div className="mt-4 border-t border-neutral-100 pt-4">
                <h3 className="text-sm font-semibold text-neutral-900 mb-2">Handover History</h3>
                {error && <InlineAlert variant="error" message={error} onRetry={refetch} />}
                {!hasLoadedOnce ? (
                    <LoadingSpinner size="sm" />
                ) : !error && data.length === 0 ? (
                    <p className="text-sm text-neutral-500">This invoice has not been handed over yet.</p>
                ) : (
                    <ul className="divide-y divide-neutral-100">
                        {data.map((entry) => (
                            <li key={entry.id} className="py-2 flex flex-col sm:flex-row sm:items-center justify-between gap-1">
                                <span className="text-sm text-neutral-800 flex items-center gap-2 flex-wrap">
                                    {entry.from_person_name || 'N/A'}
                                    <ArrowRight className="w-4 h-4 text-neutral-400" aria-label="to" />
                                    <span className="font-medium">{entry.to_person_name}</span>
                                </span>
                                <span className="text-xs text-neutral-500">
                                    {new Date(entry.created_at).toLocaleString()} by {entry.handed_by || 'N/A'}
                                </span>
                            </li>
                        ))}
                    </ul>
                )}
                {meta.totalPages > 1 && (
                    <Pagination
                        className="mt-3 flex-wrap gap-2"
                        currentPage={meta.currentPage}
                        totalPages={meta.totalPages}
                        onPageChange={setPage}
                    />
                )}
            </div>

            <HandOverModal
                isOpen={showModal}
                onClose={() => setShowModal(false)}
                invoiceIds={[invoiceId]}
                onDone={handleDone}
            />
        </Card>
    );
};

HolderCard.propTypes = {
    invoiceId: PropTypes.number.isRequired,
    holderName: PropTypes.string,
    onChanged: PropTypes.func.isRequired,
};

export default HolderCard;
