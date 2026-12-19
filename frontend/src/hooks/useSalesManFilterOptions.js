import { useState, useEffect, useCallback } from 'react';
import { salesManApi } from '../services/salesManApi';

// Dropdown data + cascade for the Sales Man / Sales Man Link Name filter pair
// (shared by SalesManReportFilterBar and InvoiceFilterBar). Selecting a sales
// man narrows the link names to his own; no selection lists every link name.
// The sales-man list endpoint is admin-only — callers for non-admins pass
// showSalesMan=false so it is never requested.
export const useSalesManFilterOptions = (showSalesMan, salesManId, enabled = true) => {
    const [salesMen, setSalesMen] = useState([]);
    const [linkNames, setLinkNames] = useState([]);
    const [linkNamesLoading, setLinkNamesLoading] = useState(false);

    useEffect(() => {
        if (!enabled || !showSalesMan) return;
        // Bounded dataset (number of sales men employed) — one page is enough.
        salesManApi.salesMen.getAll({ page_size: 500 }).then((data) => {
            setSalesMen(Array.isArray(data) ? data : data?.results || []);
        }).catch(() => setSalesMen([]));
    }, [enabled, showSalesMan]);

    const fetchLinkNames = useCallback(async (forSalesManId) => {
        setLinkNamesLoading(true);
        try {
            const data = forSalesManId
                ? await salesManApi.linkNames.getAll(forSalesManId)
                : await salesManApi.linkNames.getAllOptions();
            setLinkNames(Array.isArray(data) ? data : data?.results || []);
        } catch {
            setLinkNames([]);
        } finally {
            setLinkNamesLoading(false);
        }
    }, []);

    useEffect(() => {
        if (!enabled) return;
        fetchLinkNames(salesManId || null);
    }, [enabled, salesManId, fetchLinkNames]);

    return { salesMen, linkNames, linkNamesLoading };
};
