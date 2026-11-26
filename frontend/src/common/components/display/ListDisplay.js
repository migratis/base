import {
  IoSettingsOutline as EditIcon,
  IoTrashOutline as TrashIcon,
} from 'react-icons/io5';
import InteractionRowActions from '../InteractionRowActions';
import GeoValue from '../../fields/GeoValue';
import { isGeoField } from '../../fields/geoSummary';
import { formatCellValue } from '../../tools/export/values';
import { appLocale } from '../../tools/appLocale';
import { recordSelection } from './recordSelection';

const ListDisplay = ({
  entity,
  records,
  relOptions = {},
  config = {},
  onEdit,
  onSelectRecord,
  selectedRecordId = null,
  onDelete,
  onInteraction,
  viewAs,
  getRoleRank,
  t,
}) => {
  if (!records || records.length === 0) {
    return null;
  }

  const fieldsConfig = config?.fields || {};

  const tval = (key, fallback) => t ? t(key, fallback) : fallback || key;

  const getFieldLabel = (fieldName) => {
    return fieldsConfig[fieldName]?.label || fieldName;
  };

  // The primary field follows the table's rule (`display_label_fields`, then
  // the identifier names), so a row is named the same way in both displays.
  const _PRIMARY_NAMES = ['name', 'label', 'title', 'code', 'reference', 'ref', 'number', 'slug'];
  const displayLabelFields = config?.display_label_fields || [];
  const isShown = (f) => fieldsConfig?.[f.name]?.visible !== false;

  const getPrimaryField = () => {
    const shown = entity.fields.filter(isShown);
    const byLabel = displayLabelFields
      .map((name) => shown.find((f) => f.name === name))
      .find(Boolean);
    if (byLabel) return byLabel;
    return shown.find((f) => {
      const lower = (f.name || '').toLowerCase();
      return _PRIMARY_NAMES.some((p) => lower === p || lower.endsWith('_' + p));
    }) || shown[0] || entity.fields[0];
  };

  const primaryField = getPrimaryField();

  // Dev app 1's *Offres* showed *Description* and *Position* — the first two
  // by name — and never the price. A hidden field is never shown, and a
  // paragraph of prose (`text`) ranks after the short values a one-line row
  // has room for; the sort is stable, so the order within each group is kept.
  const getSecondaryFields = () => {
    return entity.fields
      .filter((f) => f !== primaryField && isShown(f))
      .map((f, index) => ({ f, index, prose: f.field_type === 'text' ? 1 : 0 }))
      .sort((a, b) => a.prose - b.prose || a.index - b.index)
      .map(({ f }) => f)
      .slice(0, config?.display_mode_options?.max_fields || 2);
  };

  const secondaryFields = getSecondaryFields();

  // The reading is shared (common/tools/export/values.js); the 40-character
  // fit is this display's own, because a list row is narrow and a cell's
  // MEANING is not the place to decide that.
  const formatValue = (field, value) => {
    const text = formatCellValue(field, value, {
      fieldConfig: fieldsConfig?.[field.name], t, locale: appLocale(),
    });
    return text.length > 40 ? `${text.substring(0, 40)}...` : text;
  };

  const _isHexColor = (v) => typeof v === 'string' && /^#[0-9a-fA-F]{3,8}$/.test(v.trim());

  const renderValue = (field, value) => {
    const renderAs = fieldsConfig?.[field.name]?.render_as;
    const raw = value != null ? String(value).trim() : '';
    // See TableDisplay — a geo value reads as a summary, never as its GeoJSON.
    if (isGeoField(field, fieldsConfig?.[field.name])) {
      return <GeoValue value={value} t={t} />;
    }
    if (renderAs === 'color' || _isHexColor(raw)) {
      return (
        <span className="d-inline-flex align-items-center gap-1">
          <span style={{ display: 'inline-block', width: 14, height: 14, borderRadius: 2, background: raw, border: '1px solid rgba(0,0,0,0.2)', flexShrink: 0 }} />
          {raw}
        </span>
      );
    }
    return formatValue(field, value);
  };

  return (
    <div className="list-display">
      {records.map((record) => {
        const sel = recordSelection(record, { onSelectRecord, selectedRecordId, onEdit });
        return (
        <div
          key={record.id}
          className={`d-flex align-items-center border-bottom py-2 px-1 ${sel.className}`.trim()}
          onClick={sel.onClick}
          aria-selected={sel.ariaSelected}
          style={{ minHeight: '48px', ...(sel.style || {}) }}
        >
          <div className="flex-grow-1 me-3" style={{ overflow: 'hidden' }}>
            <div style={{ fontWeight: '500', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
              {primaryField ? renderValue(primaryField, record.data[primaryField.name]) : tval('unnamed-record', 'Unnamed')}
            </div>
            {secondaryFields.length > 0 && (
              <small className="text-muted" style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                {secondaryFields.map((f, i) => (
                  <span key={f.name}>
                    {i > 0 && ' • '}
                    <span>{getFieldLabel(f.name)}: </span>
                    {renderValue(f, record.data[f.name])}
                  </span>
                ))}
              </small>
            )}
          </div>
          <div className="d-flex align-items-center gap-2">
            <InteractionRowActions
              interactions={config?.interactions}
              recordData={record?.data}
              recordId={record.id}
              viewAs={viewAs}
              getRoleRank={getRoleRank}
              onInteraction={onInteraction}
            />
            {onEdit && (
              <span className="link action" onClick={() => onEdit(record)}>
                <EditIcon />
              </span>
            )}
            {onDelete && (
              <span className="link action" onClick={() => onDelete(record.id)}>
                <TrashIcon />
              </span>
            )}
          </div>
        </div>
        );
      })}
    </div>
  );
};

export default ListDisplay;
