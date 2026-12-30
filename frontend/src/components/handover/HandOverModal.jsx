import { useState, useEffect } from 'react';
import PropTypes from 'prop-types';
import { ArrowRightLeft } from 'lucide-react';
import { useToast } from '../../context/ToastContext';
import { handoverApi } from '../../services/handoverApi';
import { extractErrorMessage } from '../../utils/errorMessage';
import Modal from '../ui/Modal';
import Button from '../ui/Button';
import PersonSelect from './PersonSelect';

// Gives one or many invoices to a person.
const HandOverModal = ({ isOpen, onClose, invoiceIds, onDone }) => {
    const { toast } = useToast();
    const [personId, setPersonId] = useState('');
    const [personName, setPersonName] = useState('');
    const [saving, setSaving] = useState(false);

    useEffect(() => {
        if (isOpen) setPersonId('');
    }, [isOpen]);

    const handleSubmit = async (e) => {
        e.preventDefault();
        setSaving(true);
        try {
            const { moved, unchanged } = await handoverApi.invoices.handOver(personId, invoiceIds);
            const already = unchanged ? ` ${unchanged} already held.` : '';
            toast.success(`${moved} invoice(s) handed to ${personName}.${already}`);
            onDone({ personId, personName });
        } catch (err) {
            toast.error(extractErrorMessage(err, 'Failed to hand over invoices.'));
        } finally {
            setSaving(false);
        }
    };

    return (
        <Modal isOpen={isOpen} onClose={onClose} title="Hand Over Invoices">
            {/* min height keeps the dropdown inside the scrolling modal */}
            <form onSubmit={handleSubmit} className="flex flex-col gap-4 min-h-[22rem]">
                <p className="text-sm text-neutral-500">
                    Choose who now holds {invoiceIds.length === 1 ? 'this invoice' : `these ${invoiceIds.length} invoices`}.
                </p>
                <PersonSelect
                    label="Person"
                    value={personId}
                    onChange={(id, name) => { setPersonId(id); setPersonName(name); }}
                />
                <div className="flex justify-end gap-3 mt-auto">
                    <Button variant="secondary" onClick={onClose}>Cancel</Button>
                    <Button type="submit" icon={ArrowRightLeft} loading={saving} disabled={!personId}>
                        Hand Over
                    </Button>
                </div>
            </form>
        </Modal>
    );
};

HandOverModal.propTypes = {
    isOpen: PropTypes.bool.isRequired,
    onClose: PropTypes.func.isRequired,
    invoiceIds: PropTypes.arrayOf(PropTypes.number).isRequired,
    onDone: PropTypes.func.isRequired,
};

export default HandOverModal;
