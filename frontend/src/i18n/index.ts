import i18n, { type BackendModule, type ReadCallback, type ResourceLanguage } from 'i18next';
import { initReactI18next } from 'react-i18next';
import LanguageDetector from 'i18next-browser-languagedetector';
import { recoverFromMissingChunk } from '../utils/lazyPage';

// Every locale, English included, is code-split and fetched on demand by the
// backend below (~350-470 KB of source each; ~150 KB gzipped). English used to
// ship inside the entry chunk as a synchronous fallback, which meant a French
// user downloaded two string tables on every cold load. There is no fallback
// language now: the parity gate (`npm run check:i18n`) guarantees every key
// exists in every locale, which is what makes that safe. main.tsx waits for
// the active locale before the first render.
export const LOCALE_LOADERS: Record<string, () => Promise<{ default: object }>> = {
  en: () => import('./locales/en'),
  cs: () => import('./locales/cs'),
  de: () => import('./locales/de'),
  es: () => import('./locales/es'),
  fr: () => import('./locales/fr'),
  ja: () => import('./locales/ja'),
  it: () => import('./locales/it'),
  pl: () => import('./locales/pl'),
  ko: () => import('./locales/ko'),
  'pt-BR': () => import('./locales/pt-BR'),
  'zh-CN': () => import('./locales/zh-CN'),
  'zh-TW': () => import('./locales/zh-TW'),
  sv: () => import('./locales/sv'),
  tr: () => import('./locales/tr'),
  ru: () => import('./locales/ru'),
  nl: () => import('./locales/nl'),
  uk: () => import('./locales/uk'),
};

/** A language's file with the plural forms it lacks filled in from `_other`.
 *
 *  The locale files carry English's two forms, `_one` and `_other`, and the
 *  values are phrased to read right for any count. Czech, Polish, Russian and
 *  Ukrainian also have `few` and `many`, and i18next asks for those: without
 *  them it fell back to English, so "3 reprints" showed in Polish. */
export function withPluralForms(resources: ResourceLanguage, language: string): ResourceLanguage {
  let categories: string[];
  try {
    categories = new Intl.PluralRules(language).resolvedOptions().pluralCategories;
  } catch {
    return resources;
  }
  const missing = categories.filter((category) => category !== 'one' && category !== 'other');
  if (missing.length === 0) return resources;
  const fill = (node: Record<string, unknown>): Record<string, unknown> => {
    const out: Record<string, unknown> = {};
    for (const [key, value] of Object.entries(node)) {
      out[key] = value && typeof value === 'object' ? fill(value as Record<string, unknown>) : value;
    }
    for (const [key, value] of Object.entries(node)) {
      if (typeof value !== 'string' || !key.endsWith('_other')) continue;
      const base = key.slice(0, -'_other'.length);
      for (const category of missing) {
        if (!(`${base}_${category}` in out)) out[`${base}_${category}`] = value;
      }
    }
    return out;
  };
  return fill(resources as Record<string, unknown>) as ResourceLanguage;
}

// Minimal i18next backend: resolves a language to its lazily imported
// locale chunk.
export const localeBackend: BackendModule = {
  type: 'backend',
  init: () => {},
  read: (lng: string, _ns: string, callback: ReadCallback) => {
    const load = LOCALE_LOADERS[lng];
    if (!load) {
      callback(null, {});
      return;
    }
    // One retry for a blip, then: a tab from before an update asks for a file
    // the update deleted (#3175) — reload once. Failing that, hand i18next the
    // English bundle for this language rather than an error: there is no
    // fallback language any more (English would otherwise download beside
    // every locale), so this is the only way a flaky link ends in readable
    // strings instead of raw keys. English only downloads when the chosen
    // locale could not.
    load()
      .catch(() => load())
      .then(
        (mod) => callback(null, withPluralForms(mod.default as ResourceLanguage, lng)),
        (err) => {
          void recoverFromMissingChunk().then(async (reloading) => {
            if (reloading) return;
            if (lng !== 'en') {
              try {
                callback(null, withPluralForms((await LOCALE_LOADERS.en()).default as ResourceLanguage, lng));
                return;
              } catch {
                // fall through to the original error
              }
            }
            callback(err, null);
          });
        },
      );
  },
};

const SUPPORTED_LNGS = ['en', 'cs', 'de', 'es', 'fr', 'ja', 'it', 'ko', 'nl', 'pl', 'pt-BR', 'ru', 'sv', 'tr', 'uk', 'zh-CN', 'zh-TW'];
const APPLIANCE_CONSUMED_KEY = 'fenrir_appliance_locale_consumed';

/** Keep `<html lang>` on the language in use. Left at "en", a page shown in
 *  Spanish was announced as English and the browser offered to translate it,
 *  which crashes the UI (#3647). */
export function syncHtmlLang(language: string | undefined) {
  if (typeof document === 'undefined' || !language) return;
  document.documentElement.lang = language;
}
i18n.on('languageChanged', syncHtmlLang);

/** Settles once the language in use has loaded (or failed to). */
export const i18nReady = i18n
  .use(localeBackend)
  .use(LanguageDetector)
  .use(initReactI18next)
  .init({
    // No fallback language: it would make i18next fetch English beside every
    // other locale. Parity across locales is enforced at build time instead.
    fallbackLng: false,
    supportedLngs: SUPPORTED_LNGS,

    detection: {
      // Order of detection methods
      order: ['localStorage', 'navigator', 'htmlTag'],
      // Key to use in localStorage
      lookupLocalStorage: 'bambutrack_language',
      // Cache user language
      caches: ['localStorage'],
    },

    interpolation: {
      escapeValue: false, // React already escapes
    },

    react: {
      useSuspense: false,
      // Re-render translated components when a lazily fetched locale bundle
      // arrives, not only on languageChanged (English shows in the interim).
      bindI18n: 'languageChanged loaded',
    },
  });

/**
 * Fenrir Appliance hook: on the first SPA load after the firstboot wizard
 * runs, /api/v1/system/appliance returns the locale the user picked. We
 * apply it once (gated by a localStorage flag) and stop. On non-appliance
 * installs the endpoint either 404s or returns nulls — silent no-op.
 *
 * This runs AFTER i18n.init so the LanguageDetector has already populated a
 * default; we override that default exactly once for fresh appliances. The
 * appliance is then "consumed" and the language picker is the only way to
 * change locale going forward (the wizard ran once; future intent comes from
 * the running UI).
 */
function applyApplianceLocale() {
  if (typeof window === 'undefined' || !window.localStorage) return;
  const storage = window.localStorage;
  if (typeof storage.getItem !== 'function' || typeof storage.setItem !== 'function') return;
  if (storage.getItem(APPLIANCE_CONSUMED_KEY)) return;

  fetch('/api/v1/system/appliance')
    .then((r) => (r.ok ? r.json() : null))
    .then((data) => {
      if (!data || typeof data.locale !== 'string') return;
      if (!SUPPORTED_LNGS.includes(data.locale)) return;
      i18n.changeLanguage(data.locale);
      storage.setItem(APPLIANCE_CONSUMED_KEY, '1');
    })
    .catch(() => {
      // Endpoint absent or unreachable — non-appliance install or dev environment.
      // Leave the detector's choice in place.
    });
}

applyApplianceLocale();

export default i18n;
