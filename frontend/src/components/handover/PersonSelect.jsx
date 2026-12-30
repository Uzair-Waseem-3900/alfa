import { useEffect, useState } from 'react';
import PropTypes from 'prop-types';
import { useToast } from '../../context/ToastContext';
import { handoverApi } from '../../services/handoverApi';
import { extractErrorMessage } from '../../utils/errorMessage';
import SearchableSelect from '../ui/SearchableSelect';

// Person picker. Searching happens on the server (backend/search.py), and
// nothing is requested until the user types.
const PersonSelect = ({
    value, onChange, label, placeholder = 'Search by name...', className = '', knownName = '', clearable = true,
}) => {
    const { toast } = useToast();
    const [name, setName] = useState('');

    // A preselected person (e.g. from a link) arrives as an id only.
    useEffect(() => {
        if (value && !name && !knownName) {
            handoverApi.persons.getById(value).then((p) => setName(p.name)).catch(() => {});
        }
    }, [value, name, knownName]);

    const search = async (term) => {
        try {
            const data = await handoverApi.persons.getAll({ search: term, page_size: 20 });
            return data.results.map((p) => ({ value: p.id, label: p.name }));
        } catch (err) {
            toast.error(extractErrorMessage(err, 'Failed to search persons.'));
            return [];
        }
    };

    const handleChange = (id, option) => {
        setName(option?.label || '');
        onChange(id, option?.label || '');
    };

    return (
        <div className={`relative ${className}`}>
            <SearchableSelect
                label={label}
                value={value}
                selectedLabel={value ? knownName || name : ''}
                onSearch={search}
                onChange={handleChange}
                placeholder={placeholder}
            />
            {value && clearable && (
                <button
                    type="button"
                    onClick={() => handleChange('', null)}
                    className="absolute right-0 top-0 text-xs font-medium text-primary-600 hover:text-primary-700"
                    aria-label={`Clear ${label}`}
                >
                    Clear
                </button>
            )}
        </div>
    );
};

PersonSelect.propTypes = {
    value: PropTypes.oneOfType([PropTypes.number, PropTypes.string]).isRequired,
    onChange: PropTypes.func.isRequired,
    label: PropTypes.string.isRequired,
    placeholder: PropTypes.string,
    className: PropTypes.string,
    // Pass when the caller already has the name, to skip the lookup by id.
    knownName: PropTypes.string,
    clearable: PropTypes.bool,
};

export default PersonSelect;
