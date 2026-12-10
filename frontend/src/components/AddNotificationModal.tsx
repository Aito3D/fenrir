import { useState, useEffect } from 'react';
import { useMutation, useQueryClient, useQuery } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { X, Save, Loader2, Send, CheckCircle, XCircle } from 'lucide-react';
import { api } from '../api/client';
import type { NotificationPhotoEvent, NotificationProvider, NotificationProviderCreate, NotificationProviderUpdate, ProviderType, TelegramVerdictMode } from '../api/client';
import { Button } from './Button';
import { Toggle } from './Toggle';
import { EVENT_FLAGS, MODAL_SECTIONS, MODAL_PRIORITY_KEYS, type ModalFlag, type ModalFlagKey } from './notificationEventFlags';
import { isNotifyPushOnlyTarget, isNotifyPhotoUnsupported } from '../utils/notify';
import { enabledPhotoEvents } from '../utils/notificationPhotoEvents';
import { SECRET_PLACEHOLDER, selectPlaceholderOnFocus } from '../utils/secrets';

interface ConfigField {
  key: string;
  label: string;
  type: string;
  required: boolean;
  placeholder?: string;
  help?: string;
  options?: { value: string; label: string }[];
  showIf?: (config: Record<string, string>) => boolean;
  advanced?: boolean;
  pattern?: string;
  // Values offered in a <datalist> under a text input; the user can still type any other value.
  suggestions?: readonly string[];
}

// Built-in Pushover sound names, from https://pushover.net/api#sounds (#1637).
// Offered as suggestions only: a custom sound uploaded to the user's Pushover
// account is used by its name, so the field accepts any text.
const PUSHOVER_SOUNDS = [
  'pushover', 'bike', 'bugle', 'cashregister', 'classical', 'cosmic', 'falling', 'gamelan',
  'incoming', 'intermission', 'magic', 'mechanical', 'pianobar', 'siren', 'spacealarm',
  'tugboat', 'alien', 'climb', 'persistent', 'echo', 'updown', 'vibrate', 'none',
] as const;

const NOTIFY_METRICS = ['progress', 'eta', 'layers', 'nozzle', 'bed', 'chamber'] as const;
type NotifyMetric = (typeof NOTIFY_METRICS)[number];

interface AddNotificationModalProps {
  provider?: NotificationProvider | null;
  onClose: () => void;
}

const PROVIDER_VALUES: ProviderType[] = ['email', 'telegram', 'discord', 'ntfy', 'pushover', 'bark', 'gotify', 'callmebot', 'webhook', 'homeassistant', 'notify'];

