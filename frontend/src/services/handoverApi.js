import { api } from '../utils/api';

export const handoverApi = {
    persons: {
        getAll: (params = {}) => {
            const query = new URLSearchParams(params).toString();
            return api.get(`/handover/persons/${query ? `?${query}` : ''}`);
        },
        getById: (id) => api.get(`/handover/persons/${id}/`),
        create: (data) => api.post('/handover/persons/', data),
        update: (id, data) => api.patch(`/handover/persons/${id}/`, data),
        delete: (id) => api.delete(`/handover/persons/${id}/`),
    },
    invoices: {
        handOver: (personId, invoiceIds) =>
            api.post('/handover/hand-over/', { person_id: personId, invoice_ids: invoiceIds }),
        getHistory: (invoiceId, params = {}) => {
            const query = new URLSearchParams(params).toString();
            return api.get(`/handover/invoices/${invoiceId}/history/${query ? `?${query}` : ''}`);
        },
    },
};
