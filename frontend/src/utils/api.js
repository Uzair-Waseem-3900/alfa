import axios from 'axios';
import { backendConfig } from '../config';

// Create axios instance
const apiClient = axios.create({
    baseURL: backendConfig.getAPIURL(),
    timeout: backendConfig.getTimeout(),
    headers: {
        'Content-Type': 'application/json',
        'Accept': 'application/json',
    },
});

const AUTH_PATHS = ['/auth/login/', '/auth/token/refresh/'];

// Request interceptor
apiClient.interceptors.request.use(
    (config) => {
        const token = localStorage.getItem('access_token');
        if (token) {
            config.headers.Authorization = `Bearer ${token}`;
        }
        return config;
    },
    (error) => Promise.reject(error)
);

// Refresh tokens are single-use (ROTATE_REFRESH_TOKENS + BLACKLIST_AFTER_ROTATION):
// spending one twice fails. So only ONE refresh may run at a time — across all
// open tabs (they share localStorage), not just within this one.
const withRefreshLock = (task) =>
    navigator.locks ? navigator.locks.request('auth-token-refresh', task) : task();

const endSession = () => {
    localStorage.removeItem('access_token');
    localStorage.removeItem('refresh_token');
    localStorage.removeItem('user');
    if (window.location.pathname !== '/login') window.location.assign('/login');
    return new Error('Your session has expired. Please log in again.');
};

const refreshAccessToken = async (staleAccess) => {
    // Another tab may have refreshed while we waited — use its token.
    const current = localStorage.getItem('access_token');
    if (current && current !== staleAccess) return current;

    const refreshToken = localStorage.getItem('refresh_token');
    if (!refreshToken) throw endSession();

    try {
        const { data } = await axios.post(
            `${backendConfig.getAPIURL()}/auth/token/refresh/`,
            { refresh: refreshToken },
            { timeout: backendConfig.getTimeout() },
        );
        localStorage.setItem('access_token', data.access);
        if (data.refresh) localStorage.setItem('refresh_token', data.refresh);
        return data.access;
    } catch (error) {
        // Only a 401 means the session is over. A timeout, 429 or 500 is
        // temporary: keep the tokens so the next request can try again.
        if (error.response?.status !== 401) throw error;
        // Without navigator.locks (e.g. plain http on a LAN) another tab may
        // have won the race and not saved its new tokens yet: give it a moment.
        if (!navigator.locks) await new Promise((resolve) => setTimeout(resolve, 1500));
        const latest = localStorage.getItem('access_token');
        if (latest && localStorage.getItem('refresh_token') !== refreshToken) return latest;
        throw endSession();
    }
};

// Concurrent 401s in this tab share one refresh.
let refreshPromise = null;

const getFreshAccessToken = (staleAccess) => {
    if (!refreshPromise) {
        refreshPromise = withRefreshLock(() => refreshAccessToken(staleAccess))
            .finally(() => {
                refreshPromise = null;
            });
    }
    return refreshPromise;
};

// fetch() with the same token refresh as the axios client, for file downloads.
export const authFetch = async (url, options = {}) => {
    const send = (token) => fetch(url, {
        ...options,
        headers: { ...options.headers, Authorization: `Bearer ${token}` },
    });
    const token = localStorage.getItem('access_token');
    const response = await send(token);
    if (response.status !== 401) return response;
    return send(await getFreshAccessToken(token));
};

// Response interceptor
apiClient.interceptors.response.use(
    (response) => response.data,
    async (error) => {
        const originalRequest = error.config;

        if (
            error.response?.status === 401
            && !originalRequest._retry
            && !AUTH_PATHS.includes(originalRequest.url)
        ) {
            originalRequest._retry = true;
            const sent = String(originalRequest.headers.Authorization || '').replace('Bearer ', '');
            const access = await getFreshAccessToken(sent);
            originalRequest.headers.Authorization = `Bearer ${access}`;
            // The refresh just replaced the refresh token; logout must
            // blacklist the new one, not the one already in its body.
            if (originalRequest.url === '/auth/logout/') {
                originalRequest.data = JSON.stringify({ refresh: localStorage.getItem('refresh_token') });
            }
            return apiClient(originalRequest);
        }
        return Promise.reject(error);
    }
);

// Base API methods
export const api = {
    get: (url, config = {}) => apiClient.get(url, config),
    post: (url, data = {}, config = {}) => apiClient.post(url, data, config),
    put: (url, data = {}, config = {}) => apiClient.put(url, data, config),
    patch: (url, data = {}, config = {}) => apiClient.patch(url, data, config),
    delete: (url, config = {}) => apiClient.delete(url, config),
};

