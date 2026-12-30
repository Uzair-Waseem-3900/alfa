import { useState, useEffect } from 'react';
import { motion } from 'framer-motion';
import PropTypes from 'prop-types';
import { X } from 'lucide-react';

const SearchBar = ({ onSearch, placeholder = 'Search...', className = '', value: externalValue, onClear }) => {
    const [value, setValue] = useState(externalValue ?? '');

    // Optional controlled mode: when a parent passes `value` (e.g. to reset
    // the field on a "Clear Filters" action), sync it in. Parents that never
    // pass `value` keep the original fully-uncontrolled behavior.
    useEffect(() => {
        if (externalValue !== undefined) {
            setValue(externalValue);
        }
    }, [externalValue]);

    const handleSubmit = (e) => {
        e.preventDefault();
        onSearch(value);
    };

    return (
        <form onSubmit={handleSubmit} className={`relative ${className}`}>
            <input
                type="text"
                value={value}
                onChange={(e) => setValue(e.target.value)}
                placeholder={placeholder}
                className={`${onClear ? 'pr-12' : ''} w-full px-4 py-2.5 pl-11 bg-white border border-neutral-200 rounded-xl focus:ring-2 focus:ring-primary-500/20 focus:border-primary-500 outline-none transition-all`}
            />
            <svg
                className="absolute left-3 top-1/2 -translate-y-1/2 text-neutral-400 w-5 h-5"
                fill="none"
                stroke="currentColor"
                viewBox="0 0 24 24"
            >
                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M21 21l-6-6m2-5a7 7 0 11-14 0 7 7 0 0114 0z" />
            </svg>
            {onClear && value && (
                <button
                    type="button"
                    onClick={() => { setValue(''); onClear(); }}
                    className="absolute right-1 top-1/2 -translate-y-1/2 w-10 h-10 flex items-center justify-center rounded-lg text-neutral-400 hover:text-neutral-700 hover:bg-neutral-100 transition-colors"
                    aria-label="Clear search"
                >
                    <X className="w-4 h-4" />
                </button>
            )}
        </form>
    );
};

SearchBar.propTypes = {
    onSearch: PropTypes.func.isRequired,
    placeholder: PropTypes.string,
    className: PropTypes.string,
    value: PropTypes.string,
    onClear: PropTypes.func,
};

export default SearchBar;