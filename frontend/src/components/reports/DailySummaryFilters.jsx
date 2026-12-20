import PropTypes from 'prop-types';
import { Users, Link2 } from 'lucide-react';
import Dropdown from '../ui/Dropdown';
import { useSalesManFilterOptions } from '../../hooks/useSalesManFilterOptions';

// The Sales Man / Sales Man Link Name pair that sits beside the date on the
// Daily Summary page. Same two filters and cascade as the Invoices report
// (picking a sales man narrows the link names to his own and clears a link
// name that no longer fits), but applied the moment a value is chosen — there
// is no Apply button. "All ..." (or the x) clears a filter.
const DailySummaryFilters = ({ salesManId, linkNameId, onChange }) => {
    const { salesMen, linkNames, linkNamesLoading } = useSalesManFilterOptions(true, salesManId);

    return (
        <>
            <Dropdown
                label="Sales Man"
                inlineLabel
                className="w-full sm:w-52 xl:w-52"
                icon={Users}
                value={salesManId}
                onChange={(value) => onChange({ salesManId: value, linkNameId: '' })}
                options={salesMen.map((sm) => ({ value: sm.id, label: `${sm.name} (${sm.code})` }))}
                placeholder="All Sales Men"
                clearLabel="All Sales Men"
            />
            <Dropdown
                label="Link"
                inlineLabel
                className="w-full sm:w-48 xl:w-44"
                icon={Link2}
                value={linkNameId}
                onChange={(value) => onChange({ salesManId, linkNameId: value })}
                options={linkNames.map((ln) => ({ value: ln.id, label: ln.name }))}
                placeholder="All Link Names"
                clearLabel="All Link Names"
                loading={linkNamesLoading}
                disabled={linkNamesLoading}
            />
        </>
    );
};

DailySummaryFilters.propTypes = {
    salesManId: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
    linkNameId: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
    onChange: PropTypes.func.isRequired,
};

DailySummaryFilters.defaultProps = {
    salesManId: '',
    linkNameId: '',
};

export default DailySummaryFilters;
