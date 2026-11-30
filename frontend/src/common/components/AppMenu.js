import { useState } from 'react';
import {
  IoGridOutline, IoDocumentTextOutline, IoCartOutline, IoBasketOutline,
  IoPricetagOutline, IoRestaurantOutline, IoBookOutline, IoCalendarOutline,
  IoPersonOutline, IoPeopleOutline, IoStarOutline, IoChatbubbleOutline,
  IoImageOutline, IoCubeOutline, IoCardOutline, IoCashOutline,
  IoLocationOutline, IoHomeOutline, IoClipboardOutline, IoFolderOutline,
  IoTimeOutline, IoSettingsOutline, IoMailOutline, IoMusicalNotesOutline,
  IoCarOutline, IoMedkitOutline, IoSchoolOutline, IoChevronDown,
  IoChevronForward,
} from 'react-icons/io5';

/**
 * An application's menu — drawn identically by the sandbox and by every
 * generated application (SCOPE_application_menu.md §3, D4).
 *
 * `common/` is mirrored into base, so base's `modules/InstalledMenu.js` and the
 * sandbox rail render literally this file: the preview and the shipped menu
 * cannot disagree about order, grouping, icons or labels. Neither host decides
 * any of those — the backend's `menu.resolve_menu_data` does, once.
 *
 * Purely presentational. The host supplies:
 *   - `items`: the resolved tree — leaves `{key, label, icon}` and groups
 *     `{kind: 'group', key, label, icon, children}` (one level, D1). A flat
 *     list whose leaves carry `group: {label, icon}` is turned into that tree
 *     by `groupItems`, which is the shape `module_registry.js` holds.
 *   - `activeKey` + `onSelect(item)` (the sandbox), or `renderLink(item,
 *     className, content)` (a router host: base wraps each leaf in a NavLink).
 *   - `t(label)`: the label's translation; the label itself when absent.
 *   - optionally `badge` / `badgeTitle` on a leaf (the sandbox marks a
 *     preview-only entity this way, as its tab used to).
 */

// One react-icon per `generator/icons.py` MENU_ICONS name. An unknown name
// falls back to the grid rather than drawing an empty box. Base used to map
// seven of the twenty-seven names, so twenty icons the generator offered drew
// as a grid in every generated application.
export const MENU_ICON_COMPONENTS = {
  grid: IoGridOutline,
  document: IoDocumentTextOutline,
  cart: IoCartOutline,
  basket: IoBasketOutline,
  pricetag: IoPricetagOutline,
  restaurant: IoRestaurantOutline,
  book: IoBookOutline,
  calendar: IoCalendarOutline,
  person: IoPersonOutline,
  people: IoPeopleOutline,
  star: IoStarOutline,
  chatbubble: IoChatbubbleOutline,
  image: IoImageOutline,
  cube: IoCubeOutline,
  card: IoCardOutline,
  cash: IoCashOutline,
  location: IoLocationOutline,
  home: IoHomeOutline,
  clipboard: IoClipboardOutline,
  folder: IoFolderOutline,
  time: IoTimeOutline,
  settings: IoSettingsOutline,
  mail: IoMailOutline,
  'musical-notes': IoMusicalNotesOutline,
  car: IoCarOutline,
  medkit: IoMedkitOutline,
  school: IoSchoolOutline,
};

export const MenuIcon = ({ name }) => {
  const Icon = MENU_ICON_COMPONENTS[name] || IoGridOutline;
  return <Icon aria-hidden="true" />;
};

/**
 * A flat list (leaves carrying an optional `group: {label, icon}`) → the tree.
 * CONSECUTIVE entries sharing a group label form one group; the menu order is
 * the order of the list, so a group is never pulled together from scattered
 * entries.
 */
export const groupItems = (flat) => {
  const tree = [];
  (flat || []).forEach((item, index) => {
    const group = item.group;
    if (!group || !group.label) {
      tree.push(item);
      return;
    }
    const last = tree[tree.length - 1];
    if (last && last.kind === 'group' && last.label === group.label && last.module === item.module) {
      last.children.push(item);
    } else {
      tree.push({
        kind: 'group',
        key: `group:${item.module || ''}:${group.label}:${index}`,
        label: group.label,
        icon: group.icon,
        module: item.module,
        children: [item],
      });
    }
  });
  return tree;
};

const identity = (s) => s;

export const AppMenu = ({ items, activeKey, onSelect, renderLink, t = identity, className = '' }) => {
  const tree = items || [];
  // A group is open unless the reader closed it — and the group holding the
  // active entry is always open, or the reader loses their place.
  const [closed, setClosed] = useState({});

  const leaf = (item, nested) => {
    const active = activeKey !== undefined && item.key === activeKey;
    const cls = `sidebar-item app-menu-item${nested ? ' app-menu-nested' : ''}${active ? ' active' : ''}`;
    const content = (
      <>
        <MenuIcon name={item.icon} />
        <span className="sidebar-label">{t(item.label)}</span>
        {item.badge && (
          <span className="badge bg-warning text-dark app-menu-badge" title={item.badgeTitle || undefined}>
            {item.badge}
          </span>
        )}
      </>
    );
    if (renderLink) {
      return <li key={item.key}>{renderLink(item, cls, content)}</li>;
    }
    return (
      <li key={item.key}>
        <button
          type="button"
          className={cls}
          aria-current={active ? 'page' : undefined}
          onClick={() => onSelect && onSelect(item)}
        >
          {content}
        </button>
      </li>
    );
  };

  return (
    <nav className={`app-menu ${className}`.trim()}>
      <ul className="app-menu-list">
        {tree.map((entry) => {
          if (entry.kind !== 'group') return leaf(entry, false);
          const holdsActive = entry.children.some((c) => c.key === activeKey);
          const open = holdsActive || !closed[entry.key];
          return (
            <li key={entry.key} className="app-menu-group">
              <button
                type="button"
                className="sidebar-item app-menu-group-header"
                aria-expanded={open}
                onClick={() => setClosed((prev) => ({ ...prev, [entry.key]: open }))}
              >
                <MenuIcon name={entry.icon} />
                <span className="sidebar-label">{t(entry.label)}</span>
                <span className="app-menu-chevron" aria-hidden="true">
                  {open ? <IoChevronDown /> : <IoChevronForward />}
                </span>
              </button>
              {open && (
                <ul className="app-menu-list">
                  {entry.children.map((child) => leaf(child, true))}
                </ul>
              )}
            </li>
          );
        })}
      </ul>
    </nav>
  );
};

export default AppMenu;
