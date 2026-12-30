import PropTypes from 'prop-types';

// Placeholder rows shown while a list is on its way.
const TableSkeleton = ({ rows = 8 }) => (
    <div className="divide-y divide-neutral-100 animate-pulse motion-reduce:animate-none" role="status" aria-label="Loading">
        {Array.from({ length: rows }, (_, i) => (
            <div key={i} className="flex items-center gap-4 px-4 py-4">
                <div className="h-4 w-24 rounded bg-neutral-200" />
                <div className="h-4 flex-1 rounded bg-neutral-100" />
                <div className="hidden sm:block h-4 w-24 rounded bg-neutral-100" />
                <div className="h-4 w-16 rounded bg-neutral-200" />
            </div>
        ))}
    </div>
);

TableSkeleton.propTypes = {
    rows: PropTypes.number,
};

export default TableSkeleton;
