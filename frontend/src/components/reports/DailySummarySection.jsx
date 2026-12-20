import { useEffect, useRef } from 'react';
import PropTypes from 'prop-types';
import { usePaginatedList } from '../../hooks/usePaginatedList';
import Card from '../ui/Card';
import Table from '../ui/Table';
import Badge from '../ui/Badge';
import Pagination from '../ui/Pagination';
import InlineAlert from '../ui/InlineAlert';

// One paginated list under the Daily Summary headers. `filters` ({sales_man_id,
// sales_man_link_name_id}) is sent with every request. The parent keys this
// component by date and filters, so changing the date remounts it back on page 1.
// `refreshToken` bumps whenever the summary refreshes (auto or manual) so the
// list re-fetches in step with the headers.
const DailySummarySection = ({ title, icon: Icon, date, filters, fetchFn, columns, emptyText, refreshToken, onRowClick }) => {
    const {
        data, meta, setPage, error, refetch, initialLoading,
    } = usePaginatedList((params) => fetchFn({ ...params, ...filters, date }), {}, 25, [date, JSON.stringify(filters)]);

    const firstRender = useRef(true);
    useEffect(() => {
        if (firstRender.current) {
            firstRender.current = false;
            return;
        }
        refetch();
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [refreshToken]);

    return (
        <Card hover={false} className="p-0 overflow-hidden">
            <div className="flex items-center justify-between gap-3 px-4 sm:px-5 py-4 border-b border-neutral-100">
                <div className="flex items-center gap-3 min-w-0">
                    <div className="w-9 h-9 rounded-lg bg-primary-50 flex items-center justify-center flex-shrink-0">
                        <Icon className="w-5 h-5 text-primary-700" />
                    </div>
                    <h2 className="text-base sm:text-lg font-semibold text-neutral-900 truncate">{title}</h2>
                </div>
                <Badge>{meta.count}</Badge>
            </div>

            {error && (
                <div className="p-4">
                    <InlineAlert variant="error" message={error} onRetry={refetch} />
                </div>
            )}

            {initialLoading ? (
                <div className="p-5 space-y-3" aria-busy="true" aria-label={`Loading ${title}`}>
                    {[0, 1, 2].map((i) => (
                        <div key={i} className="h-9 rounded-lg bg-neutral-100 animate-pulse" />
                    ))}
                </div>
            ) : !error && data.length === 0 ? (
                <p className="px-5 py-8 text-center text-sm text-neutral-500">{emptyText}</p>
            ) : (
                <>
                    {/* Phones: one stacked card per row (a wide table is unusable there) */}
                    <ul className="md:hidden divide-y divide-neutral-100">
                        {data.map((row, index) => {
                            const [first, ...rest] = columns;
                            return (
                                <li key={row.id || index}>
                                    <div
                                        className={`px-4 py-3 space-y-2 ${onRowClick ? 'cursor-pointer active:bg-neutral-50' : ''}`}
                                        onClick={() => onRowClick?.(row)}
                                        {...(onRowClick ? {
                                            role: 'button',
                                            tabIndex: 0,
                                            onKeyDown: (e) => { if (e.key === 'Enter') onRowClick(row); },
                                        } : {})}
                                    >
                                        <div className="text-sm font-semibold text-neutral-900 break-words">
                                            {first.render ? first.render(row[first.key], row) : row[first.key]}
                                        </div>
                                        <dl className="grid grid-cols-2 gap-x-3 gap-y-2">
                                            {rest.map((col) => (
                                                <div key={col.key} className="min-w-0">
                                                    <dt className="text-[11px] font-medium uppercase tracking-wide text-neutral-400">{col.label}</dt>
                                                    <dd className="text-sm text-neutral-700 break-words">
                                                        {col.render ? col.render(row[col.key], row) : row[col.key]}
                                                    </dd>
                                                </div>
                                            ))}
                                        </dl>
                                    </div>
                                </li>
                            );
                        })}
                    </ul>
                    <div className="hidden md:block">
                        <Table columns={columns} data={data} onRowClick={onRowClick} />
                    </div>
                    {meta.totalPages > 1 && (
                        <div className="p-4 border-t border-neutral-100">
                            <Pagination
                                currentPage={meta.currentPage}
                                totalPages={meta.totalPages}
                                onPageChange={setPage}
                            />
                        </div>
                    )}
                </>
            )}
        </Card>
    );
};

DailySummarySection.defaultProps = { filters: {} };

DailySummarySection.propTypes = {
    title: PropTypes.string.isRequired,
    icon: PropTypes.elementType.isRequired,
    date: PropTypes.string.isRequired,
    filters: PropTypes.object,
    fetchFn: PropTypes.func.isRequired,
    columns: PropTypes.array.isRequired,
    emptyText: PropTypes.string.isRequired,
    refreshToken: PropTypes.number.isRequired,
    onRowClick: PropTypes.func,
};

export default DailySummarySection;
