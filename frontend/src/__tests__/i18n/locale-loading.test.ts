/**
 * Only English is bundled; the other languages load when used (#3175).
 */
import { describe, it, expect, afterEach, vi } from 'vitest';
import i18n, { localeBackend, LOCALE_LOADERS, withPluralForms } from '../../i18n';
import en from '../../i18n/locales/en';
import de from '../../i18n/locales/de';
import fr from '../../i18n/locales/fr';
import pl from '../../i18n/locales/pl';

function read(language: string) {
  return new Promise<{ error: unknown; data: unknown }>((resolve) => {
    localeBackend.read(language, 'translation', (error, data) => resolve({ error, data }));
  });
}

afterEach(async () => {
  await i18n.changeLanguage('en');
});

describe('locale loading', () => {
  it('starts with English only', () => {
    expect(i18n.hasResourceBundle('en', 'translation')).toBe(true);
    expect(i18n.hasResourceBundle('ja', 'translation')).toBe(false);
    expect(i18n.t('nav.printers')).toBe(en.nav.printers);
  });

  it('hands i18next the file of the language asked for', async () => {
    const { error, data } = await read('de');

    expect(error).toBeNull();
    expect(data).toEqual(de);
  });

  it('answers an unknown language with nothing, so English stays the fallback', async () => {
    const { error, data } = await read('xx');

    expect(error).toBeNull();
    expect(data).toEqual({});
  });

  it('loads a language before switching to it', async () => {
    expect(i18n.hasResourceBundle('ja', 'translation')).toBe(false);

    await i18n.changeLanguage('ja');

    expect(i18n.language).toBe('ja');
    expect(i18n.hasResourceBundle('ja', 'translation')).toBe(true);
    expect(i18n.t('nav.printers')).not.toBe(en.nav.printers);
  });

  it('loads a regional language by its full code', async () => {
    await i18n.changeLanguage('pt-BR');

    expect(i18n.hasResourceBundle('pt-BR', 'translation')).toBe(true);
    expect(i18n.t('nav.printers')).not.toBe(en.nav.printers);
  });

  it('maps a browser region to its supported language', async () => {
    await i18n.changeLanguage('de-AT');

    expect(i18n.t('nav.printers')).toBe(de.nav.printers);
  });

  it('counts in a language with more plural forms read in that language, not English', async () => {
    await i18n.changeLanguage('pl');

    for (const count of [3, 7, 1.5]) {
      expect(i18n.t('archives.card.reprintCount', { count })).toBe(
        pl.archives.card.reprintCount_other.replace('{{count}}', String(count)),
      );
    }
    expect(i18n.t('archives.card.reprintCount', { count: 1 })).toBe(
      pl.archives.card.reprintCount_one.replace('{{count}}', '1'),
    );
  });

  it('fills only the plural forms a language lacks', () => {
    const filled = withPluralForms({ a: { n_one: 'one', n_other: 'other', n_few: 'few', plain: 'x' } }, 'cs');

    expect(filled).toEqual({ a: { n_one: 'one', n_other: 'other', n_few: 'few', n_many: 'other', plain: 'x' } });
    // English and German have no other forms: the file is handed over as it is.
    expect(withPluralForms(de, 'de')).toBe(de);
  });
});

// English used to ship inside the entry chunk as the synchronous fallback,
// so a French user downloaded both string tables (~300 KB gzipped). Every
// locale, English included, now loads on demand, and there is no fallback
// language: the parity gate (`check:i18n`) guarantees every key exists in
// every locale, which is what makes that safe.
describe('English is a locale like the others', () => {
  it('is loaded through the backend, not bundled', async () => {
    const { error, data } = await read('en');
    expect(error).toBeNull();
    expect(data).toEqual(en);
  });

  it('has no fallback language', () => {
    expect(i18n.options.fallbackLng).toBe(false);
  });

  it('renders keys from the loaded locale without an English bundle', async () => {
    await i18n.changeLanguage('fr');
    i18n.removeResourceBundle('en', 'translation');
    expect(i18n.hasResourceBundle('en', 'translation')).toBe(false);
    expect(i18n.t('nav.printers')).toBe(fr.nav.printers);
    expect(i18n.t('aito.urgent')).toBe(fr.aito.urgent);
  });
});

describe('when a locale chunk cannot be loaded', () => {
  it('hands i18next the English bundle instead of an error', async () => {
    const real = LOCALE_LOADERS.fr;
    let calls = 0;
    LOCALE_LOADERS.fr = () => {
      calls += 1;
      return Promise.reject(new Error('network'));
    };
    // The redeploy recovery (lazyPage.ts) asks /health and reloads once; here
    // the server answers and a reload already happened within its window, so
    // the fallback path is what runs.
    vi.stubGlobal('fetch', vi.fn(async () => ({ status: 200 })));
    window.sessionStorage.setItem('fenrir_chunk_reload_at', String(Date.now()));
    try {
      const { error, data } = await read('fr');
      expect(error).toBeNull();
      // English, with the plural forms French asks for filled in.
      expect(data).toEqual(withPluralForms(en, 'fr'));
      // One retry before giving up on the chosen language.
      expect(calls).toBe(2);
    } finally {
      LOCALE_LOADERS.fr = real;
      vi.unstubAllGlobals();
      window.sessionStorage.removeItem('fenrir_chunk_reload_at');
    }
  });
});
