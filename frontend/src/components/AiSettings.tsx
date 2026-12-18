import { useState, useEffect, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { Sparkles, Loader2 } from 'lucide-react';
import { api } from '../api/client';
import type { AppSettings, AppSettingsUpdate } from '../api/client';
import { Card, CardContent, CardHeader } from './Card';
import { Button } from './Button';
import { useToast } from '../contexts/ToastContext';
import { useAuth } from '../contexts/AuthContext';
import { settingsInputCls as INPUT } from './formStyles';
import { NO_AUTOFILL_SECRET } from '../utils/noAutofill';

const DEFAULT_MODEL = 'mistralai/mistral-small';

/** A whole number of days in the server's 1..365 range, or the fallback.
 *
 *  Callers pass the STORED value as the fallback, not the hard default: an
 *  out-of-range keystroke means "I could not read that", and the honest
 *  answer is to leave the setting where the operator last put it. Falling back
 *  to the constant would quietly rewrite a saved 10 to 5 because someone typed
 *  400 and hit save. */
function clampDays(raw: string, fallback: number): number {
  const n = Math.floor(Number(raw));
  return Number.isFinite(n) && n >= 1 && n <= 365 ? n : fallback;
}

export function AiSettings() {
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  const { t } = useTranslation();
  const { authEnabled, hasPermission } = useAuth();
  const canUpdate = !authEnabled || hasPermission('settings:update');

  // Model — prefilled from settings.
  const [model, setModel] = useState('');

  // Write-only secret fields — always start empty (server returns "").
  const [apiKey, setApiKey] = useState('');

  // Follow-up thresholds — prefilled from settings, kept as strings for the inputs.
  const [quoteDays, setQuoteDays] = useState('5');
  const [pickupDays, setPickupDays] = useState('7');
  const [linkDays, setLinkDays] = useState('3');
  const [shopHours, setShopHours] = useState('');

  const { data: settings, isLoading: settingsLoading } = useQuery<AppSettings>({
    queryKey: ['settings'],
    queryFn: api.getSettings,
  });

  // Seed once, the first time settings arrive. A later refetch of the shared
  // ['settings'] query (e.g. saving an unrelated card on the same tab) must
  // not re-run this — it would blank whatever the user is mid-typing here.
  const seededRef = useRef(false);
  useEffect(() => {
    if (settings && !seededRef.current) {
      seededRef.current = true;
      setModel(settings.openrouter_model ?? '');
      // The API key is never returned by the API — always leave blank.
      setApiKey('');
      setQuoteDays(String(settings.aito_followup_quote_days ?? 5));
      setPickupDays(String(settings.aito_followup_pickup_days ?? 7));
      setLinkDays(String(settings.aito_followup_link_days ?? 3));
      setShopHours(settings.shop_opening_hours ?? '');
    }
  }, [settings]);

  const saveMutation = useMutation({
    mutationFn: (data: AppSettingsUpdate) => api.updateSettings(data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['settings'] });
      showToast(t('settings.toast.settingsSaved'), 'success');
      setApiKey('');
    },
    onError: (error: Error) => {
      showToast(error.message, 'error');
    },
  });

  const handleSave = () => {
    saveMutation.mutate({
      openrouter_model: model.trim() || DEFAULT_MODEL,
      // Omit an untouched secret so saving never wipes the stored one.
      ...(apiKey.trim() ? { openrouter_api_key: apiKey.trim() } : {}),
      aito_followup_quote_days: clampDays(quoteDays, settings?.aito_followup_quote_days ?? 5),
      aito_followup_pickup_days: clampDays(pickupDays, settings?.aito_followup_pickup_days ?? 7),
      aito_followup_link_days: clampDays(linkDays, settings?.aito_followup_link_days ?? 3),
      shop_opening_hours: shopHours.trim(),
    });
  };

  if (settingsLoading) {
    return (
      <div className="flex items-center justify-center py-12">
        <Loader2 className="w-8 h-8 animate-spin text-bambu-green" />
      </div>
    );
  }

  return (
    <Card id="card-openrouter">
      <CardHeader>
        <div className="flex items-center gap-2">
          <Sparkles className="w-5 h-5 text-gray-400" />
          <h2 className="text-lg font-semibold text-white">{t('settings.openrouterTitle')}</h2>
        </div>
      </CardHeader>
      <CardContent className="space-y-4">
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          <div>
            <label className="block text-sm text-bambu-gray mb-1">{t('settings.openrouterApiKey')}</label>
            <input
              type="password" {...NO_AUTOFILL_SECRET}
              value={apiKey}
              onChange={(e) => setApiKey(e.target.value)}
              placeholder={t('settings.openrouterApiKeyHint')}
              className={INPUT}
            />
          </div>

          <div>
            <label className="block text-sm text-bambu-gray mb-1">{t('settings.openrouterModel')}</label>
            <input
              type="text"
              value={model}
              onChange={(e) => setModel(e.target.value)}
              placeholder={DEFAULT_MODEL}
              className={INPUT}
            />
          </div>
        </div>

        <p className="text-sm text-bambu-gray">{t('settings.openrouterModelHint')}</p>

        <div className="grid grid-cols-1 sm:grid-cols-3 gap-4">
          <div>
            <label htmlFor="aito-followup-quote-days" className="block text-sm text-bambu-gray mb-1">
              {t('settings.aitoFollowupQuoteDays')}
            </label>
            <input
              id="aito-followup-quote-days"
              type="number"
              min={1}
              max={365}
              step={1}
              value={quoteDays}
              onChange={(e) => setQuoteDays(e.target.value)}
              className={INPUT}
            />
            <p className="text-sm text-bambu-gray mt-1">{t('settings.aitoFollowupQuoteDaysDescription')}</p>
          </div>
          <div>
            <label htmlFor="aito-followup-pickup-days" className="block text-sm text-bambu-gray mb-1">
              {t('settings.aitoFollowupPickupDays')}
            </label>
            <input
              id="aito-followup-pickup-days"
              type="number"
              min={1}
              max={365}
              step={1}
              value={pickupDays}
              onChange={(e) => setPickupDays(e.target.value)}
              className={INPUT}
            />
            <p className="text-sm text-bambu-gray mt-1">{t('settings.aitoFollowupPickupDaysDescription')}</p>
          </div>
          <div>
            <label htmlFor="aito-followup-link-days" className="block text-sm text-bambu-gray mb-1">
              {t('settings.aitoFollowupLinkDays')}
            </label>
            <input
              id="aito-followup-link-days"
              type="number"
              min={1}
              max={365}
              step={1}
              value={linkDays}
              onChange={(e) => setLinkDays(e.target.value)}
              className={INPUT}
            />
            <p className="text-sm text-bambu-gray mt-1">{t('settings.aitoFollowupLinkDaysDescription')}</p>
          </div>
        </div>

        <div>
          <label htmlFor="shop-opening-hours" className="block text-sm text-bambu-gray mb-1">
            {t('settings.shopOpeningHours')}
          </label>
          <input
            id="shop-opening-hours"
            type="text"
            maxLength={200}
            value={shopHours}
            onChange={(e) => setShopHours(e.target.value)}
            className={INPUT}
          />
          <p className="text-sm text-bambu-gray mt-1">{t('settings.shopOpeningHoursDescription')}</p>
        </div>

        <div className="flex flex-wrap items-center gap-2 pt-2 border-t border-bambu-dark-tertiary">
          <Button variant="primary" size="sm" onClick={handleSave} disabled={!canUpdate || saveMutation.isPending}>
            {saveMutation.isPending ? <Loader2 className="w-4 h-4 animate-spin" /> : null}
            {t('common.save')}
          </Button>
        </div>
      </CardContent>
    </Card>
  );
}
