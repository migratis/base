// What a custom page block may write, and how
// (SCOPE_artifact_reference.md@b8b5681 §4.7, D12 accepted).
//
// A block declares the entities it `writes`; it is handed three writers that
// post THE SAME create / update request the entity's own form posts — so the
// role gates, the model validation, the write-boundary normalisation, the
// on-create behaviours, the calculated fields and the calculated tables'
// `note_write` all apply with nothing re-implemented. That is the file
// import's sentence, reused: an import can never write a row the form could
// not have written, and neither can a component.
//
// Pure: each host injects `post(op, entity, payload)` — the sandbox's
// `sandboxCreate` / `sandboxUpdate`, a generated application's own service —
// and `onWritten`, which reloads the page's data. `common/` never imports a
// feature module.

import { acceptedOrThrow } from '../tools/importer/outcome';
import { describeFailure } from '../tools/importer/runImport';

export const COMPONENT_WRITE_MAX_ROWS = 200;

const refuse = (code, message) => {
  const error = new Error(message);
  error.code = code;
  return Promise.reject(error);
};

/**
 * {createRecord, updateRecord, createRecords} for a block, or {} when it
 * declared no writes (the props are then simply absent).
 */
export function makeRecordWriters({ writes, post, onWritten, t, maxRows = COMPONENT_WRITE_MAX_ROWS }) {
  const declared = new Set(Array.isArray(writes) ? writes : []);
  if (!declared.size || typeof post !== 'function') return {};
  const tval = (key, fallback) => (t ? t(key, fallback) : fallback);

  const write = (op, entity, payload) => {
    if (!declared.has(entity)) {
      return refuse('not-declared', tval('component-write-not-declared',
        `This block does not write ${entity}.`));
    }
    return Promise.resolve()
      .then(() => post(op, entity, payload))
      .then(acceptedOrThrow)
      .catch((error) => {
        const wrapped = new Error(describeFailure(error, t) || tval('component-write-failed', 'The row could not be saved.'));
        wrapped.code = 'refused';
        wrapped.detail = error?.detail ?? error?.response?.data?.detail;
        throw wrapped;
      });
  };

  const settle = (promise) => promise.then((result) => {
    if (onWritten) onWritten();
    return result;
  });

  const createRecord = (entity, data) => settle(write('create', entity, { ...(data || {}) }));

  const updateRecord = (entity, id, data) => {
    if (id === undefined || id === null) {
      return refuse('no-id', tval('component-write-no-id', 'Which row? updateRecord needs its id.'));
    }
    return settle(write('update', entity, { ...(data || {}), id }));
  };

  // One row at a time, in order, refused WHOLE above the cap — a list cut
  // silently at 200 looks complete, which is worse than no write.
  const createRecords = (entity, rows) => {
    const list = Array.isArray(rows) ? rows : [];
    if (list.length > maxRows) {
      return refuse('too-many', tval('component-write-too-many',
        `At most ${maxRows} rows at once.`));
    }
    const saved = [];
    const run = list.reduce(
      (chain, row) => chain.then(() => write('create', entity, { ...(row || {}) })
        .then((result) => { saved.push(result); })),
      Promise.resolve(),
    );
    return settle(run.then(() => saved));
  };

  return { createRecord, updateRecord, createRecords };
}
