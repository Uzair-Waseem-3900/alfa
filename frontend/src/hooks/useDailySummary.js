import { useState, useEffect, useCallback, useRef } from 'react';
import { reportsApi } from '../services/reportsApi';
import { extractErrorMessage } from '../utils/errorMessage';

// Today's figures are live on the backend, so an open page re-fetches every
// 60s — but only while the tab is visible — and immediately when the tab
// regains focus. Closed days never poll: their figures can't change.
export const DAILY_SUMMARY_REFRESH_MS = 60000;
// Tab-focus refreshes are skipped if the data is fresher than this, so rapid
// tab switching can't fire a burst of 4 requests each time.
const FOCUS_REFRESH_MIN_AGE_MS = 15000;

// Summary headers for one day. Also owns a `refreshToken` counter that the
// paginated list sections watch, so one refresh (auto or manual) re-fetches
// headers and lists together and they never disagree on screen.
export const useDailySummary = (date, autoRefresh, salesManId = '', linkNameId = '') => {
    const [data, setData] = useState(null);
    const [error, setError] = useState(null);
    const [loading, setLoading] = useState(true);
    const [refreshToken, setRefreshToken] = useState(0);
    const [lastUpdated, setLastUpdated] = useState(null);
    // Guards against a slow response for a previous date overwriting a newer one.
    const requestId = useRef(0);
    const lastFetchAt = useRef(0);

    const load = useCallback(async (silent) => {
        const id = ++requestId.current;
        lastFetchAt.current = Date.now();
        if (!silent) setLoading(true);
        try {
            const response = await reportsApi.dailySummary.get({
                date,
                ...(salesManId ? { sales_man_id: salesManId } : {}),
                ...(linkNameId ? { sales_man_link_name_id: linkNameId } : {}),
            });
            if (id !== requestId.current) return;
            setData(response);
            setError(null);
            setLastUpdated(new Date());
        } catch (err) {
            if (id !== requestId.current) return;
            // A failed silent refresh keeps the last good figures on screen.
            setError(extractErrorMessage(err, 'Failed to load daily summary'));
        } finally {
            if (id === requestId.current) setLoading(false);
        }
    }, [date, salesManId, linkNameId]);

    // New date or filter: drop the old figures and load fresh.
    useEffect(() => {
        setData(null);
        load(false);
    }, [load]);

    const refresh = useCallback(() => {
        setRefreshToken((t) => t + 1);
        load(true);
    }, [load]);

    useEffect(() => {
        if (!autoRefresh) return undefined;
        const tick = () => {
            if (document.visibilityState === 'visible') refresh();
        };
        const onVisible = () => {
            if (document.visibilityState === 'visible'
                && Date.now() - lastFetchAt.current > FOCUS_REFRESH_MIN_AGE_MS) {
                refresh();
            }
        };
        const interval = setInterval(tick, DAILY_SUMMARY_REFRESH_MS);
        document.addEventListener('visibilitychange', onVisible);
        return () => {
            clearInterval(interval);
            document.removeEventListener('visibilitychange', onVisible);
        };
    }, [autoRefresh, refresh]);

    return {
        data, error, refreshToken, lastUpdated, refresh,
        initialLoading: loading && !data,
    };
};
