import { motion } from 'framer-motion';
import PropTypes from 'prop-types';

// `stacked` shows one card per row below the md breakpoint instead of a
// sideways-scrolling table. Columns keyed 'select' and 'actions' are laid out
// on their own; every other column becomes a label/value pair.
const StackedRows = ({ columns, data, onRowClick }) => {
    const select = columns.find((col) => col.key === 'select');
    const actions = columns.find((col) => col.key === 'actions');
    const fields = columns.filter((col) => col !== select && col !== actions);
    const cell = (col, row) => (col.render ? col.render(row[col.key], row) : row[col.key]);

    return (
        <div className="md:hidden divide-y divide-neutral-100">
            {select && (
                <div className="flex items-center gap-4 px-4 py-3 text-sm text-neutral-600">
                    {select.label}
                    Select all on this page
                </div>
            )}
            {data.map((row, index) => (
                <div
                    key={row.id || index}
                    className={`flex gap-4 p-4 ${onRowClick ? 'cursor-pointer active:bg-neutral-50' : ''}`}
                    onClick={() => onRowClick?.(row)}
                >
                    {select && <div className="pt-1">{cell(select, row)}</div>}
                    <div className="flex-1 min-w-0 space-y-3">
                        <dl className="grid grid-cols-2 gap-x-3 gap-y-2">
                            {fields.map((col) => (
                                <div key={col.key} className="min-w-0">
                                    <dt className="text-xs text-neutral-500">{col.label}</dt>
                                    <dd className="text-sm text-neutral-800 break-words">{cell(col, row)}</dd>
                                </div>
                            ))}
                        </dl>
                        {actions && <div>{cell(actions, row)}</div>}
                    </div>
                </div>
            ))}
        </div>
    );
};

StackedRows.propTypes = {
    columns: PropTypes.array.isRequired,
    data: PropTypes.array.isRequired,
    onRowClick: PropTypes.func,
};

const Table = ({ columns, data, onRowClick, className = '', stacked = false, ...props }) => {
    return (
        <>
        {stacked && <StackedRows columns={columns} data={data} onRowClick={onRowClick} />}
        <div className={`overflow-x-auto ${stacked ? 'hidden md:block' : ''} ${className}`}>
            <table className="w-full" {...props}>
                <thead>
                    <tr className="border-b border-neutral-200">
                        {columns.map((col) => (
                            <th
                                key={col.key}
                                className="px-4 py-3 text-left text-xs font-medium text-neutral-500 uppercase tracking-wider"
                                style={{ width: col.width }}
                            >
                                {col.label}
                            </th>
                        ))}
                    </tr>
                </thead>
                <tbody className="divide-y divide-neutral-100">
                    {data.length === 0 ? (
                        <tr>
                            <td colSpan={columns.length} className="px-4 py-8 text-center text-neutral-500">
                                No data available
                            </td>
                        </tr>
                    ) : (
                        data.map((row, index) => (
                            <motion.tr
                                key={row.id || index}
                                initial={{ opacity: 0 }}
                                animate={{ opacity: 1 }}
                                transition={{ delay: Math.min(index, 6) * 0.03 }}
                                className={`
                  hover:bg-neutral-50 transition-colors
                  ${onRowClick ? 'cursor-pointer' : ''}
                `}
                                onClick={() => onRowClick?.(row)}
                            >
                                {columns.map((col) => (
                                    <td
                                        key={col.key}
                                        className="px-4 py-3 text-sm text-neutral-700"
                                    >
                                        {col.render ? col.render(row[col.key], row) : row[col.key]}
                                    </td>
                                ))}
                            </motion.tr>
                        ))
                    )}
                </tbody>
            </table>
        </div>
        </>
    );
};

Table.propTypes = {
    columns: PropTypes.arrayOf(
        PropTypes.shape({
            key: PropTypes.string.isRequired,
            label: PropTypes.node.isRequired,
            width: PropTypes.string,
            render: PropTypes.func,
        })
    ).isRequired,
    data: PropTypes.array.isRequired,
    onRowClick: PropTypes.func,
    className: PropTypes.string,
    stacked: PropTypes.bool,
};

export default Table;