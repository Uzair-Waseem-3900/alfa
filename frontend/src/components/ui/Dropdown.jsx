import { useState, useRef, useEffect, useMemo, useId } from 'react';
import { motion, AnimatePresence } from 'framer-motion';
import PropTypes from 'prop-types';
import { ChevronDown, Check, Search, X } from 'lucide-react';

// Premium single-select dropdown: a rounded trigger, an animated floating
// panel, optional search (auto-on for long lists), a built-in "All"/clear row,
// and full keyboard + screen-reader support (combobox/listbox pattern).
// Controlled: `value` is the selected option's value, '' when nothing is
// selected; onChange(value, option) fires with '' when cleared.
const SEARCH_THRESHOLD = 7;

const Dropdown = ({
    label,
    value,
    onChange,
    options,
    placeholder = 'Select...',
    clearLabel,
    searchable,
    loading = false,
    disabled = false,
    icon: Icon,
    inlineLabel = false,
    className = '',
}) => {
    const [open, setOpen] = useState(false);
    const [query, setQuery] = useState('');
    const [active, setActive] = useState(0);
    const rootRef = useRef(null);
    const searchRef = useRef(null);
    const listRef = useRef(null);
    const uid = useId();
    const listId = `${uid}-list`;

    const showSearch = searchable ?? options.length > SEARCH_THRESHOLD;
    const selected = options.find((o) => String(o.value) === String(value));

    // Row 0 is the "All"/clear row when a clearLabel is given; the rest are the options.
    const rows = useMemo(() => {
        const q = query.trim().toLowerCase();
        const filtered = q ? options.filter((o) => o.label.toLowerCase().includes(q)) : options;
        return clearLabel && !q ? [{ value: '', label: clearLabel, isClear: true }, ...filtered] : filtered;
    }, [options, query, clearLabel]);

    const close = () => {
        setOpen(false);
        setQuery('');
    };

    const choose = (row) => {
        if (!row) return;
        onChange(row.value, row.isClear ? undefined : row);
        close();
    };

    useEffect(() => {
        if (!open) return undefined;
        const onDown = (e) => {
            if (rootRef.current && !rootRef.current.contains(e.target)) close();
        };
        document.addEventListener('mousedown', onDown);
        return () => document.removeEventListener('mousedown', onDown);
    }, [open]);

    // Start on the selected row when opening; focus the search box if there is one.
    useEffect(() => {
        if (!open) return;
        const idx = rows.findIndex((r) => String(r.value) === String(value));
        setActive(idx >= 0 ? idx : 0);
        if (showSearch) searchRef.current?.focus();
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [open]);

    // Keep the highlighted row scrolled into view.
    useEffect(() => {
        if (!open) return;
        listRef.current?.querySelector(`[data-index="${active}"]`)?.scrollIntoView({ block: 'nearest' });
    }, [active, open]);

    const onKeyDown = (e) => {
        if (disabled) return;
        if (!open) {
            if (['ArrowDown', 'ArrowUp', 'Enter', ' '].includes(e.key)) {
                e.preventDefault();
                setOpen(true);
            }
            return;
        }
        if (e.key === 'ArrowDown') {
            e.preventDefault();
            setActive((i) => Math.min(i + 1, rows.length - 1));
        } else if (e.key === 'ArrowUp') {
            e.preventDefault();
            setActive((i) => Math.max(i - 1, 0));
        } else if (e.key === 'Home') {
            e.preventDefault();
            setActive(0);
        } else if (e.key === 'End') {
            e.preventDefault();
            setActive(rows.length - 1);
        } else if (e.key === 'Enter') {
            e.preventDefault();
            choose(rows[active]);
        } else if (e.key === 'Escape' || e.key === 'Tab') {
            close();
        }
    };

    return (
        <div className={`relative ${className}`} ref={rootRef} onKeyDown={onKeyDown}>
            {label && !inlineLabel && (
                <span className="block text-xs font-medium uppercase tracking-wide text-neutral-500 mb-1">
                    {label}
                </span>
            )}

            <button
                type="button"
                role="combobox"
                aria-haspopup="listbox"
                aria-expanded={open}
                aria-controls={listId}
                aria-label={label || placeholder}
                disabled={disabled}
                onClick={() => setOpen((o) => !o)}
                className={`
                    group flex h-10 w-full min-w-0 items-center gap-2 rounded-xl border bg-white px-3 text-left text-sm
                    shadow-sm transition-all duration-200 outline-none
                    focus-visible:ring-2 focus-visible:ring-primary-500/30
                    ${open ? 'border-primary-500 ring-2 ring-primary-500/15' : 'border-neutral-200 hover:border-neutral-300 hover:shadow'}
                    ${selected ? 'text-neutral-900' : 'text-neutral-500'}
                    ${disabled ? 'cursor-not-allowed opacity-60' : 'cursor-pointer'}
                `}
            >
                {Icon && <Icon className="h-4 w-4 flex-shrink-0 text-neutral-400" />}
                {inlineLabel && label && (
                    <span className="flex-shrink-0 text-xs font-medium uppercase tracking-wide text-neutral-400">{label}</span>
                )}
                <span className={`flex-1 truncate ${inlineLabel && selected ? 'font-medium' : ''}`}>
                    {loading ? 'Loading...' : (selected?.label || placeholder)}
                </span>
                {selected && clearLabel && !disabled && (
                    <span
                        role="button"
                        tabIndex={-1}
                        aria-label={`Clear ${label || 'selection'}`}
                        onClick={(e) => {
                            e.stopPropagation();
                            onChange('', undefined);
                        }}
                        className="rounded-full p-0.5 text-neutral-400 hover:bg-neutral-100 hover:text-neutral-600"
                    >
                        <X className="h-3.5 w-3.5" />
                    </span>
                )}
                <ChevronDown
                    className={`h-4 w-4 flex-shrink-0 text-neutral-400 transition-transform duration-200 ${open ? 'rotate-180 text-primary-600' : ''}`}
                />
            </button>

            <AnimatePresence>
                {open && (
                    <motion.div
                        initial={{ opacity: 0, y: -6, scale: 0.98 }}
                        animate={{ opacity: 1, y: 0, scale: 1 }}
                        exit={{ opacity: 0, y: -6, scale: 0.98 }}
                        transition={{ duration: 0.14 }}
                        className="absolute left-0 z-30 mt-2 w-max min-w-full max-w-[min(22rem,90vw)] origin-top overflow-hidden rounded-xl border border-neutral-200 bg-white shadow-xl"
                    >
                        {showSearch && (
                            <div className="flex items-center gap-2 border-b border-neutral-100 px-3 py-2">
                                <Search className="h-4 w-4 text-neutral-400" />
                                <input
                                    ref={searchRef}
                                    value={query}
                                    onChange={(e) => {
                                        setQuery(e.target.value);
                                        setActive(0);
                                    }}
                                    placeholder="Search..."
                                    aria-label={`Search ${label || 'options'}`}
                                    className="w-full bg-transparent text-sm outline-none placeholder:text-neutral-400"
                                />
                            </div>
                        )}
                        <ul id={listId} ref={listRef} role="listbox" aria-label={label} className="max-h-64 overflow-y-auto py-1">
                            {rows.length === 0 ? (
                                <li className="px-4 py-3 text-sm text-neutral-400">No results found</li>
                            ) : rows.map((row, i) => {
                                const isSelected = String(row.value) === String(value);
                                return (
                                    <li
                                        key={row.isClear ? '__clear' : row.value}
                                        id={`${uid}-opt-${i}`}
                                        data-index={i}
                                        role="option"
                                        aria-selected={isSelected}
                                        onMouseEnter={() => setActive(i)}
                                        onMouseDown={(e) => e.preventDefault()}
                                        onClick={() => choose(row)}
                                        className={`
                                            flex cursor-pointer items-center justify-between gap-3 px-4 py-2.5 text-sm transition-colors
                                            ${i === active ? 'bg-primary-50' : ''}
                                            ${isSelected ? 'font-medium text-primary-700' : row.isClear ? 'text-neutral-500' : 'text-neutral-700'}
                                        `}
                                    >
                                        <span className="truncate">{row.label}</span>
                                        {isSelected && <Check className="h-4 w-4 flex-shrink-0 text-primary-600" />}
                                    </li>
                                );
                            })}
                        </ul>
                    </motion.div>
                )}
            </AnimatePresence>
        </div>
    );
};

Dropdown.propTypes = {
    label: PropTypes.string,
    value: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
    onChange: PropTypes.func.isRequired,
    options: PropTypes.arrayOf(
        PropTypes.shape({
            value: PropTypes.oneOfType([PropTypes.string, PropTypes.number]).isRequired,
            label: PropTypes.string.isRequired,
        }),
    ),
    placeholder: PropTypes.string,
    clearLabel: PropTypes.string,
    searchable: PropTypes.bool,
    loading: PropTypes.bool,
    disabled: PropTypes.bool,
    icon: PropTypes.elementType,
    inlineLabel: PropTypes.bool,
    className: PropTypes.string,
};

Dropdown.defaultProps = {
    value: '',
    options: [],
};

export default Dropdown;
