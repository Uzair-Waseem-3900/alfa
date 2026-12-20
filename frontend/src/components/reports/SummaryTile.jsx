import PropTypes from 'prop-types';

const TONES = {
    neutral: 'text-neutral-900',
    success: 'text-success-600',
    warning: 'text-warning-600',
    error: 'text-error-600',
    primary: 'text-primary-700',
};

// One headline figure. `hint` is a small secondary line (e.g. a count).
const SummaryTile = ({ label, value, hint, tone = 'neutral', emphasis = false }) => (
    <div
        className={`rounded-xl border p-3 sm:p-4 ${
            emphasis ? 'bg-primary-50/60 border-primary-200' : 'bg-white border-neutral-200'
        }`}
    >
        <p className="text-xs font-medium uppercase tracking-wide text-neutral-500">{label}</p>
        <p className={`mt-1 font-bold tabular-nums break-words ${emphasis ? 'text-2xl sm:text-3xl' : 'text-xl sm:text-2xl'} ${TONES[tone] || TONES.neutral}`}>
            {value}
        </p>
        {hint && <p className="mt-1 text-xs text-neutral-500">{hint}</p>}
    </div>
);

SummaryTile.propTypes = {
    label: PropTypes.string.isRequired,
    value: PropTypes.node.isRequired,
    hint: PropTypes.node,
    tone: PropTypes.oneOf(Object.keys(TONES)),
    emphasis: PropTypes.bool,
};

export default SummaryTile;
