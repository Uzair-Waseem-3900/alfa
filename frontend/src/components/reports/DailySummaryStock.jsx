import { useState } from 'react';
import PropTypes from 'prop-types';
import { Boxes, ChevronDown, ChevronUp } from 'lucide-react';
import { reportsApi } from '../../services/reportsApi';
import Card from '../ui/Card';
import Button from '../ui/Button';
import SummaryTile from './SummaryTile';
import DailySummarySection from './DailySummarySection';
import { rs, toNumber, units } from './dailySummaryFormat';

const stockColumns = [
    {
        key: 'product_name',
        label: 'Product',
        render: (v, row) => (
            <div>
                <p className="font-medium text-neutral-900">{v}</p>
                <p className="text-xs text-neutral-500">{row.product_code}</p>
            </div>
        ),
    },
    { key: 'units_out', label: 'Out', render: (v) => units(v) },
    { key: 'value_out', label: 'Value Out', render: (v) => rs(v) },
    {
        key: 'returned_today_units',
        label: "Returned (today's invoices)",
        render: (v, row) => (v ? `${units(v)} · ${rs(row.returned_today_value)}` : '—'),
    },
    {
        key: 'returned_prev_units',
        label: 'Returned (previous invoices)',
        render: (v, row) => (v ? `${units(v)} · ${rs(row.returned_prev_value)}` : '—'),
    },
    { key: 'net_units_out', label: 'Net Out', render: (v) => <span className="font-semibold">{units(v)}</span> },
];

// One horizontal bar per product. The bar's length is units out relative to the
// day's biggest product; the lighter inner segment is the part of it that came
// back as returns of today's invoices.
const ProductBar = ({ product, max }) => {
    const out = toNumber(product.units_out);
    const back = toNumber(product.returned_today_units);
    const prev = toNumber(product.returned_prev_units);
    const width = max > 0 ? (out / max) * 100 : 0;
    const backShare = out > 0 ? Math.min((back / out) * 100, 100) : 0;
    return (
        <li>
            <div className="flex flex-col gap-0.5 sm:flex-row sm:justify-between sm:gap-3 text-sm">
                <span className="text-neutral-700 sm:truncate">
                    {product.product_name}
                    <span className="text-neutral-400"> · {product.product_code}</span>
                </span>
                <span className="font-semibold tabular-nums text-neutral-900 sm:whitespace-nowrap">
                    {units(out)}
                    {back > 0 && <span className="font-normal text-neutral-500"> (returned {units(back)})</span>}
                    {prev > 0 && <span className="font-normal text-neutral-500"> (+{units(prev)} from earlier bills)</span>}
                </span>
            </div>
            <div className="mt-1 h-2 rounded-full bg-neutral-100 overflow-hidden">
                <div
                    className="h-full rounded-full bg-gradient-to-r from-primary-700 to-accent-600 overflow-hidden"
                    style={{ width: `${width}%` }}
                >
                    {backShare > 0 && (
                        <div className="h-full bg-white/60" style={{ width: `${backShare}%` }} />
                    )}
                </div>
            </div>
        </li>
    );
};

ProductBar.propTypes = {
    product: PropTypes.object.isRequired,
    max: PropTypes.number.isRequired,
};

// Stock block of the Daily Summary page: headline tiles, the top products as
// bars (from the summary response — no extra request), and a paginated
// all-products table that only loads when opened.
const DailySummaryStock = ({ data, date, filters, refreshToken }) => {
    const [showAll, setShowAll] = useState(false);
    const top = data.top_products || [];
    const max = top.reduce((m, p) => Math.max(m, toNumber(p.units_out)), 0);
    const moved = toNumber(data.stock_units_out) > 0
        || toNumber(data.stock_returned_today_units) > 0
        || toNumber(data.stock_returned_prev_units) > 0;

    return (
        <section aria-label="Stock" className="space-y-3">
            <h2 className="text-sm font-semibold uppercase tracking-wide text-neutral-500">Stock</h2>

            {!moved ? (
                <Card hover={false} className="p-4">
                    <p className="text-sm text-neutral-500">No stock moved on this day.</p>
                </Card>
            ) : (
                <>
                    <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3 sm:gap-4">
                        <SummaryTile
                            label="Units Out" value={units(data.stock_units_out)}
                            hint={`Across ${units(data.stock_products_count)} product${data.stock_products_count === 1 ? '' : 's'} (confirmed invoices)`}
                        />
                        <SummaryTile
                            label="Value Of Units Out" value={rs(data.stock_value_out)}
                            hint="Before tax, after invoice discount"
                        />
                        <SummaryTile
                            label="Net Stock Out Today" emphasis tone="primary"
                            value={units(data.stock_net_units_out_today)}
                            hint="Units out minus returns of today's invoices"
                        />
                        <SummaryTile
                            label="Returned From Today's Invoices" tone="error"
                            value={units(data.stock_returned_today_units)}
                            hint={rs(data.stock_returned_today_value)}
                        />
                        <SummaryTile
                            label="Returned From Previous Invoices" tone="error"
                            value={units(data.stock_returned_prev_units)}
                            hint={rs(data.stock_returned_prev_value)}
                        />
                    </div>

                    {top.length > 0 && (
                        <Card hover={false} className="p-4">
                            <p className="text-sm font-medium text-neutral-700 mb-3">
                                Top products by units out
                            </p>
                            <ul className="space-y-3">
                                {top.map((p) => <ProductBar key={p.product_id} product={p} max={max} />)}
                            </ul>
                            <div className="mt-4">
                                <Button
                                    variant="secondary" className="w-full sm:w-auto" icon={showAll ? ChevronUp : ChevronDown}
                                    onClick={() => setShowAll((v) => !v)}
                                >
                                    {showAll ? 'Hide all products' : 'Show all products'}
                                </Button>
                            </div>
                        </Card>
                    )}

                    {showAll && (
                        <DailySummarySection
                            key={`stock-${date}-${JSON.stringify(filters)}`} date={date} filters={filters} title="All Products" icon={Boxes}
                            fetchFn={reportsApi.dailySummary.stock} columns={stockColumns}
                            emptyText="No stock moved on this day" refreshToken={refreshToken}
                        />
                    )}
                </>
            )}
        </section>
    );
};

DailySummaryStock.defaultProps = { filters: {} };

DailySummaryStock.propTypes = {
    data: PropTypes.object.isRequired,
    date: PropTypes.string.isRequired,
    filters: PropTypes.object,
    refreshToken: PropTypes.number.isRequired,
};

export default DailySummaryStock;