export function AddNotificationModal({ provider, onClose }: AddNotificationModalProps) {
  const { t, i18n } = useTranslation();
  const queryClient = useQueryClient();
  const isEditing = !!provider;

  const [name, setName] = useState(provider?.name || '');
  const [providerType, setProviderType] = useState<ProviderType>(provider?.provider_type || 'email');
  const [printerId, setPrinterId] = useState<number | null>(provider?.printer_id || null);
  const [attachPhoto, setAttachPhoto] = useState(
    provider?.provider_type === 'notify' && isNotifyPhotoUnsupported(String(provider.config.device_id || ''))
      ? false
      : provider?.attach_photo ?? true
  );
  // Events sent without the snapshot although Attach Photo is on (#2877).
  const [photoSkipEvents, setPhotoSkipEvents] = useState<NotificationPhotoEvent[]>(provider?.photo_skip_events ?? []);
  const [quietHoursEnabled, setQuietHoursEnabled] = useState(provider?.quiet_hours_enabled || false);
  const [quietHoursStart, setQuietHoursStart] = useState(provider?.quiet_hours_start || '22:00');
  const [quietHoursEnd, setQuietHoursEnd] = useState(provider?.quiet_hours_end || '07:00');

  // Daily digest
  const [dailyDigestEnabled, setDailyDigestEnabled] = useState(provider?.daily_digest_enabled || false);
  const [dailyDigestTime, setDailyDigestTime] = useState(provider?.daily_digest_time || '08:00');

  // Event toggles
  const [eventFlags, setEventFlags] = useState<Record<ModalFlagKey, boolean>>(() =>
    Object.fromEntries(MODAL_SECTIONS.flatMap((s) => s.keys).map((k) => [k, provider?.[k] ?? EVENT_FLAGS[k].modal.default])) as Record<ModalFlagKey, boolean>
  );
  const [printerErrorMaxLevel, setPrinterErrorMaxLevel] = useState(provider?.printer_error_max_level ?? 2);
  // Telegram only (#3046): inline link buttons, a thumbs reaction, or both.
  const [telegramVerdictMode, setTelegramVerdictMode] = useState<TelegramVerdictMode>(
    provider?.telegram_verdict_mode ?? 'buttons'
  );
  // Only the photo events this provider sends; skipped ones that are hidden
  // keep their choice for when the event is switched back on (#2877).
  const photoEvents = enabledPhotoEvents({
    // Used when this dialog has no toggle for it (then it is set on the card).
    on_plate_not_empty: provider?.on_plate_not_empty ?? true,
    ...eventFlags,
  });

  const [notifyLiveActivities, setNotifyLiveActivities] = useState(
    provider?.config?.live_activities === true && !isNotifyPushOnlyTarget(String(provider?.config?.device_id || ''))
  );

  const [notifyLockScreenWidgets, setNotifyLockScreenWidgets] = useState(
    provider?.config?.lock_screen_widgets === true && !isNotifyPushOnlyTarget(String(provider?.config?.device_id || ''))
  );

  const [notifyMetrics, setNotifyMetrics] = useState<NotifyMetric[]>(() => {
    const metrics = provider?.config?.live_activity_metrics;
    return Array.isArray(metrics) ? NOTIFY_METRICS.filter((metric) => metrics.includes(metric)) : [];
  });

  // Provider-specific config (scalar fields only — event_priorities is split out
  // into its own state because it's an object, not a string).
  const [config, setConfig] = useState<Record<string, string>>(
    provider?.config
      ? Object.fromEntries(
          Object.entries(provider.config)
            .filter(([k]) => k !== 'event_priorities' && k !== 'live_activities' && k !== 'live_activity_metrics' && k !== 'lock_screen_widgets')
            .map(([k, v]) => [k, v == null ? '' : String(v)]),
        )
      : {},
  );

  // Per-event priority for ntfy (#990) and Gotify (#2743). Map of event key →
  // 1-5. Persisted into config.event_priorities on save for those two only.
  const initialEventPriorities = (() => {
    const raw = provider?.config?.event_priorities;
    if (!raw || typeof raw !== 'object') return {} as Record<string, number>;
    const out: Record<string, number> = {};
    for (const [k, v] of Object.entries(raw as Record<string, unknown>)) {
      const n = Number(v);
      if (Number.isInteger(n) && n >= 1 && n <= 5) out[k] = n;
    }
    return out;
  })();
  const [eventPriorities, setEventPriorities] = useState<Record<string, number>>(initialEventPriorities);

  const [testResult, setTestResult] = useState<{ success: boolean; message: string } | null>(null);
  const [error, setError] = useState<string | null>(null);

  // Fetch printers for linking
  const { data: printers } = useQuery({
    queryKey: ['printers'],
    queryFn: api.getPrinters,
  });

  // Close on Escape key
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [onClose]);

  const notifyPushOnlyTarget = providerType === 'notify' && isNotifyPushOnlyTarget(config.device_id || '');
  const notifyPhotosUnsupported = providerType === 'notify' && isNotifyPhotoUnsupported(config.device_id || '');
  // An HA action sends only the Data object, so there is nowhere for a photo (#2778)
  const haActionMode = providerType === 'homeassistant' && config.mode === 'action';
  const photosUnsupported = notifyPhotosUnsupported || haActionMode;
  const configForRequest = () => providerType === 'notify'
    ? {
        ...config,
        live_activities: notifyLiveActivities && !notifyPushOnlyTarget,
        lock_screen_widgets: notifyLockScreenWidgets && !notifyPushOnlyTarget,
        live_activity_privacy: config.live_activity_privacy === 'true',
        live_activity_stage: config.live_activity_stage === 'true',
        live_activity_metrics: notifyMetrics,
        time_sensitive: config.time_sensitive === 'true',
      }
    : providerType === 'pushover' && config.sound !== undefined
      // A sound name pasted with spaces around it is stored and tested trimmed (#1637).
      ? { ...config, sound: config.sound.trim() }
      : config;

  // Test configuration mutation
  const testMutation = useMutation({
    mutationFn: () => api.testNotificationConfig({ provider_type: providerType, config: configForRequest(), attach_photo: attachPhoto && !photosUnsupported, provider_id: provider?.id }),
    onSuccess: (result) => {
      setTestResult(result);
      setError(null);
    },
    onError: (err: Error) => {
      setTestResult({ success: false, message: err.message });
    },
  });

  // Create mutation
  const createMutation = useMutation({
    mutationFn: (data: NotificationProviderCreate) => api.createNotificationProvider(data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['notification-providers'] });
      onClose();
    },
    onError: (err: Error) => {
      setError(err.message);
    },
  });

  // Update mutation
  const updateMutation = useMutation({
    mutationFn: (data: NotificationProviderUpdate) => api.updateNotificationProvider(provider!.id, data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['notification-providers'] });
      onClose();
    },
    onError: (err: Error) => {
      setError(err.message);
    },
  });

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);

    if (!name.trim()) {
      setError(t('notifications.nameRequired'));
      return;
    }

    // Validate provider-specific config
    const requiredFields = getRequiredFields(providerType);
    for (const field of requiredFields) {
      if (!config[field.key]?.trim()) {
        setError(t('notifications.fieldRequired', { field: field.label }));
        return;
      }
    }

    // An action has no default service to fall back on (#2778)
    if (haActionMode && !config.service?.trim()) {
      setError(t('notifications.haActionNeedsService'));
      return;
    }

    // HA custom service-data must be a JSON object (#1441)
    if (providerType === 'homeassistant' && config.data?.trim()) {
      let parsed: unknown;
      try {
        parsed = JSON.parse(config.data);
      } catch {
        setError(t('notifications.haDataInvalid'));
        return;
      }
      if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
        setError(t('notifications.haDataInvalid'));
        return;
      }
    }

    // Telegram forum topic must be a plain integer (#1518) — type="number"
    // still lets "1e5" and "-" through, and Telegram would 400 on those.
    if (providerType === 'telegram' && config.message_thread_id?.trim()) {
      if (!/^\d+$/.test(config.message_thread_id.trim())) {
        setError(t('notifications.telegramThreadIdInvalid'));
        return;
      }
    }

    const finalConfig: Record<string, unknown> =
      (providerType === 'ntfy' || providerType === 'gotify') && Object.keys(eventPriorities).length > 0
        ? { ...config, event_priorities: eventPriorities }
        : configForRequest();

    const data = {
      name: name.trim(),
      provider_type: providerType,
      config: finalConfig,
      printer_id: printerId,
      attach_photo: attachPhoto && !photosUnsupported,
      photo_skip_events: photoSkipEvents,
      quiet_hours_enabled: quietHoursEnabled,
      quiet_hours_start: quietHoursEnabled ? quietHoursStart : null,
      quiet_hours_end: quietHoursEnabled ? quietHoursEnd : null,
      // Daily digest
      // An HA action runs per event and has no digest (#2778)
      daily_digest_enabled: dailyDigestEnabled && !haActionMode,
      daily_digest_time: dailyDigestEnabled && !haActionMode ? dailyDigestTime : null,
      // Event toggles
      ...eventFlags,
      printer_error_max_level: printerErrorMaxLevel,
      telegram_verdict_mode: providerType === 'telegram' ? telegramVerdictMode : 'buttons',
    };

    if (isEditing) {
      updateMutation.mutate(data);
    } else {
      createMutation.mutate(data);
    }
  };

  const isPending = createMutation.isPending || updateMutation.isPending;

  // Get config fields for each provider type
  const getConfigFields = (type: ProviderType): ConfigField[] => {
    switch (type) {
      case 'callmebot':
        return [
          { key: 'phone', label: 'Phone Number', placeholder: '+1234567890', type: 'text', required: true },
          { key: 'apikey', label: 'API Key', placeholder: 'Your CallMeBot API key', type: 'password', required: true },
        ];
      case 'ntfy':
        return [
          { key: 'server', label: 'Server URL', placeholder: 'https://ntfy.sh', type: 'text', required: false },
          { key: 'topic', label: 'Topic', placeholder: 'my-fenrir', type: 'text', required: true },
          { key: 'auth_token', label: 'Auth Token', placeholder: 'Optional authentication', type: 'password', required: false },
        ];
      case 'pushover':
        return [
          { key: 'user_key', label: 'User Key', placeholder: 'Your Pushover user key', type: 'password', required: true },
          { key: 'app_token', label: 'App Token', placeholder: 'Your Pushover app token', type: 'password', required: true },
          { key: 'priority', label: 'Priority', placeholder: '0 (normal)', type: 'number', required: false },
          // Emergency priority (2) requires retry/expire — Pushover rejects the
          // message otherwise. Only shown when priority is set to 2.
          {
            key: 'retry',
            label: t('notifications.pushoverRetry'),
            placeholder: '60',
            type: 'number',
            required: false,
            showIf: (cfg: Record<string, string>) => cfg.priority === '2',
          },
          {
            key: 'expire',
            label: t('notifications.pushoverExpire'),
            placeholder: '3600',
            type: 'number',
            required: false,
            showIf: (cfg: Record<string, string>) => cfg.priority === '2',
          },
          // Notification sound (#1637). Left empty, the backend sends no sound
          // param and the phone plays its own default sound.
          {
            key: 'sound',
            label: t('notifications.pushoverSound'),
            placeholder: t('notifications.pushoverSoundPlaceholder'),
            help: t('notifications.pushoverSoundHelp'),
            type: 'text',
            required: false,
            suggestions: PUSHOVER_SOUNDS,
          },
        ];
      case 'notify':
        return [
          { key: 'device_id', label: t('notifications.notifyDeviceId'), type: 'text', required: true },
          { key: 'token', label: t('notifications.notifyToken'), type: 'password', required: true },
          { key: 'icon_url', label: t('notifications.notifyIconUrl'), placeholder: 'https://example.com/icon.png', type: 'url', pattern: 'https://.*', required: false },
          { key: 'group_type', label: t('notifications.notifyGroupType'), type: 'text', required: false, help: t('notifications.notifyGroupTypeHelp') },
          {
            key: 'time_sensitive', label: t('notifications.notifyTimeSensitive'), type: 'select', required: false,
            options: [{ value: 'false', label: t('common.no') }, { value: 'true', label: t('common.yes') }],
            help: t('notifications.notifyTimeSensitiveHelp'),
          },
          {
            key: 'live_activity_privacy', label: t('notifications.notifyPrivacy'), type: 'select', required: false, advanced: true,
            options: [{ value: 'false', label: t('common.no') }, { value: 'true', label: t('common.yes') }],
            help: t('notifications.notifyPrivacyHelp'),
          },
          {
            key: 'live_activity_stage', label: t('notifications.notifyShowStage'), type: 'select', required: false, advanced: true,
            options: [{ value: 'false', label: t('common.no') }, { value: 'true', label: t('common.yes') }],
          },
          {
            key: 'live_activity_style', label: t('notifications.notifyStyle'), type: 'select', required: false, advanced: true,
            options: [
              { value: 'bar', label: t('notifications.notifyStyleBar') },
              { value: 'segments', label: t('notifications.notifyStyleSegments') },
              { value: 'none', label: t('notifications.notifyStyleNone') },
            ],
          },
          { key: 'live_activity_button_url', label: t('notifications.notifyDashboardUrl'), type: 'url', pattern: 'https://.*', placeholder: 'https://bambuddy.example.com', required: false, advanced: true },
          { key: 'live_activity_symbol', label: t('notifications.notifySymbol'), type: 'text', placeholder: 'printer.fill', required: false, advanced: true },
          { key: 'live_activity_tint', label: t('notifications.notifyTint'), type: 'text', placeholder: '#00AE42', pattern: '#[0-9a-fA-F]{6}', required: false, advanced: true },
        ];
      case 'telegram':
        return [
          { key: 'bot_token', label: 'Bot Token', placeholder: 'Bot token from @BotFather', type: 'password', required: true },
          { key: 'chat_id', label: 'Chat ID', placeholder: 'Your chat or group ID', type: 'text', required: true },
          // Optional forum topic (#1518). Left empty, Telegram posts to the
          // group's General topic exactly as before.
          {
            key: 'message_thread_id',
            label: t('notifications.telegramThreadId'),
            placeholder: '123',
            type: 'number',
            required: false,
            help: t('notifications.telegramThreadIdHelp'),
          },
        ];
      case 'email':
        return [
          { key: 'smtp_server', label: 'SMTP Server', placeholder: 'smtp.gmail.com', type: 'text', required: true },
          { key: 'smtp_port', label: 'SMTP Port', placeholder: '587', type: 'number', required: false },
          { key: 'security', label: 'Security', type: 'select', required: false, options: [
            { value: 'starttls', label: 'STARTTLS (Port 587)' },
            { value: 'ssl', label: 'SSL/TLS (Port 465)' },
            { value: 'none', label: 'None (Port 25)' },
          ]},
          { key: 'auth_enabled', label: 'Authentication', type: 'select', required: false, options: [
            { value: 'true', label: 'Enabled' },
            { value: 'false', label: 'Disabled' },
          ]},
          { key: 'username', label: 'Username', placeholder: 'your@email.com', type: 'text', required: false },
          { key: 'password', label: 'Password', placeholder: 'App password', type: 'password', required: false },
          { key: 'from_email', label: 'From Email', placeholder: 'your@email.com', type: 'text', required: true },
          { key: 'to_email', label: 'To Email', placeholder: 'recipient@email.com', type: 'text', required: true },
        ];
      case 'discord':
        return [
          { key: 'webhook_url', label: 'Webhook URL', placeholder: 'https://discord.com/api/webhooks/...', type: 'password', required: true },
        ];
      case 'webhook':
        return [
          { key: 'webhook_url', label: 'Webhook URL', placeholder: 'https://example.com/webhook', type: 'password', required: true },
          { key: 'payload_format', label: 'Payload Format', type: 'select', required: false, options: [
            { value: 'generic', label: 'Generic JSON' },
            { value: 'slack', label: 'Slack / Mattermost' },
          ], help: t('notifications.webhookFormatHelp')},
          { key: 'auth_header', label: 'Authorization', placeholder: 'Bearer token (optional)', type: 'password', required: false },
          { key: 'field_title', label: 'Title Field Name', placeholder: 'title', type: 'text', required: false, showIf: (cfg: Record<string, string>) => cfg.payload_format !== 'slack' },
          { key: 'field_message', label: 'Message Field Name', placeholder: 'message', type: 'text', required: false, showIf: (cfg: Record<string, string>) => cfg.payload_format !== 'slack' },
        ];
      case 'homeassistant':
        return [
          // Action mode (#2778): the Data object is the whole service call,
          // so light.turn_off, script.turn_on and the like pass HA's schema.
          {
            key: 'mode', label: t('notifications.haMode'), type: 'select', required: false,
            options: [
              { value: 'notification', label: t('notifications.haModeNotification') },
              { value: 'action', label: t('notifications.haModeAction') },
            ],
            help: t('notifications.haModeHelp'),
          },
          {
            key: 'service',
            label: 'Home Assistant Service',
            placeholder: 'notify.mobile_app_myphone',
            type: 'text',
            required: false,
            help: t('notifications.haServiceHelp'),
          },
          {
            key: 'data', label: 'Data (JSON, optional)', type: 'textarea', required: false,
            placeholder: config.mode === 'action' ? '{"entity_id": "light.printer_room"}' : '{"priority": "high", "ttl": 0, "channel": "3D Printing"}',
            help: t('notifications.haDataHelp'),
          },
        ];
      case 'bark':
        return [
          { key: 'device_key', label: 'Device Key', placeholder: 'Your Bark device key', type: 'password', required: true },
          { key: 'server', label: 'Server URL', placeholder: 'https://api.day.app', type: 'text', required: false },
          { key: 'group', label: 'Group', placeholder: 'Fenrir', type: 'text', required: false },
          { key: 'sound', label: 'Sound', placeholder: 'minuet', type: 'text', required: false },
          { key: 'level', label: 'Interruption Level', type: 'select', required: false, options: [
            { value: '', label: 'Default' },
            { value: 'active', label: 'Active' },
            { value: 'timeSensitive', label: 'Time Sensitive' },
            { value: 'critical', label: 'Critical (bypasses Silent/Focus)' },
            { value: 'passive', label: 'Passive (no sound)' },
          ]},
        ];
      case 'gotify':
        return [
          { key: 'server', label: 'Server URL', placeholder: 'https://gotify.example.com', type: 'text', required: true },
          { key: 'app_token', label: 'App Token', placeholder: 'Token of a Gotify application', type: 'password', required: true },
        ];
      default:
        return [];
    }
  };

  const getRequiredFields = (type: ProviderType) => {
    return getConfigFields(type).filter(f => f.required);
  };

  const configFields = getConfigFields(providerType);

  const renderConfigFields = (fields: ConfigField[]) =>
    fields
      .filter((field) => field.showIf?.(config) !== false)
      .map((field) => (
        <div key={field.key}>
          <label htmlFor={`notification-config-${field.key}`} className="block text-sm text-bambu-gray mb-1">
            {field.label} {field.required && '*'}
          </label>
          {field.type === 'select' && field.options ? (
            <select
              id={`notification-config-${field.key}`}
              value={config[field.key] || field.options[0]?.value || ''}
              onChange={(e) => {
                setConfig({ ...config, [field.key]: e.target.value });
                setTestResult(null);
              }}
              className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
            >
              {field.options.map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          ) : field.type === 'textarea' ? (
            <textarea
              id={`notification-config-${field.key}`}
              value={config[field.key] || ''}
              onChange={(e) => {
                setConfig({ ...config, [field.key]: e.target.value });
                setTestResult(null);
              }}
              placeholder={field.placeholder}
              rows={3}
              className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none font-mono text-sm"
            />
          ) : (
            <input
              id={`notification-config-${field.key}`}
              type={field.type}
              pattern={field.pattern}
              list={field.suggestions ? `notification-config-${field.key}-suggestions` : undefined}
              value={config[field.key] || ''}
              onChange={(e) => {
                setConfig({ ...config, [field.key]: e.target.value });
                if (providerType === 'notify' && field.key === 'device_id' && isNotifyPushOnlyTarget(e.target.value)) {
                  setNotifyLiveActivities(false);
                  setNotifyLockScreenWidgets(false);
                }
                if (providerType === 'notify' && field.key === 'device_id' && isNotifyPhotoUnsupported(e.target.value)) {
                  setAttachPhoto(false);
                }
                setTestResult(null);
              }}
              onFocus={selectPlaceholderOnFocus}
              placeholder={field.placeholder}
              className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
            />
          )}
          {field.suggestions && (
            <datalist id={`notification-config-${field.key}-suggestions`}>
              {field.suggestions.map((value) => (
                <option key={value} value={value} />
              ))}
            </datalist>
          )}
          {config[field.key] === SECRET_PLACEHOLDER && (
            <p className="text-xs text-bambu-gray mt-1">{t('common.secretKept')}</p>
          )}
          {field.help && (
            <p className="text-xs text-bambu-gray mt-1">{field.help}</p>
          )}
        </div>
      ));

  return (
    <div
      className="fixed inset-0 bg-black/70 flex items-center justify-center z-50 p-4 overflow-y-auto animate-overlay-in"
      onClick={onClose}
    >
      <div
        className="bg-bambu-dark-secondary rounded-xl border border-bambu-dark-tertiary w-full max-w-lg my-8 max-h-[90vh] overflow-y-auto animate-modal-in"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header */}
        <div className="flex items-center justify-between px-6 py-4 border-b border-bambu-dark-tertiary">
          <h2 className="text-lg font-semibold text-white">
            {isEditing ? t('notifications.editTitle') : t('notifications.addTitle')}
          </h2>
          <button
            onClick={onClose}
            className="text-bambu-gray hover:text-white transition-colors"
          >
            <X className="w-5 h-5" />
          </button>
        </div>

        {/* Form */}
        <form onSubmit={handleSubmit} className="p-6 space-y-4">
          {error && (
            <div className="p-3 bg-red-100 dark:bg-red-500/20 border border-red-300 dark:border-red-500/50 rounded-lg text-sm text-red-700 dark:text-red-400">
              {error}
            </div>
          )}

          {/* Name */}
          <div>
            <label className="block text-sm text-bambu-gray mb-1">{t('notifications.nameLabel')}</label>
            <input
              type="text"
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder={t('notifications.namePlaceholder')}
              className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
            />
          </div>

          {/* Provider Type */}
          <div>
            <label className="block text-sm text-bambu-gray mb-1">{t('notifications.providerTypeLabel')}</label>
            <select
              value={providerType}
              onChange={(e) => {
                setProviderType(e.target.value as ProviderType);
                setConfig({}); // Reset config when changing type
                setNotifyLiveActivities(false);
                setNotifyLockScreenWidgets(false);
                setNotifyMetrics([]);
                setTestResult(null);
              }}
              disabled={isEditing}
              className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none disabled:opacity-50"
            >
              {/* Sorted by the label shown, so the order holds in every language */}
              {PROVIDER_VALUES.map((value) => ({ value, label: t(`notifications.providerTypes.${value}`, value) }))
                .sort((a, b) => a.label.localeCompare(b.label, i18n.language, { sensitivity: 'base' }))
                .map(({ value, label }) => (
                  <option key={value} value={value}>
                    {label}
                  </option>
                ))}
            </select>
            <p className="text-xs text-bambu-gray mt-1">
              {t(`notifications.providerDescriptions.${providerType}`, '')}
            </p>
          </div>

          {/* Provider-specific configuration */}
          <div className="space-y-3">
            <p className="text-sm text-bambu-gray">{t('notifications.configuration')}</p>
            {renderConfigFields(configFields.filter((field) => !field.advanced))}
            {providerType === 'notify' && (
              <div className="space-y-2">
                <div className="flex items-center justify-between gap-3" role="group" aria-label={t('notifications.notifyLiveActivities')}>
                  <div>
                    <label className="text-sm text-white">{t('notifications.notifyLiveActivities')}</label>
                    <p className="text-xs text-bambu-gray">{t('notifications.notifyLiveActivitiesHelp')}</p>
                  </div>
                  <Toggle
                    checked={notifyLiveActivities && !notifyPushOnlyTarget}
                    disabled={notifyPushOnlyTarget}
                    onChange={(checked) => {
                      setNotifyLiveActivities(checked);
                      setTestResult(null);
                      setError(null);
                    }}
                  />
                </div>
                {notifyLiveActivities && (
                  <>
                    <p className="text-xs text-bambu-gray">{t('notifications.notifyLifecycleHelp')}</p>
                    <details className="fold-details rounded-lg border border-bambu-dark-tertiary p-3">
                      <summary className="cursor-pointer text-sm text-white">{t('notifications.notifyAppearance')}</summary>
                      <div className="mt-3 space-y-3">
                        {renderConfigFields(configFields.filter((field) => field.advanced))}
                        <fieldset>
                          <legend className="text-sm text-bambu-gray mb-1">{t('notifications.notifyMetrics')}</legend>
                          <p className="text-xs text-bambu-gray mb-2">{t('notifications.notifyMetricsHelp')}</p>
                          <div className="flex flex-wrap gap-3">
                            {NOTIFY_METRICS.map((metric) => (
                              <label key={metric} className="flex items-center gap-1 text-sm text-white">
                                <input
                                  type="checkbox"
                                  checked={notifyMetrics.includes(metric)}
                                  onChange={(e) => {
                                    setNotifyMetrics(e.target.checked
                                      ? [...notifyMetrics, metric]
                                      : notifyMetrics.filter((selected) => selected !== metric));
                                    setTestResult(null);
                                  }}
                                  className="accent-bambu-green"
                                />
                                {t(metric === 'progress' ? 'notifications.progress'
                                  : metric === 'eta' ? 'streamOverlay.eta'
                                  : metric === 'layers' ? 'streamOverlay.layer'
                                  : `printers.temperatures.${metric}`)}
                              </label>
                            ))}
                          </div>
                        </fieldset>
                      </div>
                    </details>
                  </>
                )}
                <div className="flex items-center justify-between gap-3" role="group" aria-label={t('notifications.notifyLockScreenWidgets')}>
                  <div>
                    <label className="text-sm text-white">{t('notifications.notifyLockScreenWidgets')}</label>
                    <p className="text-xs text-bambu-gray">{t('notifications.notifyLockScreenWidgetsHelp')}</p>
                  </div>
                  <Toggle
                    checked={notifyLockScreenWidgets && !notifyPushOnlyTarget}
                    disabled={notifyPushOnlyTarget}
                    onChange={(checked) => {
                      setNotifyLockScreenWidgets(checked);
                      setTestResult(null);
                      setError(null);
                    }}
                  />
                </div>
                {notifyPushOnlyTarget && (
                  <p className="text-xs text-bambu-gray">{t('notifications.notifyIosFeaturesUnavailable')}</p>
                )}
                <p className="text-xs text-bambu-gray">{t('notifications.notifyTestHelp')}</p>
              </div>
            )}
            {providerType === 'telegram' && (
              <div>
                <label htmlFor="telegram-verdict-mode" className="block text-sm text-bambu-gray mb-1">
                  {t('notifications.telegramVerdictMode')}
                </label>
                <select
                  id="telegram-verdict-mode"
                  value={telegramVerdictMode}
                  onChange={(e) => setTelegramVerdictMode(e.target.value as TelegramVerdictMode)}
                  className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
                >
                  <option value="buttons">{t('notifications.telegramVerdictModeButtons')}</option>
                  <option value="reactions">{t('notifications.telegramVerdictModeReactions')}</option>
                  <option value="both">{t('notifications.telegramVerdictModeBoth')}</option>
                </select>
                <p className="text-xs text-bambu-gray mt-1">{t('notifications.telegramVerdictModeHelp')}</p>
              </div>
            )}
          </div>

          {/* Test Button */}
          <div className="flex gap-2">
            <Button
              type="button"
              variant="secondary"
              onClick={() => {
                setTestResult(null);
                testMutation.mutate();
              }}
              disabled={testMutation.isPending || getRequiredFields(providerType).some((field) => !config[field.key]?.trim())}
              className="flex-1"
            >
              {testMutation.isPending ? (
                <Loader2 className="w-4 h-4 animate-spin" />
              ) : (
                <Send className="w-4 h-4" />
              )}
              {t('notifications.testConfiguration')}
            </Button>
          </div>

          {/* Test Result */}
          {testResult && (
            <div className={`p-3 rounded-lg flex items-center gap-2 ${
              testResult.success
                ? 'bg-bambu-green/20 border border-bambu-green/50 text-bambu-green'
                : 'bg-red-100 dark:bg-red-500/20 border border-red-300 dark:border-red-500/50 text-red-700 dark:text-red-400'
            }`}>
              {testResult.success ? (
                <>
                  <CheckCircle className="w-5 h-5" />
                  <span>{testResult.message}</span>
                </>
              ) : (
                <>
                  <XCircle className="w-5 h-5" />
                  <span>{testResult.message}</span>
                </>
              )}
            </div>
          )}

          {/* Link to Printer */}
          <div>
            <label className="block text-sm text-bambu-gray mb-1">{t('notifications.printerFilter')}</label>
            <select
              value={printerId ?? ''}
              onChange={(e) => setPrinterId(e.target.value ? Number(e.target.value) : null)}
              className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
            >
              <option value="">{t('notifications.allPrinters')}</option>
              {printers?.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.name}
                </option>
              ))}
            </select>
            <p className="text-xs text-bambu-gray mt-1">
              {t('notifications.onlyFromPrinter')}
            </p>
          </div>

          {/* Attach Photo */}
          <div className="flex items-center justify-between">
            <div>
              <label className="text-sm text-white">{t('notifications.attachPhotoLabel')}</label>
              <p className="text-xs text-bambu-gray">{t(haActionMode ? 'notifications.haActionNoPhoto' : notifyPhotosUnsupported ? 'notifications.notifyPhotoUnavailable' : 'notifications.attachPhotoDescription')}</p>
            </div>
            <Toggle
              checked={attachPhoto && !photosUnsupported}
              disabled={photosUnsupported}
              onChange={setAttachPhoto}
            />
          </div>
          {attachPhoto && !photosUnsupported && photoEvents.length > 0 && (
            <fieldset className="pl-4 border-l-2 border-bambu-dark-tertiary">
              <legend className="text-xs text-bambu-gray mb-2">{t('notifications.attachPhotoEvents')}</legend>
              <div className="flex flex-wrap gap-x-4 gap-y-2">
                {photoEvents.map(({ event, labelKey }) => (
                  <label key={event} className="flex items-center gap-1 text-sm text-white">
                    <input
                      type="checkbox"
                      checked={!photoSkipEvents.includes(event)}
                      onChange={(e) =>
                        setPhotoSkipEvents(e.target.checked
                          ? photoSkipEvents.filter((skipped) => skipped !== event)
                          : [...photoSkipEvents, event])
                      }
                      className="accent-bambu-green"
                    />
                    {t(labelKey)}
                  </label>
                ))}
              </div>
            </fieldset>
          )}

          {/* Quiet Hours */}
          <div className="space-y-2">
            <div className="flex items-center justify-between">
              <label className="text-sm text-white">{t('notifications.quietHoursDnd')}</label>
              <Toggle
                checked={quietHoursEnabled}
                onChange={setQuietHoursEnabled}
              />
            </div>
            {quietHoursEnabled && (
              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label className="block text-xs text-bambu-gray mb-1">{t('notifications.quietStart')}</label>
                  <input
                    type="time"
                    value={quietHoursStart}
                    onChange={(e) => setQuietHoursStart(e.target.value)}
                    className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
                  />
                </div>
                <div>
                  <label className="block text-xs text-bambu-gray mb-1">{t('notifications.quietEnd')}</label>
                  <input
                    type="time"
                    value={quietHoursEnd}
                    onChange={(e) => setQuietHoursEnd(e.target.value)}
                    className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
                  />
                </div>
              </div>
            )}
          </div>

          {/* Daily Digest */}
          <div className="space-y-2">
            <div className="flex items-center justify-between">
              <div>
                <label className="text-sm text-white">{t('notifications.dailyDigestLabel')}</label>
                <p className="text-xs text-bambu-gray">{t(haActionMode ? 'notifications.haActionNoDigest' : 'notifications.batchNotifications')}</p>
              </div>
              <Toggle
                checked={dailyDigestEnabled && !haActionMode}
                disabled={haActionMode}
                onChange={setDailyDigestEnabled}
              />
            </div>
            {dailyDigestEnabled && !haActionMode && (
              <div>
                <label className="block text-xs text-bambu-gray mb-1">{t('notifications.sendDigestAt')}</label>
                <input
                  type="time"
                  value={dailyDigestTime}
                  onChange={(e) => setDailyDigestTime(e.target.value)}
                  className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
                />
                <p className="text-xs text-bambu-gray mt-1">
                  {t('notifications.digestCollected')}
                </p>
              </div>
            )}
          </div>

          {/* Event Toggles */}
          <div className="space-y-3">
            <p className="text-sm text-bambu-gray">{t('notifications.notificationEvents')}</p>

            {MODAL_SECTIONS.map((section) => {
              const rows = section.keys.map((key) => {
                const flag: ModalFlag = EVENT_FLAGS[key].modal;
                const wide = section.grid === 'grid grid-cols-2 gap-2' && !!flag.desc;
                return (
                  <div key={key} className={`flex items-center justify-between${wide ? ' col-span-2' : ''}`}>
                    {flag.desc ? (
                      <div>
                        <span className="text-sm text-white">{t(flag.label)}</span>
                        <span className="text-xs text-bambu-gray ml-1">{t(flag.desc)}</span>
                      </div>
                    ) : (
                      <span className="text-sm text-white">{t(flag.label)}</span>
                    )}
                    <Toggle checked={eventFlags[key]} onChange={(checked) => setEventFlags((prev) => ({ ...prev, [key]: checked }))} />
                  </div>
                );
              });
              if (section.keys.includes('on_printer_error') && eventFlags.on_printer_error) {
                rows.splice(
                  section.keys.indexOf('on_printer_error') + 1,
                  0,
                  <select
                    key="printer_error_max_level"
                    aria-label={t('notifications.error')}
                    value={printerErrorMaxLevel}
                    onChange={(e) => setPrinterErrorMaxLevel(Number(e.target.value))}
                    className="col-span-2 w-full px-2 py-1 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-sm text-white focus:border-bambu-green focus:outline-none"
                  >
                    <option value={1}>{t('notifications.printerErrorLevel1')}</option>
                    <option value={2}>{t('notifications.printerErrorLevel2')}</option>
                    <option value={3}>{t('notifications.printerErrorLevel3')}</option>
                  </select>
                );
              }
              return (
                <div key={section.title} className="space-y-2 p-3 bg-bambu-dark rounded-lg">
                  <p className="text-xs text-bambu-gray uppercase tracking-wide mb-2">{t(section.title)}</p>
                  {section.grid ? <div className={section.grid}>{rows}</div> : rows}
                </div>
              );
            })}

            {/* Per-event priority: ntfy (#990), Gotify (#2743) */}
            {(providerType === 'ntfy' || providerType === 'gotify') && (() => {
              const enabledEvents = MODAL_PRIORITY_KEYS.filter((key) => eventFlags[key]).map((key) => ({
                key,
                label: t(EVENT_FLAGS[key].modal.label),
              }));

              if (enabledEvents.length === 0) return null;

              return (
                <div className="space-y-2 p-3 bg-bambu-dark rounded-lg">
                  <p className="text-xs text-bambu-gray uppercase tracking-wide mb-1">
                    {providerType === 'gotify'
                      ? t('notifications.eventPriority.sectionTitleGotify')
                      : t('notifications.eventPriority.sectionTitle')}
                  </p>
                  <p className="text-xs text-bambu-gray mb-2">
                    {providerType === 'gotify'
                      ? t('notifications.eventPriority.helpGotify')
                      : t('notifications.eventPriority.helpNtfy')}
                  </p>
                  <div className="space-y-2">
                    {enabledEvents.map((ev) => (
                      <div key={ev.key} className="flex items-center justify-between gap-3">
                        <span className="text-sm text-white">{ev.label}</span>
                        <select
                          value={eventPriorities[ev.key] ?? 3}
                          onChange={(e) => {
                            const next = Number(e.target.value);
                            setEventPriorities((prev) => ({ ...prev, [ev.key]: next }));
                          }}
                          className="px-2 py-1 bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded text-sm text-white focus:border-bambu-green focus:outline-none"
                        >
                          <option value={1}>{t('notifications.eventPriority.min')}</option>
                          <option value={2}>{t('notifications.eventPriority.low')}</option>
                          <option value={3}>{t('notifications.eventPriority.default')}</option>
                          <option value={4}>{t('notifications.eventPriority.high')}</option>
                          <option value={5}>{t('notifications.eventPriority.urgent')}</option>
                        </select>
                      </div>
                    ))}
                  </div>
                </div>
              );
            })()}
          </div>

          {/* Actions */}
          <div className="flex gap-3 pt-2">
            <Button
              type="button"
              variant="secondary"
              onClick={onClose}
              className="flex-1"
            >
              {t('notifications.cancel')}
            </Button>
            <Button
              type="submit"
              disabled={isPending}
              className="flex-1"
            >
              {isPending ? (
                <Loader2 className="w-4 h-4 animate-spin" />
              ) : (
                <Save className="w-4 h-4" />
              )}
              {isEditing ? t('notifications.save') : t('notifications.add')}
            </Button>
          </div>
        </form>
      </div>
    </div>
  );
}
