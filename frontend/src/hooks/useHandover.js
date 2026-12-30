import { handoverApi } from '../services/handoverApi';
import { usePaginatedList } from './usePaginatedList';

export const usePersonList = () =>
    usePaginatedList((params) => handoverApi.persons.getAll(params));

export const useInvoiceHandoverHistory = (invoiceId) =>
    usePaginatedList(
        (params) => handoverApi.invoices.getHistory(invoiceId, params),
        {}, 10, [invoiceId],
    );
