import PropTypes from 'prop-types';
import { Link, NavLink } from 'react-router-dom';
import { Menu } from 'lucide-react';
import Button from '../ui/Button';
import { headerLinks } from '../../config/navigation';

const ROLE_LABELS = { superuser: 'Superuser', admin: 'Admin' };

const Header = ({ user, onToggleSidebar, onLogout }) => {
    return (
        <header className="sticky top-0 z-30 bg-white/80 backdrop-blur-lg border-b border-neutral-200">
            <div className="flex items-center justify-between h-16 px-4 sm:px-6">
                <button
                    type="button"
                    onClick={onToggleSidebar}
                    aria-label="Toggle navigation"
                    className="p-3 -m-1 rounded-lg hover:bg-neutral-100 active:bg-neutral-200 transition-colors cursor-pointer"
                >
                    <Menu className="w-5 h-5 text-neutral-600" />
                </button>

                <nav aria-label="Quick links" className="flex-1 flex items-center gap-1 px-2 sm:px-4 min-w-0">
                    {headerLinks.map(({ name, path, icon: Icon }) => (
                        <NavLink
                            key={path}
                            to={path}
                            title={name}
                            aria-label={name}
                            className={({ isActive }) =>
                                `inline-flex items-center gap-2 px-3 py-2 min-h-[40px] rounded-lg text-sm font-medium whitespace-nowrap transition-colors ${
                                    isActive
                                        ? 'bg-primary-50 text-primary-700'
                                        : 'text-neutral-600 hover:bg-neutral-100 active:bg-neutral-200'
                                }`
                            }
                        >
                            <Icon className="w-5 h-5 flex-shrink-0" />
                            <span className="hidden min-[360px]:inline">{name}</span>
                        </NavLink>
                    ))}
                </nav>

                <div className="flex items-center gap-2 sm:gap-4">
                    <Link
                        to="/profile"
                        title="View profile"
                        className="flex items-center gap-2 px-2 py-1.5 rounded-lg hover:bg-neutral-100 active:bg-neutral-200 transition-colors"
                    >
                        <div className="w-8 h-8 rounded-full bg-gradient-to-br from-primary-600 to-accent-600 flex items-center justify-center text-white text-xs font-semibold flex-shrink-0">
                            {user?.first_name?.[0]}{user?.last_name?.[0]}
                        </div>
                        <span className="hidden sm:flex flex-col items-start leading-tight">
                            <span className="text-sm font-medium text-neutral-900">
                                {user?.first_name} {user?.last_name}
                            </span>
                            <span className="text-xs text-neutral-500">
                                {ROLE_LABELS[user?.role] || 'User'}
                            </span>
                        </span>
                    </Link>
                    <Button size="sm" variant="secondary" onClick={onLogout}>
                        Logout
                    </Button>
                </div>
            </div>
        </header>
    );
};

Header.propTypes = {
    user: PropTypes.object,
    onToggleSidebar: PropTypes.func.isRequired,
    onLogout: PropTypes.func.isRequired,
};

export default Header;
