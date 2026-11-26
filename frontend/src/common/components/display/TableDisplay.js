import Table from 'react-bootstrap/Table';
import {
  IoSettingsOutline as EditIcon,
  IoTrashOutline as TrashIcon,
} from 'react-icons/io5';
import InteractionRowActions from '../InteractionRowActions';
import GeoValue from '../../fields/GeoValue';
import { isGeoField } from '../../fields/geoSummary';
import { formatCellValue, relationLabels, EMPTY } from '../../tools/export/values';
import { appLocale } from '../../tools/appLocale';
import { recordSelection } from './recordSelection';

const TableDisplay = ({
  entity,
  records,
  relOptions = {},
  config = {},
  onEdit,
  onDelete,
  onInteraction,
  onSelectRecord,
  selectedRecordId = null,
  viewAs,
  getRoleRank,
  t,
  sortBy = '',
  sortDir = 'asc',
  onSort,
  sortableFields = [],
}) => {
  if (!records || records.length === 0) {
    return null;
  }

  const fieldsConfig = config?.fields || {};

  const tval = (key, fallback) => t ? t(key, fallback) : fallback || key;

  const getFieldLabel = (fieldName) => {
    return fieldsConfig[fieldName]?.label || fieldName;
  };

  // Primary-identifier field names — always shown first
  const _PRIMARY_NAMES = ['name', 'label', 'title', 'code', 'reference', 'ref', 'number', 'slug'];
  const displayLabelFields = config?.display_label_fields || [];

  const isPrimaryField = (fieldName) => {
    if (displayLabelFields.includes(fieldName)) return true;
    const lower = fieldName?.toLowerCase() || '';
    return _PRIMARY_NAMES.some((p) => lower === p || lower.endsWith('_' + p));
  };

  const getFieldOrder = () => {
    const fields = entity.fields.map((f) => ({ type: 'field', ...f }));
    const rels   = (entity.relationships || []).map((r) => ({ type: 'relationship', ...r }));
    const primary = fields.filter((f) => isPrimaryField(f.name));
    const rest    = fields.filter((f) => !isPrimaryField(f.name));
    return [...primary, ...rest, ...rels];
  };

  const columns = getFieldOrder();
  const maxColumns = config?.display_mode_options?.max_columns || 6;
  const displayColumns = columns.slice(0, maxColumns);

  // Workflow-step buttons render in a trailing "Actions" column. The column
  // only exists when the entity declares any interactions AND the caller is
  // wired to handle them — otherwise we omit it so we don't add a dead empty
  // column to entities (e.g. catalogs) with no admin workflow.
  const hasInteractions =
    Array.isArray(config?.interactions) && config.interactions.length > 0 && !!onInteraction;

  const resolveRelLabel = (fieldName, value) => {
    const labels = relationLabels(value, relOptions[fieldName] || []);
    return labels.length ? labels.join(', ') : EMPTY;
  };

  // The canonical reading of a cell lives in common/tools/export/values.js, so
  // this table, the other row displays and the export cannot drift into
  // separate opinions about the same stored value.
  const formatValue = (field, value) =>
    formatCellValue(field, value, { fieldConfig: fieldsConfig[field.name], t, locale: appLocale() });

  const _isHexColor = (v) => typeof v === 'string' && /^#[0-9a-fA-F]{3,8}$/.test(v.trim());

  const renderCellValue = (field, value) => {
    const str = formatValue(field, value);
    const renderAs = fieldsConfig[field.name]?.render_as;
    const raw = value != null ? String(value).trim() : '';
    // A geo cell reads as a summary — the stored GeoJSON is not a value a user
    // can read, and this display has no map to draw it on.
    if (isGeoField(field, fieldsConfig[field.name])) {
      return <GeoValue value={value} t={t} />;
    }
    if (renderAs === 'image' && raw.startsWith('data:')) {
      return <img src={raw} alt="" style={{ width: 40, height: 40, objectFit: 'cover', borderRadius: 3 }} />;
    }
    if (renderAs === 'images' && raw.startsWith('[')) {
      try {
        const arr = JSON.parse(raw);
        const srcs = arr.filter(Boolean).slice(0, 3);
        if (srcs.length) return (
          <span className="d-inline-flex gap-1">
            {srcs.map((src, i) => <img key={i} src={src} alt="" style={{ width: 32, height: 32, objectFit: 'cover', borderRadius: 3 }} />)}
            {arr.length > 3 && <span className="text-muted small align-self-center">+{arr.length - 3}</span>}
          </span>
        );
      } catch {}
    }
    if (renderAs === 'color' || _isHexColor(raw)) {
      return (
        <span className="d-inline-flex align-items-center gap-1">
          <span style={{ display: 'inline-block', width: 14, height: 14, borderRadius: 2, background: raw, border: '1px solid rgba(0,0,0,0.2)', flexShrink: 0 }} />
          {raw}
        </span>
      );
    }
    return str;
  };

  return (
    <div className="table-responsive border rounded">
      <Table hover size="sm" className="mb-0">
        <thead className="table-light">
          <tr>
            <th style={{ width: '80px' }}></th>
            {displayColumns.map((col) => {
              const fieldKey = col.type === 'field' ? col.name : col.field_name;
              const isSortable = col.type === 'field' && sortableFields.includes(col.name) && !!onSort;
              const isActive   = sortBy === col.name;
              return (
                <th
                  key={fieldKey}
                  onClick={isSortable ? () => onSort(col.name) : undefined}
                  style={isSortable ? { cursor: 'pointer', userSelect: 'none', whiteSpace: 'nowrap' } : undefined}
                >
                  {col.type === 'field' ? getFieldLabel(col.name) : col.related_entity}
                  {isSortable && (
                    <span className="ms-1 text-muted" style={{ fontSize: '0.75em' }}>
                      {isActive ? (sortDir === 'asc' ? '▲' : '▼') : '⇅'}
                    </span>
                  )}
                </th>
              );
            })}
            {hasInteractions && <th></th>}
          </tr>
        </thead>
        <tbody>
          {records.map((record) => {
            const sel = recordSelection(record, { onSelectRecord, selectedRecordId, onEdit });
            return (
            <tr
              key={record.id}
              className={`align-middle ${sel.className}`.trim()}
              onClick={sel.onClick}
              style={sel.style}
              aria-selected={sel.ariaSelected}
            >
              <td>
                <div className="d-flex gap-1">
                  {onEdit && (
                    <span className="link action" onClick={() => onEdit(record)} title={tval('edit', 'Edit')}>
                      <EditIcon />
                    </span>
                  )}
                  {onDelete && (
                    <span className="link action text-danger" onClick={() => onDelete(record.id)} title={tval('delete', 'Delete')}>
                      <TrashIcon />
                    </span>
                  )}
                </div>
              </td>
              {displayColumns.map((col) => (
                <td
                  key={col.name || col.field_name}
                  style={{ maxWidth: '250px', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}
                  title={col.type === 'field'
                    ? formatValue(col, record.data[col.name])
                    : resolveRelLabel(col.field_name, record.data[col.field_name])}
                >
                  {col.type === 'field'
                    ? renderCellValue(col, record.data[col.name])
                    : resolveRelLabel(col.field_name, record.data[col.field_name])}
                </td>
              ))}
              {hasInteractions && (
                <td>
                  <InteractionRowActions
                    interactions={config.interactions}
                    recordData={record?.data}
                    recordId={record.id}
                    viewAs={viewAs}
                    getRoleRank={getRoleRank}
                    onInteraction={onInteraction}
                  />
                </td>
              )}
            </tr>
            );
          })}
        </tbody>
      </Table>
    </div>
  );
};

export default TableDisplay;