// ==================== AUTH API ====================
export const authApi = {
    login: (email, password) => api.post('/auth/login/', { email, password }),
    logout: (refreshToken) => api.post('/auth/logout/', { refresh: refreshToken }),
    refreshToken: (refresh) => api.post('/auth/token/refresh/', { refresh }),
};

// ==================== USERS API ====================
export const usersApi = {
    getAll: (params = {}) => api.get('/users/', { params }),
    create: (userData) => api.post('/users/', userData),
    delete: (email) => api.delete(`/users/${email}/delete/`),
    getProfile: () => api.get('/users/me/'),
    updateProfile: (data) => api.patch('/users/me/', data), // PATCH for profile
    changeOwnPassword: (data) => api.patch('/users/me/change-password/', data),
    changeUserPassword: (data) => api.patch('/users/change-password/', data),
};

// ==================== PURCHASES API ====================

// Categories
export const categoriesApi = {
    getAll: () => api.get('/categories/'),
    create: (data) => api.post('/categories/', data),
    update: (id, data) => api.put(`/categories/${id}/`, data), // PUT is allowed for categories
    delete: (id) => api.delete(`/categories/${id}/`),
};

// Shelves
export const shelvesApi = {
    getAll: () => api.get('/shelves/'),
    create: (data) => api.post('/shelves/', data),
    update: (id, data) => api.put(`/shelves/${id}/`, data), // PUT is allowed for shelves
    delete: (id) => api.delete(`/shelves/${id}/`),
};

// Suppliers - Uses PATCH for updates (http_method_names = ["get", "patch", "delete"])
export const suppliersApi = {
    getAll: (params = {}) => api.get('/suppliers/', { params }),
    getOutstanding: (params = {}) => api.get('/suppliers/outstanding/', { params }),
    getById: (id) => api.get(`/suppliers/${id}/`),
    create: (data) => api.post('/suppliers/', data),
    update: (id, data) => api.patch(`/suppliers/${id}/`, data), // PATCH not PUT
    delete: (id) => api.delete(`/suppliers/${id}/`),
    getPayableSummary: (id) => api.get(`/suppliers/${id}/payable-summary/`),
    getOutstandingOrders: (id) => api.get(`/suppliers/${id}/outstanding-orders/`),
};

// Products
export const productsApi = {
    getAll: (params = {}) => api.get('/products/', { params }),
    getById: (id) => api.get(`/products/${id}/`),
    create: (data) => api.post('/products/', data),
    update: (id, data) => api.put(`/products/${id}/`, data), // PUT is allowed for products
    delete: (id) => api.delete(`/products/${id}/`),
};

// Purchase Orders
export const purchaseOrdersApi = {
    getAll: (params = {}) => api.get('/orders/', { params }),
    getDrafts: () => api.get('/orders/drafts/'),
    getConfirmed: () => api.get('/orders/confirmed/'),
    getOutstanding: () => api.get('/orders/outstanding/'),
    getById: (id) => api.get(`/orders/${id}/`),
    create: (data) => api.post('/orders/', data),
    update: (id, data) => api.put(`/orders/${id}/`, data), // PUT for draft updates
    delete: (id) => api.delete(`/orders/${id}/`),
    confirm: (id) => api.post(`/orders/${id}/confirm/`),
    getPaymentSummary: (id) => api.get(`/orders/${id}/payment-summary/`),
    print: (id, isDraft = false) => api.get(`/orders/${id}/print/?is_draft=${isDraft}`, { responseType: 'blob' }),
    savePDF: (id, data) => api.post(`/orders/${id}/pdf/save/`, data),
    getSavedPDFs: (id) => api.get(`/orders/${id}/pdf/`),
    deletePDF: (id) => api.delete(`/pdf/${id}/`),
};

// Payments
export const paymentsApi = {
    getAll: (params = {}) => api.get('/payments/', { params }),
    getByOrder: (orderId) => api.get(`/orders/${orderId}/payments/`),
    create: (orderId, data) => api.post(`/orders/${orderId}/payments/`, data),
    delete: (id) => api.delete(`/payments/${id}/`),
};

// Returns
export const returnsApi = {
    getAll: (params = {}) => api.get('/returns/', { params }),
    getByOrder: (orderId) => api.get(`/orders/${orderId}/returns/`),
    create: (orderId, data) => api.post(`/orders/${orderId}/returns/`, data),
    accept: (id) => api.post(`/returns/${id}/accept/`),
};

// Inventory
export const inventoryApi = {
    getAll: (params = {}) => api.get('/inventory/', { params }),
    getByProduct: (productId) => api.get(`/inventory/${productId}/`),
};

export default apiClient;