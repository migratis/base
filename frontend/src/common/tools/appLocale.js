// The language an application's VALUES are read in — numbers, dates, month and
// day names.
//
// Two hosts, two answers. A generated application is single-language and its
// interface language is the reader's, so the i18n language answers. The
// sandbox is different: it previews somebody else's application inside
// Migratis' own interface, and a French app opened by an owner who reads
// Migratis in English must still show `1 376,39` and *lundi* — so the sandbox
// declares the application's `main_language` here when its schema loads, and
// clears it when it unmounts.
//
// A module-level value rather than a prop, because the readers are the shared
// renderers in `common/` and the sandbox displays (stat, table, list, calendar),
// and threading a locale through every host that mounts them is how one of them
// ends up forgetting it.
import i18n from 'i18next';

let declared = null;

export const setAppLocale = (lang) => { declared = lang || null; };

export const appLocale = () =>
  declared || i18n.resolvedLanguage || i18n.language || undefined;
