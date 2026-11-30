import { NavLink } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { moduleMenuItems, moduleRoles } from '../module_registry';
import { isMenuItemVisible } from '../common/tools/moduleRoles';
import { AppMenu, groupItems } from '../common/components/AppMenu';

/**
 * The installed applications' own navigation.
 *
 * `module_registry.js` is rebuilt by the installer and exports
 * `moduleMenuItems` (label, path, icon, module, min_list_role, and — since
 * SCOPE_application_menu.md — an optional `group: {label, icon}`) alongside
 * `moduleRoles`. This filters them by the viewer's role and hands them to
 * `common/components/AppMenu`, **the same component the Migratis sandbox draws
 * its menu rail with**, so the preview and the shipped menu cannot disagree
 * about order, grouping or icons. A group whose every entry the viewer may not
 * list disappears with them.
 *
 * It lives outside `common/` on purpose: `common/` is mirrored verbatim from
 * the migratis repo, which has no installed modules and no
 * `module_registry.js` to read, so the shared shell cannot be the thing that
 * imports one.
 *
 * The label is the one the manifest carries. `t(label, label)` is the
 * generated list components' own idiom: translated when the app's namespace
 * seeds that key, the plain name when it does not — never a raw i18n slug.
 */
export const InstalledMenu = ({ onMobileClose }) => {
  const namespaces = [...new Set(moduleMenuItems.map((item) => item.module))];
  const { t } = useTranslation(namespaces.length ? namespaces : 'layout');

  const visible = moduleMenuItems
    .filter((item) => isMenuItemVisible(item, moduleRoles))
    .map((item) => ({ ...item, key: item.path }));
  if (!visible.length) return null;

  // Group labels are the owner's words too; translate them in the namespace of
  // the module that declared them.
  const translate = (module) => (label) => t(`${module}:${label}`, label);
  const tree = groupItems(visible).map((entry) => ({
    ...entry,
    label: translate(entry.module)(entry.label),
    children: entry.children?.map((c) => ({ ...c, label: translate(c.module)(c.label) })),
  }));

  return (
    <AppMenu
      items={tree}
      renderLink={(item, className, content) => (
        <NavLink
          to={item.path}
          className={({ isActive }) => `${className}${isActive ? ' active' : ''}`}
          onClick={onMobileClose}
        >
          {content}
        </NavLink>
      )}
    />
  );
};

export default InstalledMenu;
